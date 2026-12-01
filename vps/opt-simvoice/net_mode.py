"""上网方式（Wi‑Fi / 桥接 / 4G）协议 v1 的主控侧逻辑。协议见 README.md 5.4。

只对上报 network_api=1 的设备生效；老设备、老 App 完全不受影响。
命令保留到设备报终态才删；Wi‑Fi 密码只在命令里短暂存在，终态后立刻抹掉。
"""
import json
import os
import re
import time

NETS = ("wifi", "usb", "cellular")
ACTIVE = NETS + ("none",)
MODES = ("auto", "wifi", "usb", "cellular")
CELLS = ("allow", "off", "forbid")
LINK_STATES = ("unsupported", "absent", "blocked", "idle", "connecting", "up", "verified", "failed")
REASONS = ("no_bridge", "bridge_no_internet", "no_sim", "sim_not_ready", "card_forbid", "card_off",
           "wifi_not_configured", "wifi_auth_failed", "wifi_no_ip", "wifi_not_found", "no_server",
           "busy_call", "need_other_link", "scan_while_wifi", "timeout", "rolled_back", "expired",
           "superseded", "invalid", "unsupported", "no_wifi")
PHASES = ("received", "waiting_idle", "checking", "switching", "verifying", "done", "failed")
TERMINAL = ("done", "failed")
KINDS = ("apply", "scan", "precheck")

CMD_TTL = 30 * 60          # 命令有效期（含等通话结束）
VERIFIED_FRESH = 5 * 60    # 降 4G 前要求另一条线 5 分钟内验证过
ONLINE_SECONDS = 90        # 与设备列表的在线口径一致
SCAN_MAX = 30


class NetError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def migrate(db):
    existing = {row[1] for row in db.execute("PRAGMA table_info(device)")}
    for column, kind in (("net_api", "INTEGER"), ("net_state", "TEXT"), ("net_state_at", "REAL"),
                         ("iccid_ref", "TEXT"), ("iccid_tail", "TEXT"),
                         ("net_cmd", "TEXT"), ("net_cmd_status", "TEXT"), ("net_last_result", "TEXT"),
                         ("net_scan", "TEXT"), ("net_scan_at", "REAL")):
        if column not in existing:
            db.execute("ALTER TABLE device ADD COLUMN %s %s" % (column, kind))
    # 卡的 4G 策略：按账户 + ICCID 指纹记，换板子、板子存储被清都能找回。不存完整 ICCID。
    db.execute("CREATE TABLE IF NOT EXISTS sim_policy (owner_id INTEGER NOT NULL, iccid_ref TEXT NOT NULL, "
               "cell TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (owner_id, iccid_ref))")


def _loads(text):
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _num(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if low <= value <= high else None


def _ssid(value):
    if isinstance(value, str) and 0 < len(value.encode()) <= 32 and not re.search(r"[\x00-\x1f]", value):
        return value
    return None


def _reason(value):
    return value if value in REASONS else None


def sanitize_state(raw):
    """设备上报的 net_state 只留白名单内的字段和值。"""
    if not isinstance(raw, dict):
        return None
    state = {"active": raw.get("active") if raw.get("active") in ACTIVE else "none",
             "mode": raw.get("mode") if raw.get("mode") in MODES else "auto",
             "cell": raw.get("cell") if raw.get("cell") in CELLS else "allow",
             "cell_source": raw.get("cell_source") if raw.get("cell_source") in ("local", "default", "server") else "local",
             "rev": _num(raw.get("rev"), 0, 10 ** 9) or 0,
             "links": {}}
    links = raw.get("links") if isinstance(raw.get("links"), dict) else {}
    for net in NETS:
        item = links.get(net)
        if not isinstance(item, dict):
            state["links"][net] = {"state": "unsupported"}
            continue
        clean = {"state": item.get("state") if item.get("state") in LINK_STATES else "unsupported"}
        at = _num(item.get("at"), 0, 10 ** 11)
        if at:
            clean["at"] = at
        reason = _reason(item.get("reason"))
        if reason:
            clean["reason"] = reason
        if net == "wifi":
            if _ssid(item.get("ssid")):
                clean["ssid"] = item["ssid"]
            rssi = _num(item.get("rssi"), -127, 0)
            if rssi is not None:
                clean["rssi"] = int(rssi)
        if net == "usb" and isinstance(item.get("os"), str) and re.fullmatch(r"[a-z]{1,16}", item["os"]):
            clean["os"] = item["os"]
        state["links"][net] = clean
    return state


def _owner(db, device):
    row = db.execute("SELECT owner_id FROM device WHERE id=?", (device,)).fetchone()
    return int(row["owner_id"]) if row and row["owner_id"] is not None else 0


def store_device_state(db, device, data, now=None):
    """poll / sip-state 里的新字段。返回要随回复下发的 sim_policy（没有则 None）。"""
    now = time.time() if now is None else now
    if data.get("network_api") != 1:
        return None
    db.execute("UPDATE device SET net_api=1 WHERE id=?", (device,))
    ref, tail = data.get("iccid_ref"), data.get("iccid_tail")
    if isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{32}", ref):
        db.execute("UPDATE device SET iccid_ref=? WHERE id=?", (ref, device))
    else:
        ref = None
    if isinstance(tail, str) and re.fullmatch(r"[0-9A-Fa-f]{4}", tail):
        db.execute("UPDATE device SET iccid_tail=? WHERE id=?", (tail, device))
    state = sanitize_state(data.get("net_state"))
    if not state:
        return None
    db.execute("UPDATE device SET net_state=?, net_state_at=? WHERE id=?", (json.dumps(state), now, device))
    if not ref:
        return None
    owner = _owner(db, device)
    row = db.execute("SELECT cell FROM sim_policy WHERE owner_id=? AND iccid_ref=?", (owner, ref)).fetchone()
    if state["cell_source"] == "default":
        # 板子没有这张卡的本地记录：主控有就还给它（板子存储被清、换回老卡）。
        if row and row["cell"] != state["cell"]:
            return {"iccid_ref": ref, "cell": row["cell"]}
        return None
    if not row:
        db.execute("INSERT INTO sim_policy VALUES (?,?,?,?)", (owner, ref, state["cell"], now))
    elif row["cell"] != state["cell"]:
        db.execute("UPDATE sim_policy SET cell=?, updated_at=? WHERE owner_id=? AND iccid_ref=?",
                   (state["cell"], now, owner, ref))
    return None


def uses_net_api(db, device):
    row = db.execute("SELECT net_api FROM device WHERE id=?", (device,)).fetchone()
    return bool(row and row["net_api"])


def _finish(db, device, cmd, phase, reason, now, result=None):
    """命令到终态：记结果、抹掉命令（连同里面的 Wi‑Fi 密码）。"""
    last = {"id": cmd.get("id"), "kind": cmd.get("kind"), "phase": phase, "reason": reason, "at": now}
    if result:
        last["result"] = result
    db.execute("UPDATE device SET net_cmd=NULL, net_cmd_status=NULL, net_last_result=? WHERE id=?",
               (json.dumps(last), device))


def pending_cmd(db, device, now=None):
    """poll 回复里要带的命令；过期的就地结束。"""
    now = time.time() if now is None else now
    row = db.execute("SELECT net_cmd FROM device WHERE id=?", (device,)).fetchone()
    cmd = _loads(row["net_cmd"]) if row else None
    if not cmd:
        return None
    if now >= cmd.get("expires_at", 0):
        _finish(db, device, cmd, "failed", "expired", now)
        return None
    return cmd


def has_pending(db, device):
    row = db.execute("SELECT net_cmd FROM device WHERE id=?", (device,)).fetchone()
    return bool(row and row["net_cmd"])


def handle_report(db, device, data, now=None):
    now = time.time() if now is None else now
    row = db.execute("SELECT net_cmd FROM device WHERE id=?", (device,)).fetchone()
    cmd = _loads(row["net_cmd"]) if row else None
    cmd_id, phase = data.get("cmd_id"), data.get("phase")
    if not cmd or cmd.get("id") != cmd_id or phase not in PHASES:
        return False  # 过时或伪造的进度：忽略
    reason = _reason(data.get("reason"))
    result = {}
    raw = data.get("result") if isinstance(data.get("result"), dict) else {}
    if raw.get("active") in ACTIVE:
        result["active"] = raw["active"]
    rtt = _num(raw.get("rtt_ms"), 0, 120000)
    if rtt is not None:
        result["rtt_ms"] = int(rtt)
    scan = data.get("scan")
    if cmd.get("kind") == "scan" and isinstance(scan, list):
        clean = []
        for item in scan[:SCAN_MAX]:
            if isinstance(item, dict) and _ssid(item.get("ssid")):
                entry = {"ssid": item["ssid"]}
                rssi = _num(item.get("rssi"), -127, 0)
                ch = _num(item.get("ch"), 1, 196)
                if rssi is not None:
                    entry["rssi"] = int(rssi)
                if ch is not None:
                    entry["ch"] = int(ch)
                clean.append(entry)
        db.execute("UPDATE device SET net_scan=?, net_scan_at=? WHERE id=?", (json.dumps(clean), now, device))
    if phase in TERMINAL:
        _finish(db, device, cmd, phase, reason, now, result or None)
    else:
        db.execute("UPDATE device SET net_cmd_status=? WHERE id=?",
                   (json.dumps({"phase": phase, "reason": reason, "at": now}), device))
    return True


def _row(db, device):
    return db.execute("SELECT seen, net_api, net_state, net_state_at, iccid_ref, iccid_tail, net_cmd, "
                      "net_cmd_status, net_last_result, net_scan, net_scan_at, wifi_ssid, wifi_password "
                      "FROM device WHERE id=?", (device,)).fetchone()


def api_get(db, device, now=None):
    now = time.time() if now is None else now
    row = _row(db, device)
    if not row or not row["net_api"]:
        return {"supported": False}
    state = _loads(row["net_state"]) or {}
    cmd = _loads(row["net_cmd"])
    status = _loads(row["net_cmd_status"]) or {}
    command = None
    if cmd:
        command = {"id": cmd.get("id"), "kind": cmd.get("kind"), "phase": status.get("phase", "sent"),
                   "reason": status.get("reason"), "at": status.get("at", cmd.get("issued_at"))}
    return {"supported": True,
            "online": bool(row["seen"] and now - row["seen"] < ONLINE_SECONDS),
            "state": state, "state_at": row["net_state_at"], "has_wifi": has_wifi(state),
            "sim": {"tail": row["iccid_tail"], "cell": state.get("cell")} if row["iccid_ref"] else None,
            "wifi_ssid": row["wifi_ssid"] or None,
            "command": command, "last_result": _loads(row["net_last_result"]),
            "scan": _loads(row["net_scan"]) or [], "scan_at": row["net_scan_at"]}


def has_wifi(state):
    """780 没有 Wi‑Fi：板子把 Wi‑Fi 这条线报成 unsupported / no_wifi。还没上报过状态的按有 Wi‑Fi 算。"""
    wifi = ((state or {}).get("links") or {}).get("wifi")
    return not (isinstance(wifi, dict) and wifi.get("state") == "unsupported")


NO_WIFI = (409, "no_wifi", "这块板子没有 Wi‑Fi 功能")


def _other_link_verified(state, now):
    for net in ("wifi", "usb"):
        item = (state.get("links") or {}).get(net) or {}
        if item.get("state") == "verified" and now - (item.get("at") or 0) < VERIFIED_FRESH:
            return True
    return False


def _issue(db, device, cmd, replace, now):
    row = _row(db, device)
    if not row or not row["net_api"]:
        raise NetError(409, "unsupported", "这台设备的脚本还不支持切换上网方式，请先升级")
    if not row["seen"] or now - row["seen"] >= ONLINE_SECONDS:
        raise NetError(409, "offline", "设备不在线")
    old = _loads(row["net_cmd"])
    if old and now < old.get("expires_at", 0):
        status = _loads(row["net_cmd_status"]) or {}
        started = status.get("phase") not in (None, "received", "waiting_idle")
        if not replace or started:
            raise NetError(409, "busy", "上一个操作还没完成")
        _finish(db, device, old, "failed", "superseded", now)
    cmd.update(id=os.urandom(8).hex(), issued_at=now, expires_at=now + CMD_TTL)
    db.execute("UPDATE device SET net_cmd=?, net_cmd_status=NULL WHERE id=?", (json.dumps(cmd), device))
    return cmd["id"]


def _parse_wifi(raw, row):
    if raw is None:
        return None
    if not isinstance(raw, dict) or not _ssid(raw.get("ssid")):
        raise NetError(400, "invalid", "Wi‑Fi 名称要 1–32 字节")
    ssid, password = raw["ssid"], raw.get("password")
    if password is None:
        if ssid != (row["wifi_ssid"] or ""):
            raise NetError(400, "invalid", "换了 Wi‑Fi 名称，要重新填密码")
        password = row["wifi_password"] or ""
    if not isinstance(password, str) or (password and not 8 <= len(password.encode()) <= 63):
        raise NetError(400, "invalid", "Wi‑Fi 密码要 8 到 63 位，开放网络留空")
    return {"ssid": ssid, "password": password}


def api_apply(db, device, data, now=None, sim_only=False):
    """App 改主用线路 / 卡的 4G / Wi‑Fi。sim_only=True 时只改卡（含解除 forbid）。"""
    now = time.time() if now is None else now
    row = _row(db, device)
    if not row or not row["net_api"]:
        raise NetError(409, "unsupported", "这台设备的脚本还不支持切换上网方式，请先升级")
    state = _loads(row["net_state"]) or {}
    current_cell = state.get("cell", "allow")
    mode = state.get("mode", "auto") if sim_only else data.get("mode", state.get("mode", "auto"))
    cell = data.get("cell", current_cell)
    if mode not in MODES or cell not in CELLS:
        raise NetError(400, "invalid", "参数不对")
    if not sim_only and current_cell == "forbid" and cell != "forbid":
        raise NetError(409, "card_forbid", "这张卡禁止 4G 上网，请在卡设置里单独解除")
    if not sim_only and not has_wifi(state) and (mode == "wifi" or data.get("wifi") is not None):
        raise NetError(*NO_WIFI)
    wifi = None if sim_only else _parse_wifi(data.get("wifi"), row)
    if mode == "cellular" and cell != "allow":
        raise NetError(409, "card_off", "这张卡的 4G 上网没开，不能选 4G 优先")
    lowering = current_cell == "allow" and cell in ("off", "forbid")
    if lowering and wifi is None and not _other_link_verified(state, now):
        raise NetError(409, "need_other_link", "现在没有可用的 Wi‑Fi 或桥接，关闭 4G 会失联" if has_wifi(state)
                       else "现在没有连着电脑桥接，关闭 4G 会失联")
    cmd = {"kind": "apply", "rev": int(state.get("rev") or 0) + 1, "mode": mode, "cell": cell}
    if wifi:
        cmd["wifi"] = wifi
        db.execute("UPDATE device SET wifi_ssid=?, wifi_password=? WHERE id=?", (wifi["ssid"], wifi["password"], device))
    return _issue(db, device, cmd, bool(data.get("replace")), now)


def api_scan(db, device, data, now=None):
    now = time.time() if now is None else now
    row = _row(db, device)
    state = _loads(row["net_state"]) if row else None
    if not has_wifi(state):
        raise NetError(*NO_WIFI)
    if state and state.get("active") == "wifi":
        raise NetError(409, "scan_while_wifi", "板子正连着 Wi‑Fi，暂不支持远程扫描，请直接输入名称")
    return _issue(db, device, {"kind": "scan"}, bool(data.get("replace")), now)


def api_precheck(db, device, data, now=None):
    now = time.time() if now is None else now
    target = data.get("target")
    if target not in NETS:
        raise NetError(400, "invalid", "参数不对")
    row = _row(db, device)
    if target == "wifi" and row and not has_wifi(_loads(row["net_state"])):
        raise NetError(*NO_WIFI)
    return _issue(db, device, {"kind": "precheck", "target": target}, bool(data.get("replace")), now)

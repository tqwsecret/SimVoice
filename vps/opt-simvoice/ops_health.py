#!/usr/bin/env python3
"""运维巡检：每 5 分钟检查两块板、US1/US2 服务、HTTPS、磁盘和转写队列。

只在“新故障”和“恢复”时发 Telegram，不会每 5 分钟重复刷屏。
设备在通话中不发心跳，所以最新通话状态是 ringing/answered 且未超 6 小时时，不判离线。
阈值可通过环境变量覆盖：
  SIMVOICE_OPS_OFFLINE_SECONDS   设备离线判定秒数，默认 600
  SIMVOICE_OPS_CALL_GRACE        通话中豁免秒数，默认 21600
  SIMVOICE_OPS_DISK_PERCENT      磁盘告警百分比，默认 90
"""
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from site_config import SITE, require_configured

DB_PATH = os.environ.get("SIMVOICE_APP_DB", "/var/lib/simvoice/sms.sqlite3")
STATE_PATH = os.environ.get("SIMVOICE_OPS_STATE", "/var/lib/simvoice/ops_health_state.json")
LOCK_PATH = os.environ.get("SIMVOICE_OPS_LOCK", "/var/lib/simvoice/ops_health.lock")
# US2 的 WSS 经主控转发，路径取统一配置里 US2 节点的 ws_path
# 各语音节点经主控 nginx 隧道的 WSS 入口（/ws 是主控自己，不算）：{线路名: URL}
_HOST_ROUTE = {host: name for name, host in (SITE.get("voice_routes") or {}).items()}
NODE_WS_URLS = {_HOST_ROUTE.get(w["host"], w["ws_path"].lstrip("/")): "https://%s%s" % (SITE["api_host"], w["ws_path"])
                for w in SITE.get("web_servers") or [] if w.get("ws_path") not in (None, "", "/ws")}
OFFLINE_SECONDS = int(os.environ.get("SIMVOICE_OPS_OFFLINE_SECONDS", "600"))
CALL_GRACE_SECONDS = int(os.environ.get("SIMVOICE_OPS_CALL_GRACE_SECONDS", "21600"))
DISK_PERCENT = int(os.environ.get("SIMVOICE_OPS_DISK_PERCENT", "90"))
HTTPS_URL = os.environ.get("SIMVOICE_OPS_URL", "https://%s/v1/status" % SITE["api_host"])

LOCAL_UNITS = (
    "simvoice.service",
    "simvoice-tgnotify.timer",
    "simvoice-transcribe.timer",
    "simvoice-recording-cleanup.timer",
)


def parse_time(value):
    """把 call_changes.at 的 ISO 时间转成 epoch 秒。"""
    if not value:
        return 0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0


def age_text(seconds):
    if seconds < 3600:
        return "%d 分钟" % max(1, int(seconds // 60))
    if seconds < 86400:
        return "%.1f 小时" % (seconds / 3600)
    return "%.1f 天" % (seconds / 86400)


def device_issues(now, devices, call_states, offline_seconds=OFFLINE_SECONDS,
                  call_grace_seconds=CALL_GRACE_SECONDS):
    """返回 {key: 文案}。call_states: {device_id: (state, epoch)}。"""
    issues = {}
    for device in devices:
        device_id = int(device["id"])
        name = device.get("name") or "设备 %d" % device_id
        seen = float(device.get("seen") or 0)
        state, state_at = call_states.get(device_id, ("", 0))
        # 通话中设备不发心跳是设计如此；只要最新通话还是振铃/接通，就不判离线。
        if state in ("ringing", "answered") and now - state_at < call_grace_seconds:
            continue
        offline = now - seen
        if offline > offline_seconds:
            issues["device:%d" % device_id] = "%s 离线（最后心跳 %s前）" % (name, age_text(offline))
    return issues


def disk_issue(now, used_percent, label="/", key="disk"):
    if used_percent >= DISK_PERCENT:
        return {key: "%s 磁盘已用 %d%%（阈值 %d%%）" % (label, used_percent, DISK_PERCENT)}
    return {}


def plan_actions(previous, current):
    """比较上一轮和本轮快照，只产生新增告警和恢复提示。"""
    alerts = ["- " + text for key, text in current.items() if key not in previous]
    recoveries = ["- " + previous[key] for key in previous if key not in current]
    return alerts, recoveries


def run(command, timeout=8):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            return ""
        return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def systemd_issues():
    issues = {}
    for unit in LOCAL_UNITS:
        state = run(["systemctl", "is-active", unit])
        if state != "active":
            issues["service:" + unit] = "%s 未运行（%s）" % (unit, state or "无响应")
    return issues


def https_issues():
    try:
        urllib.request.urlopen(HTTPS_URL, timeout=6)
    except urllib.error.HTTPError as error:
        # 401/403 说明 nginx 和 API 都活着，只是要求鉴权。
        if error.code not in (401, 403):
            return {"https": "HTTPS 入口返回 %d" % error.code}
    except Exception as error:
        return {"https": "HTTPS 入口不可达（%s）" % type(error).__name__}
    return {}


def disk_value(path="/"):
    usage = shutil.disk_usage(path)
    return int(usage.used * 100 / usage.total)


def node_issues(urls=None):
    # 经主控 nginx 的 /ws-<节点> 隧道探测各节点的 Asterisk HTTP（节点删了就不再探测）。
    # 普通 GET 不带 Upgrade 时 Asterisk 返回 426，说明隧道和节点都活着；502/504 才是故障。
    issues = {}
    for name, url in (NODE_WS_URLS if urls is None else urls).items():
        try:
            urllib.request.urlopen(url, timeout=6)
        except urllib.error.HTTPError as error:
            if error.code not in (400, 404, 426):
                issues[name] = "%s 隧道返回 %d" % (name.upper(), error.code)
        except Exception as error:
            issues[name] = "%s 隧道不可达（%s）" % (name.upper(), type(error).__name__)
    return issues


def load_snapshot():
    with sqlite3.connect(DB_PATH) as db:
        db.row_factory = sqlite3.Row
        # 只巡检已激活并绑定到账号的板子。设备被收回/删除时只是 claimed=0、owner_id 置空，
        # 行和 seen 都还在，继续检测会误报「离线」。设备 1 在真机接管前是空占位行
        # （没有 IMEI 也从没上线过），同样不算板子。
        devices = [dict(row) for row in db.execute(
            "SELECT id,name,seen FROM device WHERE claimed=1 AND owner_id IS NOT NULL "
            "AND (COALESCE(imei,'')<>'' OR COALESCE(seen,0)>0)")]
        call_states = {}
        for device in devices:
            row = db.execute(
                "SELECT state,at FROM call_changes WHERE id IN "
                "(SELECT id FROM calls WHERE device_id=?) ORDER BY at DESC LIMIT 1",
                (device["id"],),
            ).fetchone()
            if row is not None:
                call_states[int(device["id"])] = (row["state"], parse_time(row["at"]))
    return devices, call_states


def send_telegram(text):
    api = os.environ.get("SIMVOICE_TELEGRAM_API", "").strip()
    chat_id = os.environ.get("SIMVOICE_TELEGRAM_CHAT_ID", "").strip()
    if not api or not chat_id:
        print("ops_health: Telegram 未配置，跳过发送")
        return False
    payload = json.dumps({
        "chat_id": chat_id, "text": text, "disable_web_page_preview": True,
    }).encode()
    request = urllib.request.Request(
        api, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()
        return True
    except Exception as error:
        print("ops_health: Telegram 发送失败（%s）" % type(error).__name__)
        return False


def load_state():
    try:
        with open(STATE_PATH) as handle:
            data = json.load(handle)
        return data.get("issues", {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(issues):
    target = Path(STATE_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps({"updated": time.time(), "issues": issues}, ensure_ascii=False))
    temp.replace(target)


def collect_issues(now=None):
    now = now or time.time()
    devices, call_states = load_snapshot()
    issues = device_issues(now, devices, call_states)
    issues.update(systemd_issues())
    issues.update(https_issues())
    issues.update(disk_issue(now, disk_value("/"), "US1 /"))
    issues.update(node_issues())
    return issues


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--test":
        ok = send_telegram("✅ SimVoice 运维巡检测试：消息通道正常。")
        return 0 if ok else 1
    require_configured()
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("ops_health: 上一轮还没结束，跳过")
        return 0
    previous = load_state()
    current = collect_issues()
    alerts, recoveries = plan_actions(previous, current)
    if alerts:
        if not send_telegram("⚠️ SimVoice 运维告警\n" + "\n".join(alerts)):
            return 1
    if recoveries:
        if not send_telegram("✅ SimVoice 已恢复\n" + "\n".join(recoveries)):
            return 1
    save_state(current)
    print("ops_health: 告警 %d 项，恢复 %d 项，当前问题 %d 项" %
          (len(alerts), len(recoveries), len(current)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""SMS gateway API, loopback-only behind an authenticated HTTPS proxy.

【多设备 2026-10-17】从单设备扩到多设备：`device` 表升级为设备注册表（每台一个 token/名称/能力），
`messages`/`calls` 补 `device_id` 列。**向后兼容**：环境变量里的旧 `SIMVOICE_DEVICE_TOKEN` 仍映射到设备 1，
旧 App / 旧设备一行不改就能继续用；所有新增接口与字段都是「只增不改」。"""
from contextlib import contextmanager
import base64
import apns
import site_config
from site_config import SITE
import auth
import device_link
import device_admin
import device_log
import download_share
import ip_isp
import message_trash
import net_mode
import notify_channels
import quiet
import sms_delivery
import voice_storage
import transcription
import hashlib
import ipaddress
import hmac
import secrets
import json
import os
import re
import sqlite3
import subprocess
import threading
import uuid
import time
from urllib.parse import urlsplit, parse_qs, unquote, quote
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULTS = dict(answer_mode="off", answer_delay=20, recording="off",
                transcribe=False, translate=False, notify_app=True,
                notify_telegram=True, retention_days=30,
                transcribe_language="auto", transcribe_language_used="")

# 老库里的设置 JSON 没有这两个新字段；App 的 Codable 合成解码不会用属性默认值兜底，
# 缺键会直接抛错拖垮整个 refresh，所以回传前统一用 {**DEFAULTS, **stored} 补齐。
def settings_with_defaults(stored):
    if not isinstance(stored, dict):
        stored = {}
    return {**DEFAULTS, **stored}

DEFAULT_DEVICE_NAME = "SIM1"
DEFAULT_CAPABILITIES = "sms,voice,recording"

# 蜂窝网关 SIP 端点分配规则。
# 设备 1 固定 1001 且不加拨号前缀（老 App 拨法不变）；设备 2~8 沿用已部署的 1101~1107
# （前缀 2~8，与线上 pjsip.conf / 老拨号计划一致）；第 9 台起从 GATEWAY_ENDPOINT_POOL 顺序分配，
# 拨号前缀改为「9<设备号>」（如设备 23 → App 拨 923+号码），不再受个位数限制。
# 池 = 1101~1199 + 1300~1999（1201~1220 已发给 App 端点，必须避开），新端点由服务端
# 渲染进 simvoice-gateways.conf（见 write_asterisk），不再要求安装脚本预先铺好。
LEGACY_GATEWAY_PREFIX = {"1101": "2", "1102": "3", "1103": "4", "1104": "5",
                         "1105": "6", "1106": "7", "1107": "8"}
GATEWAY_ENDPOINT_POOL = ([str(n) for n in range(1101, 1200)]
                         + [str(n) for n in range(1300, 2000)])

ADMIN_SIP_ENDPOINT = "1003"
APP_SIP_POOL = [str(n) for n in range(1201, 1300)] + [str(n) for n in range(2001, 3000)]
STATIC_APP_ENDPOINTS = {ADMIN_SIP_ENDPOINT} | {str(n) for n in range(1201, 1221)}
# 网页版（WebRTC）每个账号一个独立端点，从 3001 起。和 App 端点分开：
# App 走 UDP，网页走 WSS，同一账号两个端点可同时在线，来电时两边一起振铃。
# 【2026-11-29 用户定】每个账号的分机号 = 账号编号 × 10000 + 1：管理员（账号 1）10001，账号 2 → 20001，
# 账号 3 → 30001……号码跟账号走、稳定不变。不用 1001 / 2001：1001 是设备 1 的网关端点（拨号计划、AGI 写死），
# 2001~2999 是老 App 的 UDP 分机池；5 位起的号码和所有 4 位号段都不撞。
def web_endpoint_for(user_id):
    return str(int(user_id) * 10000 + 1)
# 写死在安装时 pjsip.conf 里的端点：1001（设备 1）和 1002（iPhone 客户端）。服务端不渲染、也改不了它们的密码。
# 1101~1107 自 2026-12-07 起和新端点一样按 device.sip_password 渲染进 simvoice-gateways.conf：
# 原来它们也写死在 pjsip.conf 里，移除设备时轮换的新密码只进了库、进不了 Asterisk，
# 板子拿到新密码后再也注册不上（9002/1102 真机复现）；快速安装的 pjsip.conf 本来就没有这几段。
STATIC_GATEWAY_ENDPOINTS = {"1001", "1002"}

# 每个账号最多 100 台 SIM 设备（新建与认领都校验）。
MAX_DEVICES_PER_ACCOUNT = 100

# 可以「按网关单独覆盖」的设置项 —— 只含跟这台网关本身有关的几项：
# 怎么接听、响铃多久、要不要录音、用哪种语言识别。其余（是否转写/翻译/通知/保留天数）仍是全局设置。
DEVICE_SETTING_KEYS = ("answer_mode", "answer_delay", "recording",
                       "transcribe_language", "transcribe_language_used")

def valid_device_settings(values):
    """校验「单台网关的设置覆盖」，返回过滤后的 dict。

    未知键一律**丢掉**（不因为多给了字段就整条拒绝）；已覆盖的键则严格校验取值。
    """
    if not isinstance(values, dict):
        raise ValueError("设置必须是对象")
    cleaned = {}
    for key, value in values.items():
        if key not in DEVICE_SETTING_KEYS:
            continue
        if key in ("answer_mode", "recording"):
            allowed = ("off", "immediate", "after_delay") if key == "answer_mode" else ("off", "automatic", "all")
            if value not in allowed: raise ValueError("设置选项无效")
        elif key == "answer_delay":
            # 上限收到 20 秒：设备 config.lua 的 SIP_RING_TIMEOUT_MS＝25000，
            # 响铃满 25 秒就挂断蜂窝来电 → 配 30/60 秒永远等不到「无人接听后接管」。App 侧本来就只给 5..20。
            if type(value) is not int or not 5 <= value <= 20: raise ValueError("设置超出范围")
        elif key == "transcribe_language":
            if value not in ("auto", "zh", "en"): raise ValueError("识别语言无效")
        else:   # transcribe_language_used
            if value not in ("", "zh", "en"): raise ValueError("识别语言无效")
        cleaned[key] = value
    return cleaned

def settings_with_defaults(stored):
    if not isinstance(stored, dict):
        stored = {}
    return {**DEFAULTS, **stored}

def capabilities_of(text):
    """ 能力声明：库里存成逗号串（空/None 视作没有），对外统一给成数组。"""
    return [item for item in (text or "").split(",") if item]

# 短信号码归一化：App 只保证「带 + 的号码」是 E.164，本地号码原样提交。
# 这里按这张卡的国家补码（只需要覆盖实际在用的几家；查不到的 MCC 一律拒绝，宁可报错也不猜国家）。
COUNTRY_CODE_BY_MCC = {"302": "1", "310": "1", "311": "1", "312": "1", "313": "1", "314": "1",
                       "315": "1", "316": "1", "460": "86", "454": "852", "466": "886",
                       "440": "81", "450": "82", "505": "61", "234": "44", "235": "44",
                       "262": "49", "208": "33", "724": "55"}

def device_mcc(db, device_id):
    try:
        row = db.execute("SELECT sim_mcc FROM device WHERE id=?", (int(device_id),)).fetchone()
        return row["sim_mcc"] if row else None
    except (sqlite3.OperationalError, TypeError, ValueError):
        return None

def normalize_sms_number(raw, mcc):
    """把用户输入的号码规范成 E.164；规范不了返回 None。

    · 已带 "+"：只校验格式，不动内容（老 App / 老用户行为不变）。
    · 以 00 开头：当国际冠码，去掉后补 "+"。
    · 短号 / 服务号（3–6 位；大陆卡下不是 11 位手机号、也不是 0 开头固话的）：原样返回纯数字。
    · 其余：按这张卡的国家补码，并去掉国内长途冠码 0（北美不加，号码本身就是 10 位）。
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.startswith("+"):
        digits = re.sub(r"[^0-9]", "", text)
        value = "+" + digits
        return value if re.fullmatch(r"\+[1-9][0-9]{6,14}", value) else None
    digits = re.sub(r"[^0-9]", "", text)
    if not digits:
        return None
    if digits.startswith("00") and len(digits) > 8:
        value = "+" + digits[2:]
    else:
        code = COUNTRY_CODE_BY_MCC.get(str(mcc or ""))
        if not code:
            return None
        # 服务号 / 短号（10010、95588、106…、北美 5–6 位短码）不是 E.164，原样交给卡发：
        # 补成 +8610010 后，App 里会和来信的 10010 分成两个对话（2026-12-02 用户反馈）。
        if 3 <= len(digits) <= 6 or (code == "86" and not re.fullmatch(r"1[3-9][0-9]{9}|0[0-9]{9,11}", digits)):
            return digits if len(digits) <= 20 else None
        if code != "1" and digits.startswith("0"):
            digits = digits[1:]
        value = "+" + code + digits
    return value if re.fullmatch(r"\+[1-9][0-9]{6,14}", value) else None

# 语音节点：美国是主控，也是默认节点。网关和 App 账号由 node_sync 自动同步到每个节点，所以任何 SIM 都能选任何节点。
VOICE_ROUTES = dict(SITE["voice_routes"])
# 线路显示名（App 设置页）：按用户在 DNS 里起的节点名（us / hk / usbakup），不显示内部代号 us1/us3。没配的用代号大写。
ROUTE_LABELS = dict(SITE.get("route_labels") or {})
# 节点自己的域名（测速用）：主控这台既是主控 user.simvoice.top 又是节点 us.simvoice.top。没配的用通话域名。
NODE_HOSTS = dict(SITE.get("node_hosts") or {})


def voice_nodes():
    """登录后给辅助工具 / App 的节点列表（换节点、改名只改主控配置，客户端不用重新打包）。只有域名，没有密钥。"""
    return [dict(route=name, name=ROUTE_LABELS.get(name) or name.upper(), host=NODE_HOSTS.get(name) or host,
                 main=name == "us1") for name, host in VOICE_ROUTES.items()]
# 中转（tools/relay = SimVoice 中转程序，例如装在阿里云北京的 Windows 上）：每个账号可以有一台自己的中转机。
# 中转程序用账号登录（和 App 一样），每 20 秒来拿一次对照表（/v1/relay/map），同时登记自己的公网 IPv4。
# 设备在选好的节点之外可以勾「经中转」：勾了就让板子把 SIP 和通话声音发到这个账号的中转机，中转机按板子选的节点
# 原样转过去；节点给这台网关端点设 media_address=中转 IP。App 照旧直连节点。主控只有 US1。
def _relay_host(site):
    """老配置（site_config 里写死一台中转机）：启动时迁成管理员账号的中转机。"""
    info = site.get("voice_relay")
    if not isinstance(info, dict):   # 兼容第一版：voice_relays = {"cn": {"host": ...}}
        info = next(iter((site.get("voice_relays") or {}).values()), None)
    host = str(info.get("host") or "") if isinstance(info, dict) else ""
    return host if public_ipv4(host) else None


def public_ipv4(text):
    """中转机地址只收公网 IPv4（节点的 media_address 要用）。"""
    try:
        ip = ipaddress.IPv4Address(str(text))
    except (ipaddress.AddressValueError, ValueError):
        return False
    return not any(ip in net for net in _NOT_PUBLIC)


_NOT_PUBLIC = [ipaddress.IPv4Network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.168.0.0/16", "224.0.0.0/4", "240.0.0.0/4")]
# Cloudflare 的地址（https://www.cloudflare.com/ips-v4）：中转程序经橙云域名来拿对照表时，来访 IP 是这些，
# 不是中转机自己的；记下来节点就会让板子把声音发给 Cloudflare（2026-12-07 记成过 104.22.49.42）。
_CLOUDFLARE = [ipaddress.IPv4Network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22")]


def cloudflare_ip(text):
    try:
        ip = ipaddress.IPv4Address(str(text))
    except (ipaddress.AddressValueError, ValueError):
        return False
    return any(ip in net for net in _CLOUDFLARE)


# 中转机心跳：超过 RELAY_DOWN_AFTER 秒没来拿对照表就当它挂了，
# 勾了中转的板子自动改回直连所选节点（电话不断），它回来后再自动切回中转。
RELAY_DOWN_AFTER = 180
RELAYS = {}          # owner_id → dict(host, seen, name, version)；镜像 relay 表，进程内读，重启从表恢复
RELAY_ALIVE = {}     # owner_id → 上次巡检时是否在线（只用来发现「刚掉线」）
RELAY_LOCK = threading.Lock()


# 【2026-12-12】管理员账号登录的中转机是「公用中转」：其他账号自己没有中转机时，他们的板子也能勾「经中转」，
# 走管理员这台（对照表里一并列出）。账号自己登录了中转机时仍优先用自己的。
def _shared_relay_owner():
    with RELAY_LOCK:
        for owner, info in RELAYS.items():
            if info.get("shared"):
                return owner
    return None


def relay_owner(owner):
    """这个账号的板子实际用哪个账号的中转机：自己的优先，没有就用管理员的公用中转；都没有返回 None。"""
    if owner is None:
        return None
    with RELAY_LOCK:
        if int(owner) in RELAYS:
            return int(owner)
    return _shared_relay_owner()


def relay_of(owner):
    key = relay_owner(owner)
    if key is None:
        return None
    with RELAY_LOCK:
        info = RELAYS.get(key)
        return dict(info) if info else None


def relay_alive(owner, now=None):
    info = relay_of(owner)
    now = time.time() if now is None else now
    return bool(info) and now - (info["seen"] or 0) < RELAY_DOWN_AFTER


def relay_hosts():
    with RELAY_LOCK:
        return {info["host"] for info in RELAYS.values()}


def relay_load(db):
    """从 relay 表恢复进程内镜像（启动时）。"""
    rows = db.execute("SELECT r.owner_id, r.host, r.seen, r.name, r.version, u.role FROM relay r "
                      "LEFT JOIN users u ON u.id=r.owner_id").fetchall()
    with RELAY_LOCK:
        RELAYS.clear()
        for row in rows:
            RELAYS[int(row["owner_id"])] = dict(host=row["host"], seen=row["seen"] or 0.0,
                                                name=row["name"] or "", version=row["version"] or "",
                                                shared=row["role"] == "admin")


def relay_register(db, owner, host, name="", version="", now=None):
    """中转机来拿对照表：登记 / 更新它的地址和心跳。返回是否要重写节点策略（新登记、换了 IP、刚从掉线恢复）。"""
    now = time.time() if now is None else now
    owner = int(owner)
    with RELAY_LOCK:
        old = dict(RELAYS[owner]) if owner in RELAYS else None
    was_alive = bool(old) and now - (old["seen"] or 0) < RELAY_DOWN_AFTER
    role = db.execute("SELECT role FROM users WHERE id=?", (owner,)).fetchone()
    shared = bool(role) and role["role"] == "admin"
    name, version = str(name or "")[:40], str(version or "")[:20]
    db.execute("INSERT INTO relay(owner_id,host,seen,name,version) VALUES(?,?,?,?,?) ON CONFLICT(owner_id) DO UPDATE SET "
               "host=excluded.host,seen=excluded.seen,name=excluded.name,version=excluded.version",
               (owner, host, now, name, version))
    with RELAY_LOCK:
        RELAYS[owner] = dict(host=host, seen=now, name=name, version=version, shared=shared)
        RELAY_ALIVE[owner] = True
    return not was_alive or not old or old["host"] != host


def relay_remove(db, owner):
    """中转程序退出登录：删掉这个账号的中转机，板子改回直连。返回原来有没有。"""
    db.execute("DELETE FROM relay WHERE owner_id=?", (int(owner),))
    with RELAY_LOCK:
        RELAY_ALIVE.pop(int(owner), None)
        return RELAYS.pop(int(owner), None) is not None


# ---------------------------------------------------------------- 下载（辅助工具拉板子脚本和烧录包）
# 目录：SIMVOICE_DOWNLOADS（默认 /var/lib/simvoice/downloads）
#   all/…        这台主控上所有账号都能下载（通用烧录包、脚本）
#   user-<id>/…  只给这个账号（带个人 Wi‑Fi 等的私有包）；和 all/ 同名时用自己的
# 辅助工具用账号登录后拿清单（sha256 + 相对路径），只下变了的文件，支持断点续传（Range）。
# 主控配了 SIMVOICE_RELAY_HTTPS_PORT 时，清单里附上这个账号中转机的备用地址和它的证书，主站连不上时走中转。

DOWNLOADS = os.environ.get("SIMVOICE_DOWNLOADS", "/var/lib/simvoice/downloads")
_SHA_CACHE = {}


def download_files(owner):
    """这个账号能下载的文件：{相对路径: 绝对路径}。跳过隐藏文件、未传完的 .part/.tmp 和符号链接。"""
    found = {}
    for sub in ("all", "user-%d" % int(owner)):
        base = os.path.join(DOWNLOADS, sub)
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not os.path.islink(os.path.join(root, d)))
            for name in files:
                full = os.path.join(root, name)
                if name.startswith(".") or name.endswith((".part", ".tmp")) or os.path.islink(full):
                    continue
                found[os.path.relpath(full, base).replace(os.sep, "/")] = full
    return found


def file_sha(full):
    info = os.stat(full)
    key = (info.st_size, info.st_mtime_ns)
    hit = _SHA_CACHE.get(full)
    if hit and hit[0] == key:
        return hit[1]
    digest = hashlib.sha256()
    with open(full, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    _SHA_CACHE[full] = (key, digest.hexdigest())
    return digest.hexdigest()


def relay_ca_base64():
    """中转入口证书的根（PEM 文件里最后一张），给辅助工具校验备用地址用；没配就返回空。只读公开证书。"""
    path_ = os.environ.get("SIMVOICE_RELAY_CA_CERT", "").strip()
    if not path_:
        return ""
    try:
        with open(path_, encoding="ascii") as handle:
            blocks = re.findall(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", handle.read(), re.S)
    except OSError:
        return ""
    return "".join(blocks[-1].split()) if blocks else ""


def download_manifest(owner):
    files = download_files(owner)
    lines, newest = [], 0
    for rel in sorted(files):
        try:
            newest = max(newest, os.stat(files[rel]).st_mtime)
            lines.append("%s  %s" % (file_sha(files[rel]), rel))
        except OSError:
            continue
    head = ["# v " + (time.strftime("%Y%m%d-%H%M%S", time.localtime(newest)) if newest else "empty")]
    port = os.environ.get("SIMVOICE_RELAY_HTTPS_PORT", "").strip()
    relay = relay_of(owner)
    ca = relay_ca_base64()
    if relay and port.isdigit() and ca:
        head.append("# mirror https://%s:%s" % (relay["host"], port))
        head.append("# mirror-ca " + ca)
    return "\n".join(head + lines) + "\n"


def relay_check_down(now=None):
    """有没有中转机刚刚超时（每台只报一次）。"""
    changed = False
    with RELAY_LOCK:
        owners = list(RELAYS)
    for owner in owners:
        alive = relay_alive(owner, now)
        with RELAY_LOCK:
            if RELAY_ALIVE.get(owner) and not alive:
                changed = True
            RELAY_ALIVE[owner] = alive
    return changed


# 旧 App 只会发 us；停用名单里的地址开机时迁回 us1。
VOICE_ROUTE_ALIASES = {"us": "us1"}
RETIRED_VOICE_HOSTS = tuple(SITE["retired_voice_hosts"])


def voice_route_of(sip_server):
    """把 device.sip_server 翻译成线路名（us1/us2/hk…，来自站点配置）；空或不认识的地址都算默认的 us1。"""
    for name, host in VOICE_ROUTES.items():
        if name != "us1" and sip_server == host:
            return name
    return "us1"


def route_test_score(sent, received, avg):
    """测速打分 0–100：丢包最要紧（每 1% 扣 6 分，最多扣 60），延迟其次（80 ms 以上每 8 ms 扣 1 分，最多扣 40）。"""
    if not sent or not received or avg is None:
        return 0
    loss = (sent - received) * 100.0 / sent
    score = 100 - min(60.0, loss * 6) - min(40.0, max(0.0, avg - 80) / 8)
    return max(0, min(100, int(round(score))))


def route_test_of(row):
    """把库里的测速记录整理给 App：线路名、网络、丢包、平均/最慢延迟、分数和时间。"""
    if not row["route_test"]:
        return None
    try:
        data = json.loads(row["route_test"])
    except ValueError:
        return None
    sent, received = data.get("sent") or 0, data.get("received") or 0
    return dict(route=data.get("route"), net=data.get("net"), sent=sent, received=received,
                loss=round((sent - received) * 100.0 / sent, 1) if sent else 100.0,
                avg=data.get("avg"), max=data.get("max"),
                score=route_test_score(sent, received, data.get("avg")), at=row["route_test_at"])


def store_route_test(db, device, data, now=None):
    """板子上报的线路测速：只收整数和已知的网络名，按 sip_host 换算成线路名。"""
    def number(key, upper):
        value = data.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= upper:
            raise ValueError()
        return value
    sent, received = number("sent", 50), number("received", 50)
    avg, maximum = number("avg", 60000), number("max", 60000)
    net, host = data.get("net"), data.get("sip_host")
    if not sent or received is None or received > sent or net not in ("usb", "cellular", "wifi", "ethernet"):
        raise ValueError()
    if not isinstance(host, str) or len(host) > 64:
        raise ValueError()
    route = voice_route_of(host)
    if host in relay_hosts():   # 经中转测的：算到这台设备所选的节点上
        row = db.execute("SELECT sip_server FROM device WHERE id=?", (device,)).fetchone()
        route = voice_route_of(row["sip_server"] if row else None)
    record = dict(route=route, net=net, sent=sent, received=received, avg=avg, max=maximum)
    db.execute("UPDATE device SET route_test=?,route_test_at=? WHERE id=?",
               (json.dumps(record), time.time() if now is None else now, device))


def _owner(row):
    try:
        return row["owner_id"]
    except (IndexError, KeyError):
        return None


def _col(row, key):
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def relay_wanted(row):
    """这台设备勾了「经中转」，而且机主有中转机。"""
    return bool(row["voice_relay"]) and relay_of(_owner(row)) is not None


def relay_fallback(row):
    """没勾中转、但直连连不上，主控临时让它经中转（check_relay_fallback）。用户的设置不变。"""
    return bool(_col(row, "relay_fb_since"))


def relay_on(row):
    """这台设备现在实际走不走中转：勾了（或正在自动兜底），且机主的中转机在线。"""
    return (relay_wanted(row) or relay_fallback(row)) and relay_alive(_owner(row))


def sip_target(row):
    """下发给网关的 SIP 地址：经中转时是机主中转机的 IP，否则是所选节点。"""
    return relay_of(_owner(row))["host"] if relay_on(row) else row["sip_server"]


def sip_host_matches(row):
    """网关上报的注册地址是否就是该连的地址（节点 + 是否经中转都对上）。"""
    if relay_on(row):
        return row["sip_host"] == relay_of(_owner(row))["host"]
    return row["sip_host"] not in relay_hosts() and voice_route_of(row["sip_host"]) == voice_route_of(row["sip_server"])


def relay_endpoints(db):
    """经中转的网关端点 → 机主中转机的 IP（节点据此给端点设 media_address）。中转机掉线的不列（改回直连）。"""
    result = {}
    for row in db.execute("SELECT sip_endpoint, owner_id FROM device WHERE sip_endpoint IS NOT NULL "
                          "AND (voice_relay=1 OR relay_fb_since IS NOT NULL)"):
        if relay_alive(row["owner_id"]):
            result[row["sip_endpoint"]] = relay_of(row["owner_id"])["host"]
    return result


def relay_map(db, owner):
    """给中转机的对照表：这个账号勾了中转的网关端点（SIP 用户名）→ 它选的节点；以及全部节点。不含任何密码。"""
    endpoints = {}
    for row in db.execute("SELECT id, name, sip_endpoint, sip_server, owner_id FROM device "
                          "WHERE sip_endpoint IS NOT NULL AND (voice_relay=1 OR relay_fb_since IS NOT NULL)"):
        if relay_owner(row["owner_id"]) != int(owner):
            continue   # 别的中转机负责（或没有中转机）
        endpoints[row["sip_endpoint"]] = dict(node=VOICE_ROUTES[voice_route_of(row["sip_server"])],
                                              route=voice_route_of(row["sip_server"]),
                                              name=row["name"] or ("SIM%d" % row["id"]))
    return dict(endpoints=endpoints, nodes=dict(VOICE_ROUTES), master=VOICE_ROUTES["us1"])


def voice_routes_for(endpoint):
    """这台网关能选哪些线路：没有语音端点的（只收发短信）不用选，其余都能选所有节点。"""
    return list(VOICE_ROUTES) if endpoint else ["us1"]


def voice_route_ready(row, online):
    """网关是否已连上这张卡选的线路；网关脚本太旧、没上报过时返回 None，App 不显示状态。"""
    if not row["sip_state_at"]:
        return None
    return bool(online and row["sip_up"] and sip_host_matches(row))


def store_sip_state(db, device, data):
    up, host = data.get("sip_up"), data.get("sip_host")
    if isinstance(up, bool) and isinstance(host, str) and re.fullmatch(r"[A-Za-z0-9.\-]{1,64}", host):
        db.execute("UPDATE device SET sip_up=?,sip_host=?,sip_state_at=? WHERE id=?",
                   (int(up), host, time.time(), device))


# 【2026-11-18】注册状态由本机 Asterisk 判断，不等网关再发 HTTPS 来报告。
# 网关一注册到主控（US1），Asterisk 就写进 astdb；主控每秒只读扫一次，看到新的注册就标成已连上。
# 跨国线路差时网关的 HTTPS 常卡几十秒到几分钟，这样 App 能更早显示「在线」。
# 只看 US1 本机：香港/US2 的注册仍由网关自己上报。
ASTDB_PATH = os.environ.get("SIMVOICE_ASTDB", "/var/lib/asterisk/astdb.sqlite3")
REGISTRATION_SCAN_SECONDS = 1


def local_registrations(astdb_path=ASTDB_PATH):
    """只读本机 Asterisk 的注册记录，返回 {端点: 过期时间}；读不到返回 None。"""
    try:
        db = sqlite3.connect("file:%s?mode=ro" % astdb_path, uri=True, timeout=1)
    except sqlite3.Error:
        return None
    try:
        rows = db.execute("SELECT value FROM astdb WHERE key LIKE '/registrar/contact/%'").fetchall()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    result = {}
    for (value,) in rows:
        try:
            data = json.loads(value)
            endpoint, expires = data.get("endpoint"), int(data.get("expiration_time"))
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(endpoint, str):
            result[endpoint] = max(result.get(endpoint, 0), expires)
    return result


class RegistrationWatch:
    """记下每个端点最近一次「新注册或续注册」被看到的时间，据此把网关标成已连上 US1。

    只把状态往「已连上」改：断开仍以网关自己的上报为准。网关的上报比最近一次注册更新时听网关的，
    这样迟到的旧上报和这里不会来回打架，下一次续注册又会重新标上。
    """

    def __init__(self):
        self.known = None      # 上一轮看到的 {端点: 过期时间}；第一轮只做基准
        self.fresh = {}        # 端点 → 看到它注册/续注册的时间

    def scan(self, db, current, now=None):
        now = time.time() if now is None else now
        if current is None:
            return []
        if self.known is not None:
            for endpoint, expires in current.items():
                if self.known.get(endpoint) != expires and expires > now:
                    self.fresh[endpoint] = now
        self.known = current
        marked = []
        for endpoint, seen_at in list(self.fresh.items()):
            if current.get(endpoint, 0) <= now:
                del self.fresh[endpoint]
                continue
            row = db.execute("SELECT id,sip_server,sip_up,sip_host,sip_state_at FROM device WHERE sip_endpoint=?",
                             (endpoint,)).fetchone()
            if not row or voice_route_of(row["sip_server"]) != "us1":
                continue
            if row["sip_up"] and voice_route_of(row["sip_host"]) == "us1":
                continue
            if row["sip_state_at"] and row["sip_state_at"] >= seen_at:
                continue
            db.execute("UPDATE device SET sip_up=1,sip_host=?,sip_state_at=? WHERE id=?",
                       (VOICE_ROUTES["us1"], now, row["id"]))
            check_route_switch(db, row["id"], now)
            marked.append(row["id"])
        return marked


def registration_watch_loop(path, astdb_path=ASTDB_PATH):
    """后台线程：读不到 astdb（没装 Asterisk、没权限）就什么都不做，网关上报照常有效。"""
    watch = RegistrationWatch()
    while True:
        try:
            current = local_registrations(astdb_path)
            if current is not None:
                with connect(path) as db:
                    watch.scan(db, current)
        except Exception as error:
            print("registration watch failed: %s" % type(error).__name__, flush=True)
        time.sleep(REGISTRATION_SCAN_SECONDS)


# App 手动测速：请求多久内有效（板子不在线就作废），以及多久内重复点不重新计时。
ROUTE_TEST_REQUEST_TTL = device_link.ROUTE_TEST_TTL
ROUTE_TEST_REPEAT_SECONDS = 15


def take_route_test_request(db, device, now=None):
    """poll 时取走 App 的测速请求：有效期内返回 True 并清空，过期的直接清掉。"""
    now = time.time() if now is None else now
    row = db.execute("SELECT route_test_requested_at FROM device WHERE id=?", (device,)).fetchone()
    if not row or not row["route_test_requested_at"]:
        return False
    db.execute("UPDATE device SET route_test_requested_at=NULL WHERE id=?", (device,))
    return now - row["route_test_requested_at"] < ROUTE_TEST_REQUEST_TTL


# 网关切到新线路后，这么久还没注册上就自动切回原线路；route_failed 在 App 上提示这么久。
ROUTE_SWITCH_TIMEOUT = 180
ROUTE_FAILED_NOTICE = 600


def check_route_switch(db, device, now=None):
    """切线路的结果判定。从网关报告已换到新地址开始计时（换之前可能正在通话，不算失败）。

    注册成功就结束判定；超时没注册上就把 sip_server 改回原线路，网关下次心跳照常切回去。
    只切回一次：原线路也连不上时不会来回切。返回切回时失败的线路名，其余情况返回 None。
    """
    now = time.time() if now is None else now
    row = db.execute("SELECT sip_server,voice_relay,owner_id,sip_up,sip_host,route_prev,relay_prev,route_wait_since,"
                     "relay_fb_since FROM device WHERE id=?", (device,)).fetchone()
    if not row or not row["route_prev"]:
        return None
    if not sip_host_matches(row):
        return None
    if row["sip_up"]:
        db.execute("UPDATE device SET route_prev=NULL,relay_prev=NULL,route_wait_since=NULL WHERE id=?", (device,))
        return None
    if not row["route_wait_since"]:
        db.execute("UPDATE device SET route_wait_since=? WHERE id=?", (now, device))
        return None
    if now - row["route_wait_since"] < ROUTE_SWITCH_TIMEOUT:
        return None
    failed = voice_route_of(row["sip_server"])
    if voice_route_of(row["route_prev"]) == failed and bool(row["relay_prev"]) != bool(row["voice_relay"]):
        failed = "中转"   # 只是开关中转没连上
    # relay_prev 为 NULL = 这次是家用包自动勾的中转（用户没碰过开关）：退回「没设置过」，
    # 过 RELAY_DEFAULT_RETRY 再自动试；不推提醒（不是用户的操作）。记成 0 会让它永远不再自动勾。
    automatic = row["relay_prev"] is None
    db.execute("UPDATE device SET sip_server=?,voice_relay=?,route_prev=NULL,relay_prev=NULL,route_wait_since=NULL,"
               "route_failed=?,route_failed_at=? WHERE id=?",
               (row["route_prev"], None if automatic else int(bool(row["relay_prev"])), failed, now, device))
    return None if automatic else failed


def select_voice_route(db, device, route, relay=None, automatic=False):
    """用户选节点 / 开关「经阿里云中转」（relay=None 表示不改）。返回中转开关有没有变。

    切回还在等待结果时的原设置，等于取消判定，不再反过来切。
    automatic=True（家用包自动勾中转）：relay_prev 记 NULL，失败时退回「没设置过」而不是「关」。"""
    row = db.execute("SELECT sip_server,voice_relay,owner_id,route_prev,relay_prev FROM device WHERE id=?", (device,)).fetchone()
    current, current_relay = voice_route_of(row["sip_server"]), relay_wanted(row)
    relay = current_relay if relay is None else bool(relay and relay_of(row["owner_id"]))
    if route == current and relay == current_relay:
        # HTTP 重试/重复点击不能重置正在进行的 180 秒超时。
        return False
    elif row["route_prev"] and voice_route_of(row["route_prev"]) == route and bool(row["relay_prev"]) == relay:
        previous, previous_relay = None, None
    else:
        previous, previous_relay = VOICE_ROUTES[current], None if automatic else int(current_relay)
    db.execute("UPDATE device SET sip_server=?,voice_relay=?,route_prev=?,relay_prev=?,route_wait_since=NULL,"
               "route_failed=NULL,route_failed_at=NULL,relay_fb_since=NULL,relay_fb_wait=NULL WHERE id=?",
               (VOICE_ROUTES[route], int(relay), previous, previous_relay, device))
    return relay != current_relay


RELAY_DEFAULT_RETRY = 3600   # 自动勾中转没连上，退回直连后隔多久再自动试

# 直连兜底（2026-12-07）：国内的板子没勾中转、所选节点直连连不上时，自动临时经机主的中转机（阿里云）连同一个节点；
# 经中转 RELAY_FALLBACK_RETRY 后回头再试直连，还不行就再经中转。用户的设置（节点、中转开关）始终不变，
# App 打电话照旧连节点（节点不变，只是板子那一段绕阿里云）。只对出口在国内（egress_cc=CN）的板子生效。
RELAY_FALLBACK_AFTER = 180
RELAY_FALLBACK_RETRY = 3600


def check_relay_fallback(db, device, now=None):
    """心跳 / sip-state 后调用。返回 True = 这台板子该连的地址变了（调用方要同步节点策略）。"""
    now = time.time() if now is None else now
    row = db.execute("SELECT sip_endpoint,sip_server,voice_relay,owner_id,claimed,egress_cc,sip_up,sip_host,"
                     "route_prev,relay_fb_since,relay_fb_wait FROM device WHERE id=?", (device,)).fetchone()
    if not row:
        return False
    active = bool(row["relay_fb_since"])
    eligible = bool(row["sip_endpoint"] and row["claimed"] and not row["voice_relay"] and not row["route_prev"]
                    and row["egress_cc"] == "CN" and relay_alive(row["owner_id"]))
    if not eligible:
        if active or row["relay_fb_wait"]:
            db.execute("UPDATE device SET relay_fb_since=NULL,relay_fb_wait=NULL WHERE id=?", (device,))
        return active
    if not sip_host_matches(row):
        return False             # 板子还没换到该连的地址（可能在通话），先不计时
    if row["sip_up"]:
        if row["relay_fb_wait"]:
            db.execute("UPDATE device SET relay_fb_wait=NULL WHERE id=?", (device,))
        if active and now - row["relay_fb_since"] >= RELAY_FALLBACK_RETRY:
            db.execute("UPDATE device SET relay_fb_since=NULL,relay_fb_wait=NULL WHERE id=?", (device,))
            print("RELAY_FALLBACK device=%s retry_direct" % device, flush=True)
            return True
        return False
    if not row["relay_fb_wait"]:
        db.execute("UPDATE device SET relay_fb_wait=? WHERE id=?", (now, device))
        return False
    if now - row["relay_fb_wait"] < RELAY_FALLBACK_AFTER:
        return False
    # 当前这条（直连或兜底中转）连续不通：换另一条。两条都不通就来回试，每条给 3 分钟。
    db.execute("UPDATE device SET relay_fb_since=?,relay_fb_wait=NULL WHERE id=?",
               (None if active else now, device))
    print("RELAY_FALLBACK device=%s %s" % (device, "relay_failed_back_to_direct" if active else "direct_failed_use_relay"),
          flush=True)
    return True


def apply_relay_default(db, device, data, now=None):
    """家用烧录包（预置了家里 Wi‑Fi，人在国内）的板子心跳带 relay_default=1，「经中转」开关从没设过（NULL）、已认领时：
    - 有香港节点（hk）：默认选香港、直连；连不上由 check_relay_fallback 自动经阿里云兜底。
    - 没有香港节点（老配置）：机主有中转机时自动勾中转，节点不变；用户关掉存成 0 不再勾回；
      自动勾上后 3 分钟没注册上会退回「没设置过」（check_route_switch），隔 RELAY_DEFAULT_RETRY 再试。
    返回 True = 这次改了（调用方要马上同步节点策略）。"""
    if data.get("relay_default") != 1:
        return False
    now = time.time() if now is None else now
    row = db.execute("SELECT sip_server,voice_relay,owner_id,claimed,route_failed,route_failed_at "
                     "FROM device WHERE id=?", (device,)).fetchone()
    if not row or row["voice_relay"] is not None or not row["claimed"]:
        return False
    if "hk" in VOICE_ROUTES:
        db.execute("UPDATE device SET sip_server=?,voice_relay=0,route_prev=NULL,relay_prev=NULL,route_wait_since=NULL,"
                   "relay_fb_since=NULL,relay_fb_wait=NULL WHERE id=?", (VOICE_ROUTES["hk"], device))
        return True
    if relay_of(row["owner_id"]) is None:
        return False
    if row["route_failed"] == "中转" and row["route_failed_at"] and now - row["route_failed_at"] < RELAY_DEFAULT_RETRY:
        return False
    return select_voice_route(db, device, voice_route_of(row["sip_server"]), True, automatic=True)


def report_route_failure(db, path, device, failed):
    """切回后推一条提醒；提醒失败不能影响网关心跳。"""
    if not failed:
        return
    try:
        row = db.execute("SELECT name,owner_id,sip_server FROM device WHERE id=?", (device,)).fetchone()
        notify_push(db, path, row["owner_id"], "%s 线路连不上" % (row["name"] or "SIM%d" % device),
                    "%s 线路 3 分钟没连上，已自动切回 %s" % (failed.upper(), voice_route_of(row["sip_server"]).upper()))
    except Exception as error:
        print("route failure notify failed: %s" % type(error).__name__, flush=True)


# 型号前缀对应的品牌。以后接入其他品牌只改这里，App 不用更新。
MODEL_BRANDS = (("air", "合宙"),)


def model_display(model):
    """把设备上报的型号变成 App 显示的名字，例如 Air780EHV → 合宙 Air780EHV。"""
    if not model:
        return None
    lowered = model.lower()
    for prefix, brand in MODEL_BRANDS:
        if lowered.startswith(prefix):
            return "%s %s%s" % (brand, prefix.capitalize(), model[len(prefix):])
    return model


OTA_STUCK_SECONDS = 3600

def ota_effective_state(db, device, raw, state, now=None):
    """给 App 看的升级状态。raw = 板子原样上报的，state = 已按版本清理过的。
    老脚本（2.4.2 以前）装失败回到原版本后会一直报 installing / downloaded：板子原样报的同一状态
    持续超过 1 小时就按 up_to_date 给 App（之后重复上报也一直这样，不重新计时）。
    只有板子报的状态真的变了（例如新一次升级先报 checking）才重新计时。"""
    now = time.time() if now is None else now
    row = db.execute("SELECT ota_raw, ota_state_at FROM device WHERE id=?", (device,)).fetchone()
    if not isinstance(raw, str):
        return state
    if row is None or row[0] != raw or row[1] is None:
        db.execute("UPDATE device SET ota_raw=?, ota_state_at=? WHERE id=?", (raw, now, device))
        started = now
    else:
        started = row[1]
    if state in ("installing", "downloaded") and now - started > OTA_STUCK_SECONDS:
        return "up_to_date"
    return state


def device_update_info(row):
    """这台设备能不能用 App 更新，以及能更新到哪个版本。"""
    info = dict(latest_version=None, update_available=False, update_supported=False)
    version = row["version"]
    if version and not fota_newer(version, FOTA_BUTTON_MIN):
        info["update_supported"] = True
    manifest = fota_manifest(FIRMWARE_DIR, row["model"] or "", strict=FOTA_STRICT, imei=row["imei"] or "")
    if manifest:
        info["latest_version"] = manifest["version"]
        info["update_available"] = bool(version) and fota_newer(version, manifest["version"])
    return info


def parse_wifi_config(data):
    """校验 App 提交的 WiFi。返回 (名称, 密码)；密码为 None 表示不修改，名称为空表示清除。"""
    ssid, password = data.get("ssid"), data.get("password")
    if not isinstance(ssid, str) or len(ssid.encode()) > 32:
        raise ValueError("WiFi 名称最长 32 字节")
    if not ssid:
        return "", ""
    if password is not None:
        if not isinstance(password, str):
            raise ValueError("WiFi 密码无效")
        # 空串 = 开放网络；WPA 密码是 8~63 个字符。
        if password and not 8 <= len(password.encode()) <= 63:
            raise ValueError("WiFi 密码要 8 到 63 位")
    return ssid, password


def dtls_on(row):
    """这台网关的语音要不要走 DTLS-SRTP 加密：板子报了能力、开关没关、所选节点不是主控本机（主控的 Asterisk 没配加密）。
    板子和节点必须同时按这个结果配置，否则节点发来的加密 offer 板子答不上，通话无声。"""
    try:
        cap, want, server, endpoint = row["media_sec"], row["media_dtls"], row["sip_server"], row["sip_endpoint"]
    except (IndexError, KeyError):
        return False
    # 2026-12-12 实测：节点（Asterisk 无 ICE）把 DTLS 握手回包发往板子 SDP 里的内网地址，经 NAT / 中转收不到，
    # 通话无声。中转程序支持回包路由之前，只对手动打开（media_dtls=1）的板子开，默认关。
    return cap == "dtls" and want == 1 and bool(endpoint) and voice_route_of(server) != "us1"


def dtls_endpoints(db):
    return sorted(row["sip_endpoint"] for row in db.execute(
        "SELECT media_sec, media_dtls, sip_server, sip_endpoint FROM device WHERE media_sec='dtls'") if dtls_on(row))


def store_media_sec(db, device, data):
    """板子上报的加密能力；变了返回 True（要重写节点策略）。老板子不报，保持 NULL。"""
    value = data.get("media_sec")
    if value not in ("dtls", "none"):
        return False
    row = db.execute("SELECT media_sec FROM device WHERE id=?", (device,)).fetchone()
    if not row or row["media_sec"] == value:
        return False
    db.execute("UPDATE device SET media_sec=? WHERE id=?", (value, device))
    return True


def store_device_hardware(db, device, data):
    """保存设备上报的硬件信息；不合法的值直接忽略，不影响心跳。"""
    if data.get("sim_type") in SIM_TYPES:
        db.execute("UPDATE device SET sim_type=? WHERE id=?", (data["sim_type"], device))
    caps = data.get("net_caps")
    if isinstance(caps, list) and len(caps) <= 8 and all(isinstance(c, str) and c in device_link.LINK_POLICY for c in caps):
        db.execute("UPDATE device SET net_caps=? WHERE id=?", (",".join(caps), device))
    # 只有走 USB 桥接时才有所在系统；换回别的网络就清掉。
    bridge = data.get("bridge_os")
    net = data.get("net")
    if isinstance(net, str) and net in device_link.LINK_POLICY:
        db.execute("UPDATE device SET bridge_os=? WHERE id=?",
                   (bridge if net == "usb" and bridge in BRIDGE_SYSTEMS else None, device))
    rev = data.get("wifi_rev")
    if isinstance(rev, int) and not isinstance(rev, bool):
        db.execute("UPDATE device SET wifi_applied_rev=? WHERE id=?", (rev, device))
    rssi = data.get("wifi_rssi")
    if isinstance(rssi, int) and not isinstance(rssi, bool) and -127 <= rssi <= 0:
        db.execute("UPDATE device SET wifi_rssi=? WHERE id=?", (rssi, device))
    store_cell_usage(db, device, data)


def _count(value, limit):
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= limit


def store_cell_usage(db, device, data):
    """只走 Wi‑Fi 的板子（Air8000W）上报的「本次开机 4G 用量」：应当一直为 0。

    设备报分段计数（GB + 字节，避开 32 位整数上限）、本次开机时长和开机标识。按开机标识分段：
    换了开机标识，把上一次开机的最后读数并进 prior，本次从设备读数重新算，不会把旧开机的数算进本次。
    这是设备自己报的数，不是运营商账单。
    """
    boot = data.get("boot_id")
    if not (isinstance(boot, str) and re.fullmatch(r"[0-9A-Fa-f]{1,16}", boot)):
        return
    parts = [data.get(k) for k in ("cell_up_gb", "cell_up_b", "cell_down_gb", "cell_down_b")]
    if not all(_count(v, 2 ** 31) for v in parts):
        return
    up = parts[0] * 2 ** 30 + parts[1]
    down = parts[2] * 2 ** 30 + parts[3]
    uptime = data.get("cell_uptime") if _count(data.get("cell_uptime"), 10 ** 9) else None
    blocked = data.get("cell_blocked") if _count(data.get("cell_blocked"), 10 ** 9) else None
    row = db.execute("SELECT cell_usage FROM device WHERE id=?", (device,)).fetchone()
    old = {}
    if row and row["cell_usage"]:
        try:
            old = json.loads(row["cell_usage"])
        except ValueError:
            old = {}
    prior_up, prior_down = old.get("prior_up", 0), old.get("prior_down", 0)
    if old.get("boot_id") and old.get("boot_id") != boot:
        prior_up += old.get("up", 0)
        prior_down += old.get("down", 0)
    usage = dict(boot_id=boot, up=up, down=down, uptime=uptime, blocked=blocked,
                 data_off=data.get("cell_data") == "off", prior_up=prior_up, prior_down=prior_down,
                 at=time.time())
    db.execute("UPDATE device SET cell_usage=? WHERE id=?", (json.dumps(usage), device))


def cell_usage_of(row):
    """给 App 的 4G 用量：本次开机上下行、开机时长、记录以来合计。没上报过为 None。"""
    try:
        usage = json.loads(row["cell_usage"]) if row["cell_usage"] else None
    except ValueError:
        usage = None
    if not usage:
        return None
    return dict(up=usage.get("up", 0), down=usage.get("down", 0), uptime=usage.get("uptime"),
                total_up=usage.get("prior_up", 0) + usage.get("up", 0),
                total_down=usage.get("prior_down", 0) + usage.get("down", 0),
                blocked=usage.get("blocked"), data_off=bool(usage.get("data_off")), at=usage.get("at"))


def pending_wifi_config(db, device):
    """设备支持 WiFi 且还没应用最新配置时，返回要下发的内容。"""
    row = db.execute("SELECT net_caps,wifi_ssid,wifi_password,wifi_rev,wifi_applied_rev FROM device WHERE id=?",
                     (device,)).fetchone()
    if not row or not row["wifi_rev"] or row["wifi_rev"] == row["wifi_applied_rev"]:
        return None
    if "wifi" not in (row["net_caps"] or "").split(","):
        return None
    return dict(ssid=row["wifi_ssid"] or "", password=row["wifi_password"] or "", rev=row["wifi_rev"])


EGRESS_REFRESH = 86400   # 同一个 IP 隔一天重查一次运营商（ip2asn 每月更新）


def store_egress(db, device, ip, now=None):
    """记录板子这次连主控用的出口 IP；IP 变了（或隔了一天）才重查运营商。"""
    now = time.time() if now is None else now
    if not ip or not re.fullmatch(r"[0-9a-fA-F:.]{2,45}", ip):
        return
    row = db.execute("SELECT egress_ip, egress_at FROM device WHERE id=?", (device,)).fetchone()
    if row and row["egress_ip"] == ip and row["egress_at"] and now - row["egress_at"] < EGRESS_REFRESH:
        return
    info = ip_isp.lookup(ip)
    if info is None and ip.count(".") != 3:
        return          # IPv6 / 内网地址：不覆盖已有的记录
    db.execute("UPDATE device SET egress_ip=?, egress_asn=?, egress_cc=?, egress_name=?, egress_at=? WHERE id=?",
               (ip, info["asn"] if info else None, info["cc"] if info else None,
                info["name"] if info else None, now, device))


def egress_of(row):
    if not row["egress_ip"]:
        return None
    zh, en = ip_isp.friendly(row["egress_asn"], row["egress_name"]) if row["egress_asn"] else (None, None)
    return dict(ip=row["egress_ip"], asn=row["egress_asn"], cc=row["egress_cc"], isp_zh=zh, isp_en=en)


def list_devices(db, now=None, owner_id=None):
    """设备清单（**绝不返回 token**）。online 沿用旧口径：90 秒内有心跳算在线。

    只读 id/名字/位置/能力/在线/运营商与号码；token 是凭据，任何情况下都不出接口。
    【多租户 2026-10-29】owner_id 不为空时只列该账号的设备。
    """
    now = time.time() if now is None else now
    items = []
    # 只列「已绑定到本账户」的设备；未认领的（claimed=0）不出现，
    # 等 App 用「IMEI + 手机号」认领后才成为一张 SIM。
    sql = ("SELECT id,log_gen,name,location,capabilities,seen,version,sim_mcc,mnc,own,imei,sip_endpoint,dial_prefix,ota_state,sip_server,voice_relay,owner_id,sip_up,sip_host,sip_state_at,route_failed,route_failed_at "
           ",net,model,update_requested_at,reboot_requested_at,sim_type,net_caps,bridge_os,wifi_ssid,wifi_password,wifi_rev,wifi_applied_rev,route_test,route_test_at"
           ",wifi_rssi,cell_usage,net_api,log_until,egress_ip,egress_asn,egress_cc,egress_name"
           ",quiet_fly,quiet_fly_at,relay_fb_since"
           " FROM device WHERE claimed=1")
    args = ()
    if owner_id is not None:
        sql += " AND owner_id=?"
        args = (int(owner_id),)
    sql += " ORDER BY id"
    for row in db.execute(sql, args):
        items.append(dict(id=row["id"], name=row["name"] or ("SIM%d" % row["id"]),
                          location=row["location"] or "", capabilities=capabilities_of(row["capabilities"]),
                          online=bool(row["seen"] and now - row["seen"] < 90), mcc=row["sim_mcc"],
                          mnc=row["mnc"], own=row["own"], imei=row["imei"], last_seen=row["seen"], is_default=row["id"] == 1,
                          # 打电话用哪台网关：sip_endpoint=Asterisk 端点；
                          # dial_prefix=App 拨号时在号码前加的那一位（空 = 不加，走历史路径=设备 1）。
                          sip_endpoint=row["sip_endpoint"], dial_prefix=row["dial_prefix"] or "",
                          # 语音线路：App 打电话连 sip_host，设置页按 routes 显示可选项。
                          route=voice_route_of(row["sip_server"]),
                          routes=voice_routes_for(row["sip_endpoint"]),
                          route_labels={r: ROUTE_LABELS.get(r) or r.upper() for r in voice_routes_for(row["sip_endpoint"])},
                          sip_host=VOICE_ROUTES[voice_route_of(row["sip_server"])],
                          # 经中转：每台设备自己勾；relay_available=机主登录过中转程序才显示勾选框，relay_name=中转机名字。
                          relay=relay_wanted(row), relay_available=relay_of(row["owner_id"]) is not None,
                          relay_name=(relay_of(row["owner_id"]) or {}).get("name") or None,
                          relay_down=relay_wanted(row) and not relay_alive(row["owner_id"]),
                          # 没勾中转，但直连连不上，主控正临时让它经中转（App 可提示「已自动经中转」）。
                          relay_fallback=relay_fallback(row) and relay_alive(row["owner_id"]),
                          route_ready=voice_route_ready(row, bool(row["seen"] and now - row["seen"] < 90)),
                          # 刚因为连不上而自动切回时，这里是连不上的线路名，App 据此提示。
                          route_failed=row["route_failed"] if row["route_failed_at"]
                          and now - row["route_failed_at"] < ROUTE_FAILED_NOTICE else None,
                          # 升级状态透出给 App/验收；没上报过为 None。
                          ota_state=row["ota_state"], version=row["version"],
                          # 硬件信息：品牌型号和当前使用的网络（cellular/wifi/ethernet/usb）。
                          model=row["model"], model_name=model_display(row["model"]), net=row["net"],
                          update_pending=bool(row["update_requested_at"]),
                          # 一键重启：请求是否还没被设备取走；脚本太旧时 App 不显示按钮。
                          reboot_pending=bool(row["reboot_requested_at"]),
                          reboot_supported=bool(row["version"] and not fota_newer(row["version"], REBOOT_MIN_VERSION)),
                          # 硬件 SIM 还是 eSIM；设备支持哪些网络；PC 桥接在什么系统上。
                          sim_type=row["sim_type"], net_caps=(row["net_caps"] or "").split(",") if row["net_caps"] else [],
                          bridge_os=row["bridge_os"],
                          # WiFi 密码绝不返回给 App，只告诉它有没有设置。
                          wifi_ssid=row["wifi_ssid"] or "", wifi_secured=bool(row["wifi_password"]),
                          wifi_pending=bool(row["wifi_rev"]) and row["wifi_rev"] != row["wifi_applied_rev"],
                          # 只走 Wi‑Fi 的板子：Wi‑Fi 信号和「设备报告的 4G 用量」（应为 0）；别的板子为 None。
                          wifi_rssi=row["wifi_rssi"], cell_usage=cell_usage_of(row),
                          # 最近一次线路测速；没测过为 None。App 用 score 画绿到红的条。
                          route_test=route_test_of(row),
                          # 支持上网方式协议 v1（App 据此显示新的「上网方式」页）。
                          network_api=bool(row["net_api"]),
                          # 诊断日志：脚本够新才显示；log_until = 开关到期时间（关着为 None）。
                          log_supported=device_log.supported(row["version"], row["log_gen"], fota_newer),
                          log_until=device_log.state_of(row, now),
                          # 出口网络：板子连主控用的公网 IP 和运营商；还没记录过为 None。
                          egress=egress_of(row),
                          # 定时关机：脚本够新才支持；quiet_fly = 板子现在按计划关着手机网络（飞行模式）。
                          quiet_off_supported=bool(row["version"] and not fota_newer(row["version"], QUIET_OFF_MIN_VERSION)),
                          quiet_fly=bool(row["quiet_fly"]), quiet_fly_at=row["quiet_fly_at"] if row["quiet_fly"] else None,
                          **device_update_info(row)))
    return items

# ------------------------------------------------------------------ APNs 推送
def push_tokens_for(db, owner_id, kind="alert", only_cancel_voip=False):
    """这个账号名下的某类推送 token（alert=普通通知，voip=PushKit 来电唤醒）。

    【来电取消 2026-10-31】only_cancel_voip=True 时只返回注册时声明支持取消推送的 token：
    取消推送（reason=ended）发给他们才不会被老版本误报成新来电。
    """
    try:
        sql = "SELECT token FROM push_tokens WHERE user_id=? AND kind=?"
        if only_cancel_voip:
            sql += " AND cancel_voip=1"
        return [row[0] for row in db.execute(sql, (int(owner_id), kind))]
    except (sqlite3.OperationalError, TypeError):
        return []

def drop_push_tokens(path, tokens, voice_root=None):
    """删掉苹果已经判定失效的 token（回 410 Unregistered）。"""
    if not tokens:
        return
    with connect(path) as db:
        db.executemany("DELETE FROM push_tokens WHERE token=?", [(token,) for token in tokens])
        db.commit()
    try:
        write_policy(path, voice_root)
    except Exception as error:
        print("drop_push_tokens: write_policy failed (will retry on next dead token): %s" % error)

def app_recently_active(db, owner_id, seconds=15.0):
    """这台账号最近有没有 App 在轮询（resolve_session 每次请求都会写 sessions.last_seen）。

    有 → 手机就在前台/后台活着，原有的本地通知马上会弹，服务器不必再推一次（避免重复通知）；
    没有 → App 被挂起或被杀，这时候才需要 APNs。
    """
    try:
        row = db.execute("SELECT MAX(last_seen) FROM sessions WHERE user_id=?", (int(owner_id),)).fetchone()
    except (sqlite3.OperationalError, TypeError):
        return False
    return bool(row and row[0] and time.time() - row[0] < seconds)

def notification_body(text, empty="（空短信）"):
    """推送正文：与原短信一致，太长就截断（通知中心不会显示超长内容）。"""
    text = (text or "").strip()
    if not text:
        return empty
    return text if len(text) <= 200 else text[:200] + "…"

def notify_app_enabled(db, owner_id):
    """这个账号要不要收 App 的普通通知（新短信、转写完成）。

    【R2 2026-11-01】真值只来自账号自己的设置 user_preferences.notify_app，没设过按默认开。
    来电的推送**不看**这个开关：CallKit 必须靠 VoIP 推送才能锁屏弹出来电，关掉就等于接不到电话。
    """
    if owner_id is None:
        return False
    try:
        row = db.execute("SELECT data FROM user_preferences WHERE owner_id=?", (int(owner_id),)).fetchone()
    except (sqlite3.OperationalError, TypeError, ValueError):
        return True
    try:
        stored = json.loads(row[0]) if row else {}
    except ValueError:
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    return bool(stored.get("notify_app", DEFAULTS["notify_app"]))

def notify_push(db, path, owner_id, title, body, ident=None, respect_app_setting=True, voice_root=None):
    """把一个提醒推给这个账号的手机。没配置 APNs、没登记 token、或 App 正在轮询时都直接跳过。

    respect_app_setting=False 只给「来电响铃兜底」用：那是通话能力的一部分，不受普通通知开关影响。
    """
    if owner_id is None or not apns.configured():
        return
    if respect_app_setting and not notify_app_enabled(db, owner_id):
        return
    if app_recently_active(db, owner_id):
        return
    tokens = push_tokens_for(db, owner_id)
    if not tokens:
        return
    apns.enqueue(tokens, title, body, ident, on_dead=lambda dead: drop_push_tokens(path, dead, voice_root))

def register_legacy_device(path, device_token):
    """把环境变量里的旧『单一设备密钥』登记为设备 1 —— 老设备/老 App 一行不改就能继续用。

    只在 id=1 的对应列还空着时填，绝不覆盖已经登记过的值（否则每次重启都会把用户改过的名字冲掉）。
    """
    with connect(path) as db:
        if device_admin.device_one_retired(db):
            return   # 管理员删掉了设备 1：不再补建
        db.execute("INSERT OR IGNORE INTO device(id, seen) VALUES(1, 0)")
        db.execute("UPDATE device SET token=? WHERE id=1 AND (token IS NULL OR token='')", (device_token,))
        db.execute("UPDATE device SET name=? WHERE id=1 AND (name IS NULL OR name='')", (DEFAULT_DEVICE_NAME,))
        db.execute("UPDATE device SET name='SIM1' WHERE id=1 AND name IN ('主网关','网关1')")
        db.execute("UPDATE device SET claimed=1 WHERE id=1 AND claimed IS NULL")
        db.execute("UPDATE device SET capabilities=? WHERE id=1 AND (capabilities IS NULL OR capabilities='')", (DEFAULT_CAPABILITIES,))
        db.execute("UPDATE device SET created_at=? WHERE id=1 AND created_at IS NULL", (datetime.now(timezone.utc).isoformat(),))
        db.execute("UPDATE device SET sip_endpoint='1001' WHERE id=1 AND sip_endpoint IS NULL")

def is_placeholder_device_one(db):
    """ 设备 1 是不是「装完就从没被真机用过」的占位行。

    两个判据同时成立才算占位：没有绑定 IMEI（从没有真机按 IMEI 认过它）、也从没有过心跳（seen 为 0/空）。
    只有这种行才允许被第一台真机接管 —— 正在上报心跳的老设备（seen 有值）永远不会被顶掉。
    """
    row = db.execute("SELECT imei, seen FROM device WHERE id=1").fetchone()
    return bool(row) and not row["imei"] and not row["seen"]

def allocate_gateway_endpoint(db, device_id):
    """给带语音的设备挑一个空闲的蜂窝网关端点；返回 (endpoint, dial_prefix)，池满返回 (None, "")。

    1101~1107 保留老前缀 2~8（与线上拨号计划一致）；1108 起前缀为「9<设备号>」。
    """
    used = {item[0] for item in db.execute("SELECT sip_endpoint FROM device WHERE sip_endpoint IS NOT NULL")}
    for endpoint in GATEWAY_ENDPOINT_POOL:
        if endpoint not in used:
            return endpoint, gateway_dial_prefix(endpoint, device_id)
    return None, ""

def gateway_dial_prefix(endpoint, device_id):
    """老前缀 2~8 在拨号计划里固定表示设备 2~8：只有设备号对得上才给老前缀，其余一律「9<设备号>」
    （例如设备 9002 用了 1102，老前缀 3 会被当成设备 3）。"""
    legacy = LEGACY_GATEWAY_PREFIX.get(endpoint)
    return legacy if legacy == str(device_id) else "9%d" % device_id

def gateway_sip_password(endpoint):
    """这台网关端点的 SIP 密码：老槽位（1101~1107）读安装时的 secrets；读不到/新端点现场生成。"""
    return sip_password(endpoint) or uuid.uuid4().hex

def rotate_gateway_secret(db, device_id):
    """换主 / 移除 / 注销时轮换网关 SIP 密码：旧机主手里的密码立刻作废。

    只改 device.sip_password（渲染与 poll 都读它）；老槽位同时还写进 secrets 轮换副本，
    避免以后重新分配端点时又把旧密码带回来。返回轮换的端点或 None。
    """
    row = db.execute("SELECT sip_endpoint FROM device WHERE id=?", (int(device_id),)).fetchone()
    if not row or not row["sip_endpoint"]:
        return None
    endpoint = row["sip_endpoint"]
    if endpoint in STATIC_GATEWAY_ENDPOINTS:
        # 密码写死在 pjsip.conf 里：只改库会让板子拿到 Asterisk 不认的密码，宁可不轮换。
        print("rotate_gateway_secret: %s 是 pjsip.conf 里的静态端点，不轮换" % endpoint)
        return None
    password = uuid.uuid4().hex
    db.execute("UPDATE device SET sip_password=? WHERE id=?", (password, int(device_id)))
    if sip_password(endpoint):
        try:
            rotate_secrets({endpoint: password})
        except OSError as error:
            # secrets 文件不可写不影响本轮（渲染用 DB 值）；记一行，别让换主失败。
            print("rotate_gateway_secret: secrets 写入失败 %s" % type(error).__name__)
    return endpoint

def reset_device_runtime(db, device_id):
    """设备换主 / 移除 / 注销时清掉只属于上一任的运行状态。

    不清的话，新机主会收到前任时段的静音汇总、待执行的上网命令、更新 / 重启指令。
    """
    device_id = int(device_id)
    db.execute("UPDATE device SET quiet_state=NULL, ota_state=NULL, quiet_fly=0, quiet_fly_at=NULL, "
               "update_requested_at=NULL, update_allowed_until=NULL, reboot_requested_at=NULL, "
               "route_test_requested_at=NULL WHERE id=?", (device_id,))
    try:
        db.execute("UPDATE device SET net_cmd=NULL, net_cmd_status=NULL, net_last_result=NULL, "
                   "net_scan=NULL, net_scan_at=NULL WHERE id=?", (device_id,))
    except sqlite3.OperationalError:
        pass   # 老库还没加 net_* 列：下一次启动会补齐，这里不影响换主

def device_route_defaults(db, device_id, capabilities_text):
    """ 算出这台设备该补的「能力 + 语音路由」，返回要写的字段。

    只在原来**空着**时才补，已经有值的一律不动（老库升级、幂等重跑都不会被改坏）：
      · capabilities 为空 → 按默认能力补（真机 Air780 网关卡都是 短信+语音+录音）；
      · 有 voice 能力但还没有 sip_endpoint → 按 GATEWAY_ENDPOINT_POOL 分配一个空闲端点（R3 起
        不再有 8 台上限），密码一并落库、在认领/新建响应里**一次性**带给用户填进 config.lua。
    原来新来的设备这两项都是 NULL —— 认领后 capabilities=[]、没有端点，App 按 voice 能力筛选时
    根本不列它，等于「加了一台不能打电话的设备」，只能手工改库补齐。
    """
    fields = {}
    capabilities = capabilities_of(capabilities_text)
    if not capabilities:
        capabilities = capabilities_of(DEFAULT_CAPABILITIES)
        fields["capabilities"] = ",".join(capabilities)
    row = db.execute("SELECT sip_endpoint FROM device WHERE id=?", (device_id,)).fetchone()
    if "voice" in capabilities and row and not row["sip_endpoint"]:
        endpoint, prefix = allocate_gateway_endpoint(db, device_id)
        if endpoint:
            fields["sip_endpoint"], fields["dial_prefix"] = endpoint, prefix
            fields["sip_password"] = gateway_sip_password(endpoint)
    return fields

BIND_TOKEN_TTL = 1800   # App 配网时拿到的一次性绑定凭证，30 分钟内有效
CLAIM_FAIL_LIMIT = 10   # 同一账户 30 分钟内认领码错 10 次就先停 30 分钟（挡住枚举 6 位串口码）
CLAIM_FAIL_WINDOW = 1800
_claim_failures = {}
_claim_failures_lock = threading.Lock()

def claim_blocked(user_id):
    now = time.time()
    with _claim_failures_lock:
        recent = [t for t in _claim_failures.get(user_id, []) if now - t < CLAIM_FAIL_WINDOW]
        _claim_failures[user_id] = recent
        return len(recent) >= CLAIM_FAIL_LIMIT

def clear_claim_failures(user_id):
    with _claim_failures_lock:
        _claim_failures.pop(user_id, None)

def note_claim_failure(user_id):
    with _claim_failures_lock:
        _claim_failures.setdefault(user_id, []).append(time.time())

def bind_device_to_owner(db, device_id, user_id):
    """把一台设备绑到账户（认领和配网自动绑定共用）。不提交、不重写配置，调用方负责。返回名字。"""
    row = db.execute("SELECT * FROM device WHERE id=?", (device_id,)).fetchone()
    name = row["name"] or ""
    # 换机主：上一任手里的网关 SIP 密码立即作废。放在「认领」这一步而不是移除时：
    # 移除后板子还拿着旧密码注册，立刻轮换会让它 401 重试、可能被 fail2ban 封；
    # 等新机主认领时轮换，板子下一次 poll 就能拿到新密码。
    # 已移除（claimed=0）的设备 owner 已经是 NULL，靠「有密码且未认领」判断它以前被用过。
    if row["sip_password"] and (row["claimed"] == 0 or row["owner_id"] not in (None, int(user_id))):
        rotate_gateway_secret(db, row["id"])
    if not name or name == "主网关" or re.fullmatch(r"(SIM|网关|设备)\s*\d*", name):
        name = "SIM%d" % row["id"]
    device_admin.log_owner(db, row["id"], row["owner_id"], int(user_id))
    db.execute("UPDATE device SET claimed=1, name=?, owner_id=?, claim_code=NULL, claim_code_at=NULL WHERE id=?",
               (name, user_id, row["id"]))
    if row["owner_id"] != int(user_id):
        device_log.reset_owner(db, row["id"])
    # 认领前这台设备收到的事件按「无主」存着，认领后一起转给新机主，
    # 否则那些短信/通话永远归属为空、谁都看不到。只动 owner_id 为空的行，不碰别人已有的数据。
    for table in ("messages", "calls"):
        db.execute("UPDATE %s SET owner_id=? WHERE device_id=? AND owner_id IS NULL" % table,
                   (user_id, row["id"]))
    apply_device_defaults(db, row["id"], row["capabilities"])
    return name

def bind_token_row(db, token):
    """ 有效（格式对、存在、没过期）的绑定凭证那一行；否则 None。不消耗凭证。"""
    if not (isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9_\-]{16,64}", token)):
        return None
    row = db.execute("SELECT token_hash, owner_id, imei, created_at FROM bind_token WHERE token_hash=?",
                     (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
    if not row or time.time() - row["created_at"] >= BIND_TOKEN_TTL:
        return None
    # 停用的账户发出的凭证一律无效（换 key、绑定都不行）。
    if not db.execute("SELECT 1 FROM users WHERE id=? AND disabled=0", (row["owner_id"],)).fetchone():
        return None
    return row

def device_quota_full_for(db, user_id):
    count = db.execute("SELECT COUNT(*) FROM device WHERE owner_id=? AND claimed=1", (user_id,)).fetchone()[0]
    return count >= MAX_DEVICES_PER_ACCOUNT

def apply_device_defaults(db, device_id, capabilities_text):
    """把上面算出来的字段写进那一行（幂等：已经有的值不会被覆盖）。"""
    for key, value in device_route_defaults(db, device_id, capabilities_text).items():
        db.execute("UPDATE device SET %s=? WHERE id=?" % key, (value, device_id))

# ---------------------------------------------------------------- 账号策略文件（F2 / F1）
def _policy_data(db, admin_id=1):
    """把「账号设置 + 设备归属 + 账号 SIP 端点」导成一份小 JSON。

    voice 目录下的 policy.json 由**服务端**写、由**执行侧**（录音清理、转写 worker、Asterisk AGI）读：
    服务端是 simvoice 用户（可写 voice 目录），执行侧是 asterisk 组（可读），两者都能看到同一份真相。
    """
    # 以 users 表为权威（含已停用账户），偏好可缺；disabled 标志给执行侧做最后一道闸：
    # 停用账户不再发 TG/转写推送，即便策略快照还没刷新或有在途任务。
    accounts = {}
    prefs = {}
    for row in db.execute("SELECT owner_id, data FROM user_preferences"):
        try:
            prefs[int(row["owner_id"])] = json.loads(row["data"])
        except (ValueError, TypeError):
            prefs[int(row["owner_id"])] = {}
    for row in db.execute("SELECT id, disabled FROM users"):
        uid = int(row["id"])
        data = prefs.get(uid, {})
        if not isinstance(data, dict):
            data = {}
        # notify_telegram 也交给执行侧：发送器按账号的开关撤销/投递通知。
        # notify_app 一并导出：转写 worker 的 APNs 推送按这个开关决定发不发。
        account = {key: data[key]
                   for key in ("transcribe", "retention_days", "notify_telegram", "notify_app")
                   if key in data}
        account["disabled"] = bool(row["disabled"])
        accounts[str(uid)] = account
    devices = {str(row["id"]): row["owner_id"] for row in db.execute("SELECT id, owner_id FROM device")}
    # 设备 → 它的 SIP 端点：AGI 靠它把「第 9 台起的网关端点」反查回设备号，
    # 并在出站授权时告诉拨号计划该拨哪个端点（XD_TARGET_ENDPOINT）。
    device_endpoints = {str(row["id"]): row["sip_endpoint"]
                        for row in db.execute("SELECT id, sip_endpoint FROM device WHERE sip_endpoint IS NOT NULL")}
    endpoints = {row["endpoint"]: {"owner": row["owner_id"]}
                 for row in db.execute("SELECT owner_id, endpoint FROM user_sip")}
    # 网页版（WebRTC）端点也进同一张授权表：AGI 靠它判断「这个网页账号能不能拨这台网关」。
    # 同时给来电流程一份「账号 → 网页端点」映射，让来电同时振铃 App 和网页。
    web_endpoints = {}
    for row in db.execute("SELECT owner_id, endpoint FROM user_web_sip"):
        web_endpoints[str(row["owner_id"])] = row["endpoint"]
        endpoints.setdefault(row["endpoint"], {"owner": row["owner_id"]})
    # 管理员自己的端点 1003 不在 user_sip 表里，但授权表必须有它，否则管理员反而拨不出去。
    endpoints.setdefault(ADMIN_SIP_ENDPOINT, {"owner": int(admin_id)})
    # 把每个账号的「普通通知」推送 token 也放进策略文件：
    # 转写 worker 进程（asterisk，无网络）不能读 sms 库，tgnotify 发送器（有网络）读这里
    # 的 token 调 apns，把「转写完成」推到账号的手机上。只放 alert 类 token（voip 不在这里）。
    push_tokens = {}
    try:
        for row in db.execute("SELECT user_id, token FROM push_tokens WHERE kind='alert'"):
            push_tokens.setdefault(str(row["user_id"]), []).append(row["token"])
    except sqlite3.OperationalError:
        pass
    try:
        owner_log = device_admin.owner_log_for_policy(db)
    except sqlite3.OperationalError:
        owner_log = {}
    return dict(version=1, admin=int(admin_id), accounts=accounts, devices=devices,
                device_endpoints=device_endpoints, endpoints=endpoints, web_endpoints=web_endpoints,
                relay_endpoints=relay_endpoints(db), dtls_endpoints=dtls_endpoints(db),
                push_tokens=push_tokens, owner_log=owner_log)

def policy_snapshot(db, admin_id=1):
    """读取主库权威快照。

    保留为独立入口：复验脚本/旧的观察点通过 patch 它注入屏障；真正的落盘路径在
    write_policy 的写锁内直接调用 _policy_data，避免暂停中的旧写者持锁死锁。
    """
    return _policy_data(db, admin_id)

def write_policy(path, voice_root, admin_id=1):
    """把主库的账号/设备/推送归属同步到 voice 库的**缓存表**，并落一份 policy.json。

    【N1/C1 2026-11-02】主库才是推送归属的唯一权威；voice 库 policy_* 表降级为缓存/投影
    （供 AGI、录音清理等非推送消费者），发送器在投递前会直接读主库复核（见 tg_notify）。
    副本写入的串行性不能证明跨库快照的新旧顺序，所以这里先拿主库 BEGIN IMMEDIATE 写锁，
    再在锁内重读权威快照并写缓存：更晚的归属变更必须等锁释放，旧快照不可能最后落盘。

    两阶段写保证故障时发送器「失败关闭」：
      1. 先把 policy_state.status 置为 'dirty' 并单独提交；
      2. 再整体替换 policy_push_token / policy_account，version++、记录主库路径，status 置回 'ok'。
    任何阶段的异常都向上抛出：API 返回 500，主库改动已提交但发送器停发；
    下一次 write_policy 或服务重启会把缓存补偿刷新到最新。
    """
    if not voice_root:
        return
    # 第一次读取只为尽早暴露主库不可读，并保留复验/观测注入点；其结果不参与最终写入。
    with connect(path) as db:
        policy_snapshot(db, admin_id)
        db.rollback()   # 结束只读事务，别让暂停中的旧写者挡住后续写入
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            data = _policy_data(db, admin_id)   # 锁内重读：权威、最新
            with voice_storage.connection(voice_root) as vdb:
                _replace_policy_tables(vdb, data, path)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    _write_policy_json(voice_root, data)

def _replace_policy_tables(db, data, main_path):
    """把权威快照整体写入 voice 库的缓存表（dirty → 替换 → ok）。

    调用方必须已持有主库写锁，跨进程的归属变更都按同一把锁串行，
    因此这里的 version++ 对同一主库是单调的，旧快照无法覆盖新快照。
    """
    db.execute("INSERT INTO policy_state(key,value) VALUES('status','dirty') "
               "ON CONFLICT(key) DO UPDATE SET value='dirty'")
    db.commit()
    db.execute("DELETE FROM policy_push_token")
    db.execute("DELETE FROM policy_account")
    accounts = data.get("accounts", {}) or {}
    push_tokens = data.get("push_tokens", {}) or {}
    token_rows = []
    for owner_str, tokens in push_tokens.items():
        try:
            owner_id = int(owner_str)
        except (TypeError, ValueError):
            continue
        disabled = 1 if accounts.get(str(owner_id), {}).get("disabled") else 0
        for token in tokens:
            if isinstance(token, str) and token:
                token_rows.append((token, owner_id, disabled))
    if token_rows:
        db.executemany(
            "INSERT INTO policy_push_token(token,owner_id,disabled) VALUES(?,?,?)",
            token_rows)
    account_rows = []
    for owner_str, acc in accounts.items():
        try:
            owner_id = int(owner_str)
        except (TypeError, ValueError):
            continue
        if not isinstance(acc, dict):
            acc = {}
        account_rows.append((
            owner_id,
            1 if acc.get("disabled") else 0,
            0 if acc.get("notify_app") is False else 1,
            0 if acc.get("notify_telegram") is False else 1,
        ))
    if account_rows:
        db.executemany(
            "INSERT INTO policy_account(owner_id,disabled,notify_app,notify_telegram) "
            "VALUES(?,?,?,?)", account_rows)
    version_row = db.execute("SELECT value FROM policy_state WHERE key='version'").fetchone()
    try:
        version = int(version_row["value"]) + 1 if version_row else 1
    except (TypeError, ValueError):
        version = 1
    db.execute("INSERT INTO policy_state(key,value) VALUES('version',?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(version),))
    # 发送器靠它打开主库复核归属；副本自己无法判断是否已过期。
    db.execute("INSERT INTO policy_state(key,value) VALUES('main_db',?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (os.path.abspath(main_path),))
    db.execute("INSERT INTO policy_state(key,value) VALUES('status','ok') "
               "ON CONFLICT(key) DO UPDATE SET value='ok'")
    db.commit()

def _write_policy_json(voice_root, data):
    """policy.json：best-effort，仅供 AGI/录音清理等非推送消费者。"""
    try:
        target = os.path.join(voice_root, voice_storage.POLICY_NAME)
        temp = target + ".tmp"
        with open(temp, "w") as handle:
            json.dump(data, handle)
        os.chmod(temp, 0o640)
        try:
            os.chown(temp, -1, os.stat(voice_root).st_gid)
        except OSError:
            pass
        os.replace(temp, target)
    except OSError as error:
        print("write_policy: policy.json best-effort write failed: %s" % error)

# ---------------------------------------------------- 动态 SIP 端点渲染
def asterisk_gateway_config(endpoint, password):
    """第 9 台起蜂窝网关的 pjsip 段（结构照抄 pjsip.conf 里静态的 1101~1107）。"""
    return ("[{ep}]\ntype=endpoint\ntransport=transport-simvoice-udp\ncontext=from-device\n"
            "disallow=all\nallow=ulaw,alaw\nauth=auth-{ep}\naors={ep}\n"
            "direct_media=no\nrtp_symmetric=yes\nforce_rport=yes\nrewrite_contact=yes\n"
            "dtmf_mode=info\nrtp_timeout=90\n\n"
            "[auth-{ep}]\ntype=auth\nauth_type=userpass\nusername={ep}\npassword={pw}\n\n"
            "[{ep}]\ntype=aor\nmax_contacts=1\nremove_existing=yes\nqualify_frequency=300\n"
            ).format(ep=endpoint, pw=password)

def asterisk_app_config(endpoint, password):
    """1221 起账号 App 分机的 pjsip 段（结构照抄 simvoice-app.conf 里静态的 1201~1220，
    但 max_contacts=5：与 1003 的双手机修复一致，同账号两台 iPhone 不互踢）。"""
    return ("[{ep}]\ntype=endpoint\ntransport=transport-simvoice-udp\ncontext=from-simvoice-voice\n"
            "disallow=all\nallow=ulaw,alaw\nauth=simvoice-app-auth-{ep}\naors={ep}\n"
            "direct_media=no\nrtp_symmetric=yes\nforce_rport=yes\nrewrite_contact=yes\n\n"
            "[simvoice-app-auth-{ep}]\ntype=auth\nauth_type=userpass\nusername={ep}\npassword={pw}\n\n"
            "[{ep}]\ntype=aor\nmax_contacts=5\nremove_existing=yes\nqualify_frequency=30\n"
            ).format(ep=endpoint, pw=password)

def asterisk_web_config(endpoint, password):
    """网页版 WebRTC 端点（WSS 注册、DTLS-SRTP、ICE）。

    和 App 端点分开配置：App 走 UDP + G.711；网页走 WSS + WebRTC，
    `webrtc=yes` 会强制 DTLS-SRTP / ICE / AVPF，不能和 UDP 端点共用。
    """
    return ("[{ep}]\ntype=endpoint\ntransport=transport-simvoice-ws\ncontext=from-simvoice-voice\n"
            "disallow=all\nallow=ulaw,alaw,opus\nauth=simvoice-web-auth-{ep}\naors={ep}\n"
            "direct_media=no\nrtp_symmetric=yes\nforce_rport=yes\nrewrite_contact=yes\n"
            "dtmf_mode=rfc4733\nwebrtc=yes\nice_support=yes\nrtp_timeout=90\ntimers=no\n\n"
            "[simvoice-web-auth-{ep}]\ntype=auth\nauth_type=userpass\nusername={ep}\npassword={pw}\n\n"
            "[{ep}]\ntype=aor\nmax_contacts=5\nremove_existing=yes\nqualify_frequency=0\n"
            ).format(ep=endpoint, pw=password)

def asterisk_admin_config(password):
    """管理员端点 1003 的 pjsip 段（与安装模板逐行一致：auth 段名不带后缀、max_contacts=5）。

    【安全 2026-11-02 E3】服务端接管渲染 simvoice-app.conf 后，1003 必须原样保留：
    密码永远读安装 secrets，绝不轮换（Groundwire 与管理员手机都在用）。
    """
    return ("[1003]\ntype=endpoint\ntransport=transport-simvoice-udp\ncontext=from-simvoice-voice\n"
            "disallow=all\nallow=ulaw,alaw\nauth=simvoice-app-auth\naors=1003\n"
            "direct_media=no\nrtp_symmetric=yes\nforce_rport=yes\nrewrite_contact=yes\n\n"
            "[simvoice-app-auth]\ntype=auth\nauth_type=userpass\nusername=1003\npassword=%s\n\n"
            "[1003]\ntype=aor\nmax_contacts=5\nremove_existing=yes\nqualify_frequency=30\n"
            ) % password

def asterisk_static_app_config(endpoint, password):
    """静态池 1201~1220 的 pjsip 段（与安装模板逐行一致，max_contacts=1）。

    在用的端点按现密码渲染（行为与安装时完全一样）；空闲端点由 static_app_conf 轮换后
    用新密码渲染 —— 旧凭据从此注册不上。
    """
    return ("[{ep}]\ntype=endpoint\ntransport=transport-simvoice-udp\ncontext=from-simvoice-voice\n"
            "disallow=all\nallow=ulaw,alaw\nauth=simvoice-app-auth-{ep}\naors={ep}\n"
            "direct_media=no\nrtp_symmetric=yes\nforce_rport=yes\nrewrite_contact=yes\n\n"
            "[simvoice-app-auth-{ep}]\ntype=auth\nauth_type=userpass\nusername={ep}\npassword={pw}\n\n"
            "[{ep}]\ntype=aor\nmax_contacts=1\nremove_existing=yes\nqualify_frequency=30\n"
            ).format(ep=endpoint, pw=password)

def rotated_secrets_file():
    """服务端自己的轮换副本（与 /etc 安装底稿叠加、同 key 覆盖）。

    必须在服务端可写的渲染目录里：/etc/asterisk 目录服务进程无权新建文件（原子替换要求
    目录可写），而轮换副本与渲染出的 simvoice-app.conf 本来就同属「服务端接管的配置」。
    备份/换机时它随 /var/lib/simvoice 一起归档，与库里的 sip_retired 标记成对恢复。
    """
    return os.path.join(os.environ.get("SIMVOICE_ASTERISK_DIR", "/var/lib/simvoice/asterisk"),
                        ".simvoice-sip-secrets")

def read_secrets_file(path):
    """读一份 SIP secrets 文件（{"1003": 密码, ...}）。文件缺失/不可读返回 {}。

    【安全 2026-11-02 RCV1】底稿与轮换副本必须**分开读**：已退役端点的密码只认轮换副本，
    副本丢失时绝不能把安装底稿里的旧密码当成现值（那会把已撤销的凭据写回配置）。
    """
    values = {}
    try:
        with open(path) as handle:
            for line in handle:
                key, sep, password = line.strip().partition("=")
                if sep and re.fullmatch(r"SIP[0-9]+", key):
                    values[key[3:]] = password
    except OSError:
        pass
    return values

def secrets_passwords():
    """读 SIP 分机密码全量（{"1003": 密码, ...}）：/etc 安装底稿 + 服务端轮换副本叠加，副本赢。

    静态 App 段只认这两个文件（**不走环境变量**）：env 里残留的旧 SIMVOICE_SIP_12xx
    绝不允许把已退役的密码又带回来。都读不到返回 {}。
    """
    values = read_secrets_file(SIP_SECRETS_FILE)
    values.update(read_secrets_file(rotated_secrets_file()))
    return values

def rotate_secrets(updates):
    """把分机密码的轮换值原子写进服务端轮换副本（不动 /etc 安装底稿）。不可写时抛 OSError。"""
    path = rotated_secrets_file()
    lines, seen = [], set()
    try:
        with open(path) as handle:
            for line in handle:
                key, sep, _ = line.rstrip("\n").partition("=")
                if sep and re.fullmatch(r"SIP[0-9]+", key) and key[3:] in updates:
                    lines.append("%s=%s" % (key, updates[key[3:]]))
                    seen.add(key[3:])
                else:
                    lines.append(line.rstrip("\n"))
    except OSError:
        pass   # 还没有副本文件：本次轮换全新写入
    for endpoint, password in sorted(updates.items()):
        if endpoint not in seen:
            lines.append("SIP%s=%s" % (endpoint, password))
    temp = path + ".tmp"
    with open(temp, "w") as handle:
        handle.write("\n".join(lines) + "\n")
    os.chmod(temp, 0o600)
    os.replace(temp, path)

def static_app_conf(db, apps):
    """渲染 simvoice-app.conf（静态 App 段）；1003 密码读不到时返回 None（维持线上现状文件）。

    - 1003：永远保留安装密码（管理员/Groundwire 不动）。
    - 1201~1220 仍在用的（user_sip 里有账号拿着）：按 user_sip 的现密码原样渲染，注册不受影响。
    - 1201~1220 空闲的：一次性轮换为新随机密码（写进服务端轮换副本 + sip_retired 留痕），
      前机主手机里的旧凭据随之失效；已轮换过的保持现密码，不重复轮换（幂等）。
    【安全 2026-11-02 E3】调用方必须已开启写事务：轮换标记与配置渲染在同一事务里提交。
    轮换时 secrets 文件不可写会抛 OSError —— 调用方回滚事务并跳过本文件，其它配置照常渲染。
    【安全 2026-11-02 RCV1】退役端点的密码**只认服务端轮换副本**，绝不回退到安装底稿：
    副本整丢/缺该端点/空值/不可读（备份没恢复全）时重新生成安全密码并持久化，
    持久化失败则抛 OSError 整段不写 —— 任何情况下都不把已撤销的旧密码写回配置。
    """
    base_secrets = read_secrets_file(SIP_SECRETS_FILE)
    rotated = read_secrets_file(rotated_secrets_file())
    admin_password = rotated.get(ADMIN_SIP_ENDPOINT, "") or base_secrets.get(ADMIN_SIP_ENDPOINT, "")
    if not admin_password:
        print("write_asterisk: 读不到 1003 的安装密码，跳过 simvoice-app.conf")
        return None
    in_use = {endpoint: password for endpoint, password in apps if endpoint in STATIC_APP_ENDPOINTS}
    retired = {row[0] for row in db.execute("SELECT endpoint FROM sip_retired")}
    blocks = [asterisk_admin_config(admin_password)]
    updates = {}
    for endpoint in sorted(STATIC_APP_ENDPOINTS - {ADMIN_SIP_ENDPOINT}):
        if endpoint in in_use:
            password = in_use[endpoint]
        elif endpoint in retired:
            # 退役端点：现值只能来自轮换副本；副本里读不到有效值 → 重新轮换，绝不看底稿旧密码。
            password = rotated.get(endpoint, "")
            if not password:
                password = uuid.uuid4().hex
                updates[endpoint] = password
        else:
            # 空闲且从未轮换过 → 首次轮换退役。
            password = uuid.uuid4().hex
            updates[endpoint] = password
        blocks.append(asterisk_static_app_config(endpoint, password))
    if updates:
        rotate_secrets(updates)
        now = time.time()
        db.executemany("INSERT OR IGNORE INTO sip_retired(endpoint, at) VALUES(?,?)",
                       [(endpoint, now) for endpoint in sorted(updates)])
    return ("; 由服务端渲染（1003 与在用端点保留现密码；空闲 1201~1220 已轮换退役），请勿手工编辑\n\n"
            + "\n".join(blocks))

PJSIP_RELOAD_WATCHER = "/etc/systemd/system/simvoice-pjsip-reload.path"
PJSIP_RELOADED_MARK = "/var/lib/simvoice-pjsip/reloaded"

# 同一进程内多线程可能同时触发渲染（ThreadingHTTPServer）：串行化，防止并发渲染交错覆盖状态。
ASTERISK_RENDER_LOCK = threading.Lock()

def write_asterisk(path):
    """按数据库现状渲染 SIP 端点（simvoice-gateways.conf / simvoice-apps.conf / simvoice-app.conf）。

    静态网关段（1001/1002）仍由安装时的 pjsip.conf 负责，这里**不重复生成**；1101~1107 和新端点一样在这里渲染；
    静态 App 段（simvoice-app.conf：1003 + 1201~1220）自【安全 2026-11-02 E3】起由服务端接管渲染
    —— 在用端点保留现密码，空闲端点一次性轮换退役（见 static_app_conf）。
    失败不抛、打印一行日志：渲染不上时老端点照常工作，新端点等下一次触发渲染。
    /etc/asterisk 里用符号链接指向本目录（部署步骤建立），服务端进程不需要系统目录写权限。

    【可靠 2026-11-02 RCV2】「文件已写盘」只是期望状态；只有 `pjsip reload` 成功后才在
    asterisk_applied 里记下已应用摘要。reload 非零返回/超时/写盘后进程崩溃时，下一轮渲染
    即使文件内容没变（changed=False）也会因「期望摘要 ≠ 已应用摘要」重新 reload ——
    不会出现磁盘已是新密码、Asterisk 进程仍跑旧配置却被当作无需处理的状态。
    """
    try:
        base = os.environ.get("SIMVOICE_ASTERISK_DIR", "/var/lib/simvoice/asterisk")
        with ASTERISK_RENDER_LOCK:
            with connect(path) as db:
                # 短写事务（毫秒级、纯本地文件与 SQLite）：轮换标记与配置渲染必须一起提交，
                # 否则崩溃后会出现「配置是新密码、退役标记没记上」的两面状态。
                db.execute("BEGIN IMMEDIATE")
                gateways = [(row["sip_endpoint"], row["sip_password"]) for row in db.execute(
                    "SELECT sip_endpoint, sip_password FROM device WHERE sip_endpoint IS NOT NULL")]
                apps = [(row["endpoint"], row["password"]) for row in db.execute(
                    "SELECT endpoint, password FROM user_sip")]
                webs = [(row["endpoint"], row["password"]) for row in db.execute(
                    "SELECT endpoint, password FROM user_web_sip")]
                try:
                    app_conf = static_app_conf(db, apps)
                except OSError as error:
                    # secrets 文件读不出/写不进（部署没放权）：不动 simvoice-app.conf，老配置照常工作。
                    app_conf = None
                    print("write_asterisk: 跳过 simvoice-app.conf（%s）" % error)
                db.commit()
            texts = {
                "simvoice-gateways.conf": "; 由服务端按 device 表渲染，请勿手工编辑\n\n" + "\n".join(
                    asterisk_gateway_config(ep, pw) for ep, pw in sorted(gateways)
                    if ep not in STATIC_GATEWAY_ENDPOINTS and pw),
                "simvoice-apps.conf": "; 由服务端按 user_sip 表渲染，请勿手工编辑\n\n" + "\n".join(
                    asterisk_app_config(ep, pw) for ep, pw in sorted(apps)
                    if ep not in STATIC_APP_ENDPOINTS and pw),
                # 网页版端点：每次账号第一次打开 H5 时生成，密码只给这个账号的浏览器。
                "simvoice-web-endpoints.conf": "; 由服务端按 user_web_sip 表渲染，请勿手工编辑\n\n" + "\n".join(
                    asterisk_web_config(ep, pw) for ep, pw in sorted(webs) if pw),
            }
            if app_conf is not None:
                texts["simvoice-app.conf"] = app_conf
            changed = False
            for name, text in texts.items():
                target = os.path.join(base, name)
                try:
                    with open(target) as current:
                        if current.read() == text:
                            continue
                except OSError:
                    pass
                temp = target + ".tmp"
                with open(temp, "w") as handle:
                    handle.write(text)
                os.chmod(temp, 0o640)
                try:
                    # 目录是 setgid/属 asterisk 组时，asterisk 进程才能读这份配置。
                    os.chown(temp, -1, os.stat(base).st_gid)
                except OSError:
                    pass
                os.replace(temp, target)
                changed = True
            # 期望摘要 vs 已应用摘要：不一致 = 上次 reload 没成功（或升级后还没记过），必须重试，
            # 即使这轮文件内容一个字没变。成功后幂等，不重复打扰 Asterisk。
            desired = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in texts.items()}
            with connect(path) as db:
                applied = {row[0]: row[1] for row in db.execute("SELECT name, digest FROM asterisk_applied")}
            pending = any(applied.get(name) != digest for name, digest in desired.items())
            if not (changed or pending):
                return
            try:
                # 实测：core reload 不会重新读取 pjsip.conf，新建端点仍是 Unavailable；
                # 必须用 pjsip reload，新增/改密的 endpoint、auth、aor 才会真正生效。
                # 服务进程是 simvoice 用户，无权读 /etc/asterisk 和 asterisk.ctl；
                # 用一条只允许 `asterisk -rx "pjsip reload"` 的 sudo 规则（见部署说明）。
                result = subprocess.run(["sudo", "-n", "/usr/sbin/asterisk", "-rx", "pjsip reload"],
                                        check=False, timeout=30,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                failed = result.returncode != 0
                if failed:
                    print("write_asterisk: pjsip reload rc=%d（未应用，下轮重试）" % result.returncode)
            except (OSError, subprocess.TimeoutExpired) as error:
                failed = True
                print("write_asterisk: pjsip reload 未生效（%s），下轮重试" % error)
            # 服务开着 NoNewPrivileges，sudo 会被挡住：由 root 的 simvoice-pjsip-reload（.path 看到文件变化、
            # .timer 每 5 分钟补偿，vps/systemd/）重载，成功后才更新时间戳 PJSIP_RELOADED_MARK。
            # 只有时间戳比这几份配置都新，才算真的生效；否则留着「待应用」，下次再看。
            # 装了 watcher 就一律以它的时间戳为准（sudo 回 0 也不算：Asterisk 可能排队或部分失败）。
            if os.path.exists(PJSIP_RELOAD_WATCHER):
                try:
                    done = os.stat(PJSIP_RELOADED_MARK).st_mtime
                    newest = max(os.stat(os.path.join(base, name)).st_mtime for name in texts)
                    failed = done < newest
                except (OSError, ValueError):
                    failed = True
            if failed:
                return
            with connect(path) as db:
                db.execute("BEGIN IMMEDIATE")
                db.executemany("INSERT OR REPLACE INTO asterisk_applied(name, digest) VALUES(?,?)",
                               sorted(desired.items()))
                db.commit()
    except Exception as error:
        print("write_asterisk: %s" % type(error).__name__)

def revoke_user_access(db, user_id, event):
    """ 改密/管理员重置后的凭据清场（会话撤销由 auth 层各自完成）。

    - SIP：动态端点直接换新密码；静态段（1201~1220，密码在安装 secrets 里、服务端改不了）
      换到池里的动态端点 + 新密码，旧端点随即腾空。池满则删掉该账号 SIP 行 ——
      宁可它暂时无通话，也不能留一个改密后仍然有效的旧凭据。
    - 推送：push_tokens 全删，旧手机不再收到这个账号的通知。
    - 审计：写一行 security_events。
    返回 True 表示 SIP 端点有变化（调用方 commit 后应 write_asterisk 渲染并 reload）。
    """
    user_id = int(user_id)
    changed = False
    row = db.execute("SELECT endpoint FROM user_sip WHERE owner_id=?", (user_id,)).fetchone()
    if row:
        changed = True
        if row["endpoint"] in STATIC_APP_ENDPOINTS:
            used = {item[0] for item in db.execute("SELECT endpoint FROM user_sip")}
            slot = next((c for c in APP_SIP_POOL
                         if c not in used and c not in STATIC_APP_ENDPOINTS), None)
            if slot is None:
                db.execute("DELETE FROM user_sip WHERE owner_id=?", (user_id,))
            else:
                db.execute("UPDATE user_sip SET endpoint=?, password=? WHERE owner_id=?",
                           (slot, uuid.uuid4().hex, user_id))
        else:
            db.execute("UPDATE user_sip SET password=? WHERE owner_id=?",
                       (uuid.uuid4().hex, user_id))
    # 网页版端点也换密码：改密/重置后旧的浏览器凭据立刻失效。
    if db.execute("SELECT 1 FROM user_web_sip WHERE owner_id=?", (user_id,)).fetchone():
        changed = True
        db.execute("UPDATE user_web_sip SET password=? WHERE owner_id=?",
                   (uuid.uuid4().hex, user_id))
    db.execute("DELETE FROM push_tokens WHERE user_id=?", (user_id,))
    db.execute("INSERT INTO security_events(user_id,event,at) VALUES(?,?,?)",
               (user_id, event, time.time()))
    return changed

def cancel_account_queued_tasks(db, user_id):
    """【N2 2026-11-02】停用账户时把该账户名下设备尚未下发的 queued 任务标为 expired。

    停用不等于注销，用户行与设备行保留，但这些指令绝不能再被设备领走执行；
    已在 dispatching/终态的不动（设备已在路上，无法收回）。重新启用后不会自动重发，
    需要用户发出新的指令。
    """
    db.execute("UPDATE messages SET status='expired' WHERE status='queued' "
               "AND device_id IN (SELECT id FROM device WHERE owner_id=?)", (int(user_id),))

def _delete_rows(db, table, column, values):
    """按列值分批删除：SQLite 单条语句变量数上限 999，账号的数据量可能远超。"""
    values = list(values)
    for start in range(0, len(values), 500):
        chunk = values[start:start + 500]
        db.execute("DELETE FROM %s WHERE %s IN (%s)" % (table, column, ",".join("?" * len(chunk))),
                   chunk)

def delete_user_account(db, user_id, voice_root=None):
    """【R8-1】App 内注销账号：只清当前账号自己的数据，返回 True 表示 SIP 端点有变化。

    - 录音：文件 + 索引 + 转写 + Telegram 待发表（不受保留天数限制，注销即删）。
    - 业务数据：短信、通话、通讯录、App 设置、TG 指令回执与轮询游标、
      账号 Telegram 配置与待发队列（voice 库 tg_account/tg_outbox 整行清除，bot 密钥不残留）。
    - 凭据：账号 SIP 端点、推送 token、全部会话。
    - 设备：不删行，只清 owner_id/token/device_key 绑定并退回未认领 —— IMEI 唯一性保留，
      旧 token 立刻失效；原机主重新注册后可再认领，别人也无法凭旧 token 冒用这台设备。
    - 审计：security_events 只留 user_id + 事件名，不含邮箱、号码或内容。
    """
    user_id = int(user_id)
    changed = False
    device_ids = [int(row[0]) for row in db.execute("SELECT id FROM device WHERE owner_id=?", (user_id,))]
    if voice_root:
        # 只删归属这个账户的录音（含转让 / 移除后留下的历史）；同一台设备上属于别的账户的历史录音不动。
        # 归属为空的极老录音，按「设备现在是我的」一起删。设备的单独接听设置清掉，下一个机主不继承。
        voice_storage.delete_owner(voice_root, user_id, legacy_device_ids=device_ids)
        for device in device_ids:
            voice_storage.delete_device_settings(voice_root, device)
        voice_storage.delete_account(voice_root, user_id)
    # 这个账户在回收站里的内容也一起永久删除。
    for row in db.execute("SELECT id FROM trash WHERE owner_id=?", (user_id,)).fetchall():
        if voice_root:
            voice_storage.purge_trash(voice_root, row[0])
        device_admin.purge_trash(db, row[0])
    db.execute("DELETE FROM device_transfer WHERE (from_owner=? OR to_user=?) AND status='pending'", (user_id, user_id))
    for table, owner_column in (("messages", "owner_id"), ("calls", "owner_id")):
        ids = [row[0] for row in db.execute("SELECT id FROM %s WHERE %s=?" % (table, owner_column),
                                            (user_id,))]
        if table == "messages":
            _delete_rows(db, "delivery", "id", ids)
            _delete_rows(db, "incoming_metadata", "id", ids)
            _delete_rows(db, "changes", "id", ids)
            try:
                # TG 指令的回执行以消息 id 为主键，随消息一起清（表由 tg_commands.py 懒建）。
                _delete_rows(db, "tg_commands", "id", ids)
            except sqlite3.OperationalError:
                pass
        else:
            _delete_rows(db, "call_changes", "id", ids)
        _delete_rows(db, table, "id", ids)
    try:
        # 每账号 bot 的轮询游标（表由 tg_commands.py 懒建）：不删的话，
        # 同 id 的新账号会接着旧游标收到发给旧账号 bot 的指令。
        db.execute("DELETE FROM tg_state_account WHERE owner_id=?", (user_id,))
    except sqlite3.OperationalError:
        pass
    db.execute("DELETE FROM contacts WHERE owner_id=?", (user_id,))
    db.execute("DELETE FROM user_preferences WHERE owner_id=?", (user_id,))
    row = db.execute("SELECT 1 FROM user_sip WHERE owner_id=?", (user_id,)).fetchone()
    if row:
        changed = True
        db.execute("DELETE FROM user_sip WHERE owner_id=?", (user_id,))
    # 网页版端点随账号一起删；否则注销后的账号还能拿旧密码从网页登录 SIP。
    if db.execute("SELECT 1 FROM user_web_sip WHERE owner_id=?", (user_id,)).fetchone():
        changed = True
        db.execute("DELETE FROM user_web_sip WHERE owner_id=?", (user_id,))
    db.execute("DELETE FROM push_tokens WHERE user_id=?", (user_id,))
    if device_ids:
        for device in device_ids:
            reset_device_runtime(db, device)
            device_admin.log_owner(db, device, user_id, None)
            device_log.reset_owner(db, device)
        # 手机号属于个人信息，一起清掉；设备重新上线后才会再上报。
        db.execute("UPDATE device SET owner_id=NULL, claimed=0, token=NULL, device_key_hash=NULL, "
                   "claim_code=NULL, claim_code_at=NULL, own=NULL "
                   "WHERE owner_id=? AND id<>1", (user_id,))
    db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    db.execute("DELETE FROM account_deletions WHERE user_id=?", (user_id,))
    db.execute("DELETE FROM users WHERE id=?", (user_id,))
    db.execute("INSERT INTO security_events(user_id,event,at) VALUES(?,?,?)",
               (user_id, "account_deleted", time.time()))
    return changed

# 申请注销后的等待期：这段时间账号照常可用，随时能撤销，到期才真正删除。
ACCOUNT_DELETE_GRACE_SECONDS = 7 * 86400
ACCOUNT_PURGE_INTERVAL_SECONDS = 3600

def deletion_purge_at(db, user_id):
    """这个账号的计划删除时间；没有申请注销时返回 None。"""
    if user_id is None:
        return None
    row = db.execute("SELECT purge_at FROM account_deletions WHERE user_id=?", (int(user_id),)).fetchone()
    return row["purge_at"] if row else None

def request_account_deletion(db, user_id, now=None):
    """登记注销申请。重复申请不重置时间，返回实际的计划删除时间。"""
    now = time.time() if now is None else now
    db.execute("INSERT OR IGNORE INTO account_deletions(user_id,requested_at,purge_at) VALUES(?,?,?)",
               (int(user_id), now, now + ACCOUNT_DELETE_GRACE_SECONDS))
    db.execute("INSERT INTO security_events(user_id,event,at) VALUES(?,?,?)",
               (int(user_id), "account_delete_requested", now))
    return deletion_purge_at(db, user_id)

def cancel_account_deletion(db, user_id):
    """撤销注销申请。原本就没有申请也算成功。"""
    cursor = db.execute("DELETE FROM account_deletions WHERE user_id=?", (int(user_id),))
    if cursor.rowcount:
        db.execute("INSERT INTO security_events(user_id,event,at) VALUES(?,?,?)",
                   (int(user_id), "account_delete_cancelled", time.time()))

def purge_due_accounts(path, voice_root, owner_id, now=None):
    """删除等待期已满的账号，返回删除数量。管理员账号一律跳过。"""
    now = time.time() if now is None else now
    purged = 0
    sip_changed = False
    with connect(path) as db:
        rows = db.execute("SELECT d.user_id,u.role FROM account_deletions d LEFT JOIN users u ON u.id=d.user_id "
                          "WHERE d.purge_at<=? ORDER BY d.purge_at", (now,)).fetchall()
        for row in rows:
            if row["role"] == "admin":
                continue
            sip_changed = delete_user_account(db, row["user_id"], voice_root) or sip_changed
            db.commit()
            purged += 1
    if sip_changed:
        write_asterisk(path)
    if purged:
        write_policy(path, voice_root, owner_id)
    return purged

QUIET_WATCH_SECONDS = 30

def quiet_summary_text(name, state, sms, calls, answered):
    """时段结束时的那条汇总。"""
    if state.get("mode") == "poweroff":
        return ("%s 已按计划开机。关机期间运营商暂存的短信会陆续补收；"
                "关机期间谁打过电话，看运营商发来的来电提醒短信。" % name)
    parts = []
    if calls:
        parts.append("%d 个来电%s" % (calls, "（%d 个已自动接听留言）" % answered if answered else ""))
    if sms:
        parts.append("%d 条短信" % sms)
    return "%s 静音结束：%s。" % (name, "、".join(parts) if parts else "期间没有来电和短信")

def message_expiry(voice_root, device_id, now=None):
    """出站短信的过期时间：平时 10 分钟；计划关机期间保留到开机后 10 分钟，最多 7 天。"""
    now = time.time() if now is None else now
    cap = now + 7 * 86400
    try:
        _, mode, until, ok = device_quiet_strict(voice_root, device_id, now)
        if ok and mode == "poweroff" and until:
            return min(float(until) + 600, cap)
    except Exception:
        pass
    return now + 600

def quiet_watch(path, voice_root, now=None):
    """静音 / 关机时段进出：进入时记下来；结束时按账号推一条汇总（App 推送 + TG / 第三方通知）。"""
    now = time.time() if now is None else now
    with connect(path) as db:
        rows = db.execute("SELECT id, name, owner_id, quiet_state FROM device "
                          "WHERE claimed=1 AND owner_id IS NOT NULL").fetchall()
        for row in rows:
            cfg, mode, until, cfg_ok = device_quiet_strict(voice_root, row["id"], now)
            if not cfg_ok:
                # 读不到设置时不能当作「时段结束」：不发汇总、不清状态，下一轮再试。
                continue
            try:
                state = json.loads(row["quiet_state"]) if row["quiet_state"] else None
            except ValueError:
                state = None
            if mode == "poweroff" and until:
                # 计划关机期间：队列里的出站短信保留到开机后 10 分钟（最多 7 天），
                # 不能按平时的 10 分钟过期规则静默丢掉。每 30 秒巡检一次，幂等。
                hold = min(float(until) + 600, now + 7 * 86400)
                db.execute("UPDATE messages SET expires_at=? WHERE device_id=? AND status='queued' "
                           "AND (expires_at IS NULL OR expires_at < ?)", (hold, row["id"], hold))
                db.commit()
            if mode and (not state or state.get("mode") != mode):
                window = quiet.current_window(cfg, now)
                state = dict(mode=mode, start=window[0] if window else now, end=until)
                db.execute("UPDATE device SET quiet_state=? WHERE id=?", (json.dumps(state), row["id"]))
                db.commit()
                continue
            if mode or not state:
                continue
            since = datetime.fromtimestamp(float(state.get("start") or now), timezone.utc).isoformat()
            sms = db.execute("SELECT COUNT(*) FROM messages WHERE device_id=? AND quiet IS NOT NULL "
                             "AND created_at>=?", (row["id"], since)).fetchone()[0]
            calls = db.execute("SELECT COUNT(*) FROM calls WHERE device_id=? AND quiet IS NOT NULL "
                               "AND direction='incoming' AND created_at>=?", (row["id"], since)).fetchone()[0]
            # 「已自动接听」按变更日志里真的出现过 answered 算：响铃后没接也会记 ended，不能拿 ended 当接听。
            answered = db.execute("SELECT COUNT(*) FROM calls c WHERE c.device_id=? AND c.quiet IS NOT NULL "
                                  "AND c.direction='incoming' AND c.created_at>=? AND EXISTS("
                                  "SELECT 1 FROM call_changes cc WHERE cc.id=c.id AND cc.state='answered')",
                                  (row["id"], since)).fetchone()[0]
            name = row["name"] or ("SIM%d" % row["id"])
            text = quiet_summary_text(name, state, sms, calls, answered)
            ident = "quiet:%d:%d" % (row["id"], int(float(state.get("start") or now)))
            db.execute("UPDATE device SET quiet_state=NULL WHERE id=?", (row["id"],))
            db.commit()
            title = "已开机 · " + name if state.get("mode") == "poweroff" else "静音结束 · " + name
            try:
                notify_push(db, path, row["owner_id"], title, text, ident, voice_root=voice_root)
            except Exception as error:
                print("quiet push failed: %s" % type(error).__name__)
            enqueue_telegram(voice_root, ident, text, row["owner_id"])

def relay_watch_loop(path, voice_root, owner_id):
    """有中转机超时就重写节点策略（去掉 media_address），板子下次心跳拿到直连地址。恢复由 /v1/relay/map 处理。"""
    relay_check_down()
    while True:
        time.sleep(15)
        try:
            if relay_check_down():
                print("RELAY_DOWN: 改回直连节点", flush=True)
                write_policy(path, voice_root, owner_id)
        except Exception as error:
            print("relay watch failed: %s" % type(error).__name__)

def quiet_watch_loop(path, voice_root):
    while True:
        try:
            quiet_watch(path, voice_root)
        except Exception as error:
            print("quiet watch failed: %s: %s" % (type(error).__name__, error))
        time.sleep(QUIET_WATCH_SECONDS)

def account_purge_loop(path, voice_root, owner_id):
    """后台定时清理。单次失败只记录，下一轮继续，绝不影响 API。"""
    while True:
        try:
            purge_due_accounts(path, voice_root, owner_id)
        except Exception as error:
            print("account purge failed: %s" % type(error).__name__)
        try:
            purge_device_trash(path, voice_root)
        except Exception as error:
            print("device trash purge failed: %s" % type(error).__name__)
        try:
            with connect(path) as db:
                if message_trash.purge_expired(db):
                    db.commit()
        except Exception as error:
            print("message trash purge failed: %s" % type(error).__name__)
        try:
            with connect(path) as db:
                if device_log.prune_expired(db):
                    db.commit()
        except Exception as error:
            print("device log prune failed: %s" % type(error).__name__)
        time.sleep(ACCOUNT_PURGE_INTERVAL_SECONDS)

# SIP 分机密码的安装底稿（安装脚本生成，只读）；静态 App 段的轮换值写在服务端自己的副本里
# （rotated_secrets_file()，渲染目录下），叠加读取时副本赢。
SIP_SECRETS_FILE = "/etc/asterisk/.simvoice-sip-secrets"

def sip_password(endpoint):
    """端点的密码：优先 secrets（/etc 底稿 + 服务端轮换副本），其次环境变量（老安装兼容）。"""
    return secrets_passwords().get(endpoint, "") or os.environ.get("SIMVOICE_SIP_" + endpoint, "")

def device_key_hash_of(data):
    """ 设备请求里的 device_key（新固件首次开机自生成的独立凭据）→ 它的 sha256。

    没带或格式不对（不是 64 位小写十六进制）一律返回 ""，调用方按「未提供」处理：不绑定、不拒绝。
    """
    value = data.get("device_key")
    if not (isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)):
        return ""
    return hashlib.sha256(value.encode()).hexdigest()

def adopt_new_imei(db, imei, owner_id=None, device_key_hash=None):
    """ 共享密钥上来的**新 IMEI**：接管占位设备 1，否则新建一条未认领行。

    原来无条件 INSERT 新行 → 全新库第一台真机被记成 SIM2，且那一行没有能力、没有 SIP 端点：
    认领后 App 不把它当可拨设备，可安装文档里却写着「第一台设备注册 1001」——两头对不上。
    现在：全新库（设备 1 还是没人用过的占位行）→ 第一台真机接管设备 1，就是 SIM1、端点 1001，
    与 pjsip.conf / 安装器打印的凭据完全一致，装完即用；否则另建一行 claimed=0，等 App 用
    「IMEI + 手机号」认领（能力与语音路由在**这里**就按规则补齐，认领后不用再改库）。
    【多租户 2026-10-29】共享密钥属于管理员账号，新行必须写 owner_id，否则 list_devices 看不到。
    """
    retired = device_admin.device_one_retired(db)   # 删过设备 1：新板子一律另建一行等认领
    if not retired:
        db.execute("INSERT OR IGNORE INTO device(id, seen) VALUES(1, 0)")
    if not retired and is_placeholder_device_one(db):
        apply_device_defaults(db, 1, None)   # 占位行上本来就有能力和 1001，缺了才补
        db.execute("UPDATE device SET imei=?, seen=? WHERE id=1", (imei, time.time()))
        # 设备带了独立凭据就顺手绑上（占位行是共享密钥设备，更需要绑定）。
        if device_key_hash:
            db.execute("UPDATE device SET device_key_hash=? WHERE id=1 AND "
                       "(device_key_hash IS NULL OR device_key_hash='')", (device_key_hash,))
        return 1
    created = db.execute("INSERT INTO device(capabilities, created_at, seen, imei, claimed, owner_id, device_key_hash) "
                         "VALUES(?,?,?,?,0,NULL,?)",
                         (DEFAULT_CAPABILITIES, datetime.now(timezone.utc).isoformat(), time.time(), imei,
                          device_key_hash or None))
    apply_device_defaults(db, created.lastrowid, DEFAULT_CAPABILITIES)
    return created.lastrowid

def safe_text(value):
    # 设备（Air780）上报的正文可能含孤立代理字符（Unicode 字符被按 CESU-8 送出）。
    # 这种字符无法再编码成 UTF-8，直接 encode 或写进 SQLite 都会抛 UnicodeEncodeError
    # （它是 ValueError 的子类），会让整条上报被判成 400「内容无效」，并卡住设备短信队列。
    # 这里把无法编码的字符统一替换成 '?' 占位，保证内容一定能存下、队列不被堵死。
    if not isinstance(value, str):
        return value
    return value.encode("utf-8", "replace").decode("utf-8")

def device_quiet(voice_root, device, now=None):
    """这台 SIM 的静音 / 关机设置和现在的状态：(完整配置, 进行中的模式或 None, 结束时间戳或 None)。

    读不到语音库时当作没设置（宁可照常通知，也不因为读设置出错把来电、短信的提醒吞掉）。
    """
    if not voice_root:
        return dict(quiet.DEFAULTS), None, None
    try:
        cfg = quiet.config(voice_storage.settings_for(voice_root, device))
        mode, until = quiet.active(cfg, now)
    except Exception:
        return dict(quiet.DEFAULTS), None, None
    return cfg, mode, until

def device_quiet_strict(voice_root, device, now=None):
    """同 device_quiet，但把「读失败」明确告诉调用方（第四个返回值 ok）。

    poll 读失败时不能再下发空 quiet（会让板子退出飞行模式）；quiet_watch 读失败时也不能
    当作「时段结束」去发汇总、清状态。只有来电/短信打标签继续用宽松版。
    """
    if not voice_root:
        return dict(quiet.DEFAULTS), None, None, False
    try:
        cfg = quiet.config(voice_storage.settings_for(voice_root, device))
        mode, until = quiet.active(cfg, now)
    except Exception:
        return dict(quiet.DEFAULTS), None, None, False
    return cfg, mode, until, True

# 定时关机只给走 Wi‑Fi / 电脑桥接的卡（用户定 2026-11-30）：走 4G 的卡关了手机网络就谁也联系不上，只能选静音。
QUIET_OFF_NETS = ("wifi", "usb", "ethernet")

def quiet_poweroff_block(row):
    """这张卡现在能不能设定时关机：能返回 None，不能返回给用户看的原因。row 要有 version、net。"""
    if not row or not row["version"] or fota_newer(row["version"], QUIET_OFF_MIN_VERSION):
        return "这台板子的脚本太旧，不支持定时关机。先把脚本更新到 %s 或以上。" % QUIET_OFF_MIN_VERSION
    if row["net"] not in QUIET_OFF_NETS:
        return "这张卡现在走 4G 上网，关机后就联系不上它，不支持定时关机，只能选静音。"
    return None

def quiet_status(db, voice_root, device, now=None):
    """给 App 的静音 / 关机状态：设置、现在是否在时段里、下一段什么时候、板子是不是真的关着。"""
    now = time.time() if now is None else now
    cfg, mode, until, cfg_ok = device_quiet_strict(voice_root, device, now)
    upcoming = [w for w in quiet.windows(cfg, now) if w[0] > now]
    row = db.execute("SELECT quiet_fly, quiet_fly_at, version, net FROM device WHERE id=?", (device,)).fetchone()
    block = quiet_poweroff_block(row)
    return dict(config={k: cfg[k] for k in quiet.KEYS if k != "quiet_skip_until"},
                active=mode, until=until,
                current=quiet.current_window(cfg, now),
                skipped=bool(cfg["quiet_skip_until"] and not mode and quiet.current_window(cfg, now)),
                next=dict(start=upcoming[0][0], end=upcoming[0][1]) if upcoming else None,
                fly=bool(row and row["quiet_fly"]), fly_at=row["quiet_fly_at"] if row and row["quiet_fly"] else None,
                # 语音库读不到时明确告诉 App，别让用户以为设置被清空了。
                config_error=not cfg_ok,
                poweroff_supported=bool(row and row["version"] and not fota_newer(row["version"], QUIET_OFF_MIN_VERSION)),
                # 现在能不能选关机；不能时 poweroff_block 是原因（走 4G / 脚本太旧）。
                poweroff_allowed=block is None, poweroff_block=block, net=row["net"] if row else None,
                server_time=now)

def enqueue_telegram(voice_root, ident, text, owner_id=None):
    """Queue by owner; only the sender process resolves Telegram credentials."""
    if not voice_root or owner_id is None:
        return
    # 第三方转发和 Telegram 开关互不影响，所以先排它。
    try:
        with voice_storage.connection(voice_root) as db:
            notify_channels.enqueue(db, ident, text, owner_id)
    except Exception:
        pass
    try:
        import tg_notify
        if not tg_notify.wants_telegram(voice_root, owner_id):
            return   # 这个账号把 TG 通知关了：不排队，直接丢
        with voice_storage.connection(voice_root) as db:
            tg_notify.init(db)
            db.execute('INSERT OR IGNORE INTO tg_outbox(id,message,created_at,owner_id) VALUES(?,?,?,?)',
                       (ident, text, time.time(), int(owner_id)))
    except Exception:
        pass

# Bot Token 与 Chat ID 的格式校验。Token 只存不传（接口只回掩码）。
TG_TOKEN_RE = re.compile(r"[0-9]{1,12}:[A-Za-z0-9_-]{20,80}")
TG_CHAT_RE = re.compile(r"-?[0-9]{1,20}")

def telegram_mask(token):
    """给 App 看的掩码：只露 bot id 与末 4 位，绝不返回完整 token。"""
    if not token:
        return ""
    return token.split(":")[0] + ":…" + token[-4:]

def telegram_account(voice_root, owner_id):
    """读某账号的 TG 配置（没有就空 dict）。voice 库未配置时抛异常，由调用方回 503。"""
    import tg_notify
    with voice_storage.connection(voice_root) as db:
        tg_notify.init(db)
        row = db.execute("SELECT bot_token,chat_id,enabled FROM tg_account WHERE owner_id=?",
                         (int(owner_id),)).fetchone()
    return dict(row) if row else {}

def save_telegram_account(voice_root, owner_id, bot_token, chat_id, enabled):
    import tg_notify
    with voice_storage.connection(voice_root) as db:
        tg_notify.init(db)
        tg_notify.save_account(db, owner_id, bot_token, chat_id, enabled)

def device_wants_relay(db, data, device_id=1):
    """这台设备这次上报，TG 通知该不该由 VPS 代发？

    判断顺序：优先用**这次事件自带**的 `tg` 字段 —— 设备在同一个回调里既决定「自己直连发不发」、
    也把 tg 一并报上来，两边用的是同一瞬间的状态，切换时不会出现「设备没发、VPS 也没发」的丢通知窗口。
    事件没带 tg（旧固件）时回落到该设备心跳存下的 `tg_direct`；两者都没有（从没上报过）就默认**不代发**，
    既保持旧行为，也绝不会和设备的直连通知重复。
    """
    tg = data.get("tg")
    if tg in (0, 1):
        return tg == 0
    row = db.execute("SELECT tg_direct FROM device WHERE id=?", (device_id,)).fetchone()
    return bool(row and row["tg_direct"] == 0)

def relay_gateway(db, device_id):
    """ VPS 代发 TG 卡片时，要不要多一行「SIM：名字（#id）」。

    只有注册表里**不止一台网关**时才返回；单设备时返回空串 —— 卡片与以前一字不差
    （设备侧旧版的「回复哪条短信」解析依赖原有结构，不能随意改动）。
    【安全 2026-11-02】名字后带稳定设备 id：同名 SIM 各一台时，TG 回复按 id 精确路由，
    不再出现「回复第二台的通知却选中第一台发短信」。
    """
    try:
        rows = db.execute("SELECT id, name FROM device ORDER BY id").fetchall()
    except sqlite3.OperationalError:
        return ""
    if len(rows) <= 1:
        return ""
    for row in rows:
        if row["id"] == device_id:
            return "%s（#%d）" % (row["name"] or ("SIM%d" % row["id"]), row["id"])
    return "SIM%d（#%d）" % (device_id, device_id)

def gateway_line(gateway):
    return ("SIM：" + gateway + "\n") if gateway else ""

def sms_telegram_text(number, body, source_time, own, info="", gateway=""):
    return ("📩\n" + gateway_line(gateway) + "本机号码: " + (own or "未知") + " 新短信\n"
            + (info or "") + "\n发送号码：" + number + "\n发送时间：" + (source_time or "") + "\n" + body)

def call_telegram_text(number, state, source_time, own="", info="", gateway=""):
    label = {"ringing": "来电", "missed": "未接来电", "ended": "已挂断"}.get(state, "通话事件")
    text = "☎️\n" + gateway_line(gateway) + label + "：" + number + "\n时间：" + (source_time or "")
    if own or info:
        text += "\n\n本机号码: " + (own or "未知") + "\n" + (info or "")
    return text.rstrip()

def device_field(data, key):
    """取设备上报里的一个字符串字段；不是字符串就当没有（一律不抛错）。"""
    raw = data.get(key)
    return raw if isinstance(raw, str) else ""

def own_number(data):
    return device_field(data, "own")

def device_info_line(data):
    """【A3】设备侧原来那张卡片里的「（开机时长 · 运营商 · 信号）」行。

    设备把遥测随事件/保活上报一起带上来（up/oper/sig 三项），VPS 代发时就能照原样显示——
    这样中继模式下的通知和直连模式的卡片长得一样。任何一项缺失就省略，不留空占位。
    """
    up, oper, sig = device_field(data, "up"), device_field(data, "oper"), device_field(data, "sig")
    items = []
    if up: items.append("开机时长: " + up)
    if oper: items.append("运营商: " + oper)
    if sig: items.append("信号: " + sig)
    return "（" + "  ".join(items) + "）" if items else ""

def keepalive_telegram_text(tag, data, gateway=""):
    """【A3】保活/开机类通知：设备只报一个 tag（+遥测），卡片由 VPS 组——中继模式下设备自己发不出 TG。"""
    own, info = own_number(data), device_info_line(data)
    if tag.startswith("#BOOT"):
        head = "✅ 设备已上线"
    elif tag == "#ALIVE":
        head = "🔔 设备在线（按键确认）"
    elif tag.startswith("#ALIVE_REPORT"):
        head = "🔔 设备在线"
    else:
        # 不认识的 tag 就原样显示，不假装知道它是什么意思。
        head = "🔔 " + tag
    lines = [head]
    if gateway: lines.append("SIM：" + gateway)
    if own: lines.append("本机号码: " + own)
    if info: lines.append(info)
    return "\n".join(lines)

@contextmanager
def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()

def init(path, owner_email=None):
    with connect(path) as db:
        # 账号/会话是所有隔离的基础：先建表，再保证有一个管理员账号。
        # 旧 App 访问密钥会映射到这个账号，所以升级后现有手机不会掉线。
        auth.init_schema(db)
        # 不能用 ensure_owner 无条件补建：
        # 管理员一旦把 `owner@simvoice.local` 改成自己的邮箱，之后每次启动都会多出一个占位管理员
        # （user_admin.py 每跑一次也会多一个）。已有管理员就沿用它（最低 id = 升级前的旧数据归属）。
        admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
        if admin:
            owner_id = int(admin["id"])
        else:
            owner_id = auth.ensure_owner(
                db, owner_email or os.environ.get("SIMVOICE_OWNER_EMAIL", "owner@simvoice.local"))
        db.executescript('''
        CREATE TABLE IF NOT EXISTS messages (
          id TEXT PRIMARY KEY, number TEXT NOT NULL, body TEXT NOT NULL,
          direction TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
          device_id INTEGER NOT NULL DEFAULT 1, expires_at REAL);
        CREATE TABLE IF NOT EXISTS incoming_metadata (id TEXT PRIMARY KEY, raw_number TEXT NOT NULL, source_time TEXT);
        CREATE TABLE IF NOT EXISTS delivery (id TEXT PRIMARY KEY REFERENCES messages(id), claimed REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS bind_token (token_hash TEXT PRIMARY KEY, owner_id INTEGER NOT NULL,
          imei TEXT NOT NULL, created_at REAL NOT NULL);
        -- device 表从「单设备状态」升级为「设备注册表」：
        --   token=每台独立密钥（唯一索引，NULL 可多条）、name/location=给用户看的名字与位置、
        --   capabilities=这台网关支持的能力（sms/voice/recording…，逗号串）、created_at=注册时间、
        --   mnc/own=心跳上报的运营商与号码，seen/sim_mcc/tg_direct=既有遥测列（原样保留）。
        CREATE TABLE IF NOT EXISTS device (
          id INTEGER PRIMARY KEY, seen REAL NOT NULL,
          token TEXT, name TEXT, location TEXT, capabilities TEXT,
          created_at TEXT, sim_mcc TEXT, mnc TEXT, own TEXT, imei TEXT, tg_direct INTEGER,
          sip_endpoint TEXT, dial_prefix TEXT, claimed INTEGER);
        CREATE TABLE IF NOT EXISTS changes (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS message_insert AFTER INSERT ON messages BEGIN
          INSERT INTO changes(id) VALUES (NEW.id); END;
        CREATE TRIGGER IF NOT EXISTS message_update AFTER UPDATE ON messages BEGIN
          INSERT INTO changes(id) VALUES (NEW.id); END;
        CREATE TABLE IF NOT EXISTS preferences (id INTEGER PRIMARY KEY, data TEXT NOT NULL);
        -- 每个账号一份设置。旧的 preferences id=1 在升级时迁移给管理员账号。
        CREATE TABLE IF NOT EXISTS user_preferences (owner_id INTEGER PRIMARY KEY, data TEXT NOT NULL);
        -- 每个账号自己的 App 通话端点（SIP 凭据）。管理员不写这张表（用老的 1003）。
        CREATE TABLE IF NOT EXISTS user_sip (
          owner_id INTEGER PRIMARY KEY, endpoint TEXT NOT NULL UNIQUE,
          password TEXT NOT NULL, created_at TEXT NOT NULL);
        -- 每个账号自己的网页版 WebRTC 端点（WSS 注册，独立密码）。
        -- 和 user_sip 分开：网页关掉就注销，App 的 UDP 注册不受影响。
        CREATE TABLE IF NOT EXISTS user_web_sip (
          owner_id INTEGER PRIMARY KEY, endpoint TEXT NOT NULL UNIQUE,
          password TEXT NOT NULL, created_at TEXT NOT NULL);
        -- 【通话事件表】与 messages 分开存，短信与通话互不影响各自的同步游标。
        CREATE TABLE IF NOT EXISTS calls (
          id TEXT PRIMARY KEY, number TEXT NOT NULL, direction TEXT NOT NULL,
          state TEXT NOT NULL, source_time TEXT, created_at TEXT NOT NULL,
          device_id INTEGER NOT NULL DEFAULT 1);
        -- 【变更日志】每次状态变化都留一条、并记下“当时的状态”。
        -- 必须这样：App 每 5 秒轮询一次，若只给它最终状态，响铃与挂断落在两次轮询之间时
        -- App 只会看到“已挂断”，来电通知就丢了（用户实测 4 通电话只响 1 次就是这个原因）。
        CREATE TABLE IF NOT EXISTS call_changes (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, state TEXT, at TEXT);
        -- 【通讯录】号码 → 备注名。存在 VPS，换手机不丢（与短信/通话同一口径：数据只存 VPS）。
        -- 按账号隔离：同一个号码可以在不同账号里各有自己的备注名。
        CREATE TABLE IF NOT EXISTS contacts (
          owner_id INTEGER NOT NULL DEFAULT 0, number TEXT NOT NULL, name TEXT NOT NULL,
          updated_at TEXT NOT NULL, PRIMARY KEY(owner_id, number));
        -- 每台手机的推送 token（属于某个账号）。一台手机同时只属于一个账号，
        -- 所以 token 是主键：换账号登录时直接改 user_id。
        -- kind 区分两种 token：alert=普通通知 / voip=来电唤醒。
        -- 同一台手机会各有一个（两个 token 不同、用途不同），所以 token 仍是主键。
        CREATE TABLE IF NOT EXISTS push_tokens (
          token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT,
          kind TEXT NOT NULL DEFAULT 'alert',
          cancel_voip INTEGER NOT NULL DEFAULT 0,
          created_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS push_tokens_user_idx ON push_tokens(user_id);
        -- 远程升级审计：谁在什么时候、用哪个版本、请求到了什么包。
        -- 只记标识与版本，不记任何短信/录音内容。
        CREATE TABLE IF NOT EXISTS fota_events (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, imei TEXT, device_id INTEGER,
          version TEXT, firmware_name TEXT, served TEXT, result TEXT, at REAL);
        -- 凭据安全审计：改密/重置/停用触发的会话与 SIP/推送撤销留痕。
        -- 只记账号 id、事件名和时间，不记密码或 token。
        CREATE TABLE IF NOT EXISTS security_events (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          event TEXT NOT NULL, at REAL NOT NULL);
        -- 【安全 2026-11-02 E3】静态 App 端点（1201~1220）退役留痕：空闲端点轮换过一次密码就记一行，
        -- 之后不再重复轮换（幂等）。只记端点号与时间，新密码本体在 .simvoice-sip-secrets。
        -- 注销等待期：有记录 = 已申请注销，purge_at 到期后才真正删除；撤销就删掉这一行。
        CREATE TABLE IF NOT EXISTS account_deletions (
          user_id INTEGER PRIMARY KEY, requested_at REAL NOT NULL, purge_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS sip_retired (
          endpoint TEXT PRIMARY KEY, at REAL NOT NULL);
        -- 【可靠 2026-11-02 RCV2】Asterisk 配置的应用状态：name=渲染出的配置文件名，
        -- digest=上次 pjsip reload 成功后确认生效的内容摘要。期望摘要（按库渲染的内容）
        -- 与这里不一致 = 尚未应用，下一轮渲染即使文件内容没变也必须重试 reload
        -- （覆盖：reload 非零返回/超时、写完文件后进程崩溃、服务重启后的恢复）。
        CREATE TABLE IF NOT EXISTS asterisk_applied (
          name TEXT PRIMARY KEY, digest TEXT NOT NULL);
        ''')
        # device 表补一次性认领码：未认领设备心跳时报哈希，服务端发码、30 分钟过期。
        # 新设备必须用「IMEI + 手机号 + 串口里的 6 位码」三者一起认领；老设备已 claimed=1，完全不受影响。
        for column, ddl in (("claim_code", "TEXT"), ("claim_code_at", "REAL")):
            if column not in {row[1] for row in db.execute("PRAGMA table_info(device)")}:
                db.execute("ALTER TABLE device ADD COLUMN %s %s" % (column, ddl))
        if "device_key_hash" not in {row[1] for row in db.execute("PRAGMA table_info(device)")}:
            db.execute("ALTER TABLE device ADD COLUMN device_key_hash TEXT")
        # 每台蜂窝网关的 SIP 密码：新端点由服务端生成；老槽位 1101~1107 的初始密码在安装时的 secrets 里。
        if "sip_password" not in {row[1] for row in db.execute("PRAGMA table_info(device)")}:
            db.execute("ALTER TABLE device ADD COLUMN sip_password TEXT")
        # 1101~1107 改由服务端渲染：库里还没密码的老行从 secrets 补上（和 pjsip.conf 里原来的一致），
        # 否则渲染时被跳过，板子注册不上。
        for row in db.execute("SELECT id, sip_endpoint FROM device WHERE sip_endpoint IS NOT NULL "
                              "AND (sip_password IS NULL OR sip_password='')").fetchall():
            if row[1] not in STATIC_GATEWAY_ENDPOINTS and sip_password(row[1]):
                db.execute("UPDATE device SET sip_password=? WHERE id=?", (sip_password(row[1]), row[0]))
        # 服务器指定网关连哪个 SIP 地址（如香港中继）：NULL=不干预，网关沿用自己 fskv 里的地址。
        if "sip_server" not in {row[1] for row in db.execute("PRAGMA table_info(device)")}:
            db.execute("ALTER TABLE device ADD COLUMN sip_server TEXT")
        # 网关上报的 SIP 注册状态：App 据此显示线路是否已连上。
        existing_device = {row[1] for row in db.execute("PRAGMA table_info(device)")}
        for column, kind in (("sip_up", "INTEGER"), ("sip_host", "TEXT"), ("sip_state_at", "REAL"),
                             ("route_prev", "TEXT"), ("route_wait_since", "REAL"),
                             ("route_failed", "TEXT"), ("route_failed_at", "REAL"),
                             # 设备上报的网络类型和型号：不同厂商、不同网络走不同的心跳节奏。
                             ("net", "TEXT"), ("model", "TEXT"),
                             # App 点了「更新脚本」的时间；设备下一次 poll 取走后清空。
                             ("update_requested_at", "REAL"),
                             # App 点了「一键重启」的时间；设备空闲 poll 取走后清空。
                             ("reboot_requested_at", "REAL"),
                             # 用户确认过的更新窗口：只有这段时间内设备才能下载自己的升级包。
                             ("update_allowed_until", "REAL"),
                             # 设备上报：SIM 类型、硬件支持的网络、PC 桥接所在系统。
                             ("sim_type", "TEXT"), ("net_caps", "TEXT"), ("bridge_os", "TEXT"),
                             # App 配置的 WiFi。rev 每次修改加一，设备应用后上报，两边一致才算生效。
                             ("wifi_ssid", "TEXT"), ("wifi_password", "TEXT"),
                             # 板子上报的线路测速（JSON）和时间：板子 → 当前网络 → 所选服务器。
                             ("route_test", "TEXT"), ("route_test_at", "REAL"),
                             # App 点了「测速」的时间：长连接通知板子（或下一次 poll 带上），送到后清空。
                             ("route_test_requested_at", "REAL"),
                             ("wifi_rev", "INTEGER"), ("wifi_applied_rev", "INTEGER"),
                             # 只走 Wi‑Fi 的板子上报：Wi‑Fi 信号（dBm）和本次开机 4G 用量（JSON，见 store_cell_usage）。
                             ("wifi_rssi", "INTEGER"), ("cell_usage", "TEXT"),
                             # 板子连主控用的出口 IP 和它属于哪家运营商（离线查 ip2asn，见 ip_isp.py）。
                             ("egress_ip", "TEXT"), ("egress_asn", "INTEGER"), ("egress_cc", "TEXT"),
                             ("egress_name", "TEXT"), ("egress_at", "REAL"),
                             # 定时关机（2.4.5 起）：板子上报现在是不是按计划开着飞行模式、从什么时候开始。
                             ("quiet_fly", "INTEGER"), ("quiet_fly_at", "REAL"),
                             # 静音 / 关机时段的进行状态（JSON：mode/start/end），结束时据此发一条汇总。
                             ("quiet_state", "TEXT"),
                             # 经阿里云中转（北京）开关，和切换判定时的原值。
                             ("voice_relay", "INTEGER"), ("relay_prev", "INTEGER"),
                             # 直连连不上时的自动兜底（check_relay_fallback）：开始经中转的时间、直连/中转开始不通的时间。
                             ("relay_fb_since", "REAL"), ("relay_fb_wait", "REAL"),
                             # 语音加密（2026-12-12）：板子报的能力（dtls / none）、开关（NULL/1 = 开，0 = 关）。
                             ("media_sec", "TEXT"), ("media_dtls", "INTEGER")):
            if column not in existing_device:
                db.execute("ALTER TABLE device ADD COLUMN %s %s" % (column, kind))
        # 上网方式协议 v1（Air8000W 2.1.0 起）：新列、卡策略表。老设备不上报 network_api，不受影响。
        net_mode.migrate(db)
        # 诊断日志（2.3.0 起）：开关列和日志表。
        device_log.migrate(db)
        sms_delivery.init_schema(db)
        download_share.migrate(db)
        db.execute("CREATE TABLE IF NOT EXISTS relay (owner_id INTEGER PRIMARY KEY, host TEXT NOT NULL, seen REAL, "
                   "name TEXT, version TEXT)")
        # 老配置（site_config 写死一台中转机 + relay_state 心跳）：迁成管理员账号（id 最小的 admin）的中转机。
        legacy = _relay_host(SITE)
        if legacy and not db.execute("SELECT 1 FROM relay").fetchone():
            admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone() \
                if db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'").fetchone() else None
            if admin:
                seen = None
                if db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='relay_state'").fetchone():
                    seen = (db.execute("SELECT seen FROM relay_state WHERE id=1").fetchone() or [None])[0]
                db.execute("INSERT INTO relay(owner_id,host,seen,name) VALUES(?,?,?,?)",
                           (int(admin[0]), legacy, seen or 0.0, "中转"))
        relay_load(db)
        # 第一版把中转做成了一条线路（sip_server=中转 IP）：改成「所选节点 = 香港 + 勾中转」。
        relay_ips = set(relay_hosts())
        for info in (SITE.get("voice_relays") or {}).values():
            if isinstance(info, dict) and info.get("host"):
                relay_ips.add(str(info["host"]))
        for ip in relay_ips:
            node = VOICE_ROUTES.get("hk") or VOICE_ROUTES["us1"]
            db.execute("UPDATE device SET sip_server=?,voice_relay=1 WHERE sip_server=?", (node, ip))
            db.execute("UPDATE device SET route_prev=NULL,relay_prev=NULL,route_wait_since=NULL WHERE route_prev=?", (ip,))
        # 已停用的语音地址：还指向它的卡回到 us1，等待中的切回目标也清掉。名单为空时什么都不做。
        if RETIRED_VOICE_HOSTS:
            marks = ",".join("?" * len(RETIRED_VOICE_HOSTS))
            db.execute("UPDATE device SET sip_server=? WHERE sip_server IN (%s)" % marks,
                       (VOICE_ROUTES["us1"],) + RETIRED_VOICE_HOSTS)
            db.execute("UPDATE device SET route_prev=NULL,route_wait_since=NULL WHERE route_prev IN (%s)" % marks,
                       RETIRED_VOICE_HOSTS)
        # 第一版 call_changes 只有 seq/id 两列，给老库补列；触发器名字相同，必须先删再建。
        existing = {row[1] for row in db.execute("PRAGMA table_info(call_changes)")}
        if "state" not in existing: db.execute("ALTER TABLE call_changes ADD COLUMN state TEXT")
        if "at" not in existing: db.execute("ALTER TABLE call_changes ADD COLUMN at TEXT")
        # 设备心跳上报 SIM 的 MCC（IMSI 前 3 位），App 拨号时按它补国家码。
        # 老库补列，不动任何既有数据。
        if "sim_mcc" not in {row[1] for row in db.execute("PRAGMA table_info(device)")}:
            db.execute("ALTER TABLE device ADD COLUMN sim_mcc TEXT")
        # 设备上报「我能不能直连 Telegram」：1＝能（设备自己发，最快），
        # 0＝不能（大陆等网络，改由 VPS 中继）。老库补列，不动既有数据；NULL 表示还没上报过。
        if "tg_direct" not in {row[1] for row in db.execute("PRAGMA table_info(device)")}:
            db.execute("ALTER TABLE device ADD COLUMN tg_direct INTEGER")
        # 老库补列（device 升级为注册表 + messages/calls 加 device_id）。
        # 全部是 ADD COLUMN 补空列，不动任何既有数据；已有行 device_id 一律得到默认值 1。
        device_columns = {row[1] for row in db.execute("PRAGMA table_info(device)")}
        for column in ("token", "name", "location", "capabilities", "created_at", "mnc", "own", "imei",
                       "sip_endpoint", "dial_prefix"):
            if column not in device_columns:
                db.execute("ALTER TABLE device ADD COLUMN %s TEXT" % column)
        # claimed = 「这台设备是否已绑定到账户」：1=已绑定（会出现在 App 的 SIM 列表里），
        # 0/NULL=未认领（只是来过心跳，等 App 用「IMEI + 手机号」认领）。老库既有行一律视为已绑定，行为不变。
        if "claimed" not in device_columns:
            db.execute("ALTER TABLE device ADD COLUMN claimed INTEGER")
        # 设备当前脚本版本：改版后由心跳上报，升级后能直接从库里看出是否生效。
        if "version" not in device_columns:
            db.execute("ALTER TABLE device ADD COLUMN version TEXT")
        if "ota_state" not in device_columns:
            db.execute("ALTER TABLE device ADD COLUMN ota_state TEXT")
        if "ota_state_at" not in device_columns:
            db.execute("ALTER TABLE device ADD COLUMN ota_state_at REAL")
        # 板子原样上报的升级状态和它第一次出现的时间（ota_state 是给 App 看的有效状态，可能被超时改写）
        if "ota_raw" not in device_columns:
            db.execute("ALTER TABLE device ADD COLUMN ota_raw TEXT")
        db.execute("UPDATE device SET claimed=1 WHERE claimed IS NULL")
        # 设备归属账号：老库所有既有设备先归管理员账号，之后新设备在创建/认领时写自己的 owner_id。
        device_columns = {row[1] for row in db.execute("PRAGMA table_info(device)")}
        if "owner_id" not in device_columns:
            db.execute("ALTER TABLE device ADD COLUMN owner_id INTEGER")
        # 只有**已认领**的设备才归管理员；未认领（claimed=0）的必须保持无主，
        # 否则共享密钥发现的新设备会被预先记到管理员名下，普通账号拿着正确 IMEI + 手机号认领永远 404。
        db.execute("UPDATE device SET owner_id=? WHERE owner_id IS NULL AND claimed=1", (owner_id,))
        db.execute("UPDATE device SET owner_id=NULL WHERE claimed=0")
        db.execute("CREATE INDEX IF NOT EXISTS device_owner_idx ON device(owner_id)")
        # 一个设备（IMEI）只能属于一个账户。
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS device_imei_unique ON device(imei) WHERE imei IS NOT NULL")
        if "device_id" not in {row[1] for row in db.execute("PRAGMA table_info(messages)")}:
            db.execute("ALTER TABLE messages ADD COLUMN device_id INTEGER NOT NULL DEFAULT 1")
        if "device_id" not in {row[1] for row in db.execute("PRAGMA table_info(calls)")}:
            db.execute("ALTER TABLE calls ADD COLUMN device_id INTEGER NOT NULL DEFAULT 1")
        # 定时静音 / 关机（2026-11-30）：这条短信 / 来电是在哪种时段里收到的（mute / poweroff；平时为空）。
        for table in ("messages", "calls"):
            if "quiet" not in {row[1] for row in db.execute("PRAGMA table_info(%s)" % table)}:
                db.execute("ALTER TABLE %s ADD COLUMN quiet TEXT" % table)
        # 出站短信的过期时间（Unix 秒）。默认 NULL = created_at + 600；计划关机期间要保留到开机后，
        # 所以单独一列，不能改写 created_at（那会改掉 App 里显示的发送时间）。
        if "expires_at" not in {row[1] for row in db.execute("PRAGMA table_info(messages)")}:
            db.execute("ALTER TABLE messages ADD COLUMN expires_at REAL")
        # 老库的推送 token 都是普通通知（alert），补一列 kind 即可。
        if "kind" not in {row[1] for row in db.execute("PRAGMA table_info(push_tokens)")}:
            db.execute("ALTER TABLE push_tokens ADD COLUMN kind TEXT NOT NULL DEFAULT 'alert'")
        if "cancel_voip" not in {row[1] for row in db.execute("PRAGMA table_info(push_tokens)")}:
            db.execute("ALTER TABLE push_tokens ADD COLUMN cancel_voip INTEGER NOT NULL DEFAULT 0")
        # 短信/通话写入时同时记 owner_id：查询直接按账号过滤，
        # 不依赖每次 JOIN 设备表（设备以后可以转移/删除，历史记录归属不变）。
        for table in ("messages", "calls"):
            if "owner_id" not in {row[1] for row in db.execute("PRAGMA table_info(%s)" % table)}:
                db.execute("ALTER TABLE %s ADD COLUMN owner_id INTEGER" % table)
            db.execute("UPDATE %s SET owner_id=(SELECT owner_id FROM device WHERE device.id=%s.device_id) "
                       "WHERE owner_id IS NULL" % (table, table))
            # 只把「已认领设备」的历史事件补成管理员：未认领设备的事件保持无主，
            # 不能在每次重启时被这条兼容回填悄悄算到管理员头上（等真正认领时再转给机主）。
            db.execute("UPDATE %s SET owner_id=? WHERE owner_id IS NULL AND device_id NOT IN "
                       "(SELECT id FROM device WHERE claimed<>1)" % table, (owner_id,))
            db.execute("CREATE INDEX IF NOT EXISTS %s_owner_idx ON %s(owner_id)" % (table, table))
        if "owner_id" not in {row[1] for row in db.execute("PRAGMA table_info(contacts)")}:
            db.executescript('''
            ALTER TABLE contacts RENAME TO contacts_legacy;
            CREATE TABLE contacts (
              owner_id INTEGER NOT NULL, number TEXT NOT NULL, name TEXT NOT NULL,
              updated_at TEXT NOT NULL, PRIMARY KEY(owner_id, number));
            ''')
            db.execute("INSERT INTO contacts(owner_id,number,name,updated_at) "
                       "SELECT ?,number,name,updated_at FROM contacts_legacy", (owner_id,))
            db.execute("DROP TABLE contacts_legacy")
        # token 唯一（多条 NULL 允许，故用「部分索引」）。设备 1 一定存在：单设备部署的默认设备。
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS device_token_idx ON device(token) WHERE token IS NOT NULL")
        if not device_admin.device_one_retired(db):
            db.execute("INSERT OR IGNORE INTO device(id, seen, claimed) VALUES(1, 0, 1)")
        # 全新库的设备 1 是在上面 backfill 之后才插入的，这里补一次归属；
        # 否则它 owner_id 为 NULL（或 claimed 为 NULL），账号连自己的第一台设备都看不到/发不了短信。
        db.execute("UPDATE device SET owner_id=?, claimed=1 WHERE id=1 AND (owner_id IS NULL OR claimed IS NULL)",
                   (owner_id,))
        db.execute("DROP TRIGGER IF EXISTS call_insert")
        db.execute("DROP TRIGGER IF EXISTS call_update")
        db.executescript('''
        CREATE TRIGGER call_insert AFTER INSERT ON calls BEGIN
          INSERT INTO call_changes(id, state, at) VALUES (NEW.id, NEW.state, strftime('%Y-%m-%dT%H:%M:%fZ','now')); END;
        CREATE TRIGGER call_update AFTER UPDATE ON calls BEGIN
          INSERT INTO call_changes(id, state, at) VALUES (NEW.id, NEW.state, strftime('%Y-%m-%dT%H:%M:%fZ','now')); END;
        ''')
        db.execute("INSERT INTO changes(id) SELECT id FROM messages WHERE id NOT IN (SELECT id FROM changes)")
        # 第一版留下的变更行没有状态，按当前记录回填（那些都已经是终态）。
        db.execute("UPDATE call_changes SET state=(SELECT state FROM calls WHERE calls.id=call_changes.id) WHERE state IS NULL")
        db.execute("UPDATE call_changes SET at=(SELECT created_at FROM calls WHERE calls.id=call_changes.id) WHERE at IS NULL")
        db.execute("INSERT OR IGNORE INTO preferences VALUES (1, ?)", (json.dumps(DEFAULTS),))
        # 把旧的全站设置复制给管理员账号；之后每个账号各有一份。
        db.execute("INSERT OR IGNORE INTO user_preferences(owner_id,data) SELECT ?, data FROM preferences WHERE id=1",
                   (owner_id,))
        # 短信回收站：messages.deleted_at（见 message_trash.py）。
        message_trash.migrate(db)
        # 分机号改成「账号编号 × 10000 + 1」：老的 3001 起的号一次性换过去（密码不变，App 下次取凭据就是新号）。
        for row in db.execute("SELECT owner_id, endpoint FROM user_web_sip").fetchall():
            if row[1] != web_endpoint_for(row[0]):
                db.execute("UPDATE user_web_sip SET endpoint=? WHERE owner_id=?", (web_endpoint_for(row[0]), row[0]))
        # 一个网关端点只能属于一台设备：两台设备共用一个端点，拨出去是哪块板子说不清（曾有测试设备 9001 和设备 2 共用 1101）。
        # 留最近在线的那台，其余清掉端点（数据和归属不动，重新上线时会重新分配）。
        for (endpoint,) in db.execute("SELECT sip_endpoint FROM device WHERE sip_endpoint IS NOT NULL "
                                      "GROUP BY sip_endpoint HAVING COUNT(*)>1").fetchall():
            ids = [r[0] for r in db.execute("SELECT id FROM device WHERE sip_endpoint=? ORDER BY COALESCE(seen,0) DESC, id",
                                            (endpoint,))]
            for extra in ids[1:]:
                db.execute("UPDATE device SET sip_endpoint=NULL, dial_prefix=NULL WHERE id=?", (extra,))
                print("device %d: duplicate gateway endpoint %s cleared (kept device %d)" % (extra, endpoint, ids[0]))
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS device_sip_endpoint_unique ON device(sip_endpoint) "
                   "WHERE sip_endpoint IS NOT NULL")
        # 拨号前缀和设备号对不上的（老前缀给了别的设备）改成「9<设备号>」
        for row in db.execute("SELECT id, sip_endpoint, dial_prefix FROM device WHERE sip_endpoint IS NOT NULL "
                              "AND dial_prefix IS NOT NULL AND dial_prefix<>''").fetchall():
            wanted = gateway_dial_prefix(row[1], row[0])
            if row[2] != wanted and row[2] in LEGACY_GATEWAY_PREFIX.values():
                db.execute("UPDATE device SET dial_prefix=? WHERE id=?", (wanted, row[0]))
        # 设备管理：回收站、删除同步、转让（README.md 第 7 节）。
        device_admin.init(db)
    return owner_id

def backfill_recording_owners(path, voice_root):
    """老录音按主库里设备现在的机主回填一次；无主设备的录音记 0（系统），以后被谁认领都看不到。"""
    with connect(path) as db:
        mapping = {int(r[0]): (int(r[1]) if r[1] is not None and r[2] else 0)
                   for r in db.execute("SELECT id, owner_id, claimed FROM device")}
    return voice_storage.backfill_owners(voice_root, mapping)

def move_trash_recordings(path, voice_root, trash_id, token, release=False):
    """wipe 的录音那一半：把移除那一刻之前、这台设备在原机主名下的录音搬进语音库回收站；
    成功后按回收站实际条数写 recordings、清 voice_pending（可重复执行）。
    调用方必须持有这一批的执行编号：搬之前和确认时都核对，和恢复 / 永久删除互斥（不会把刚恢复的录音再搬走）。"""
    with connect(path) as db:
        batch = device_admin.trash_batch(db, trash_id)
        if not batch or not batch["voice_pending"] or batch["restored_at"] is not None:
            if release:
                device_admin.release_op(db, trash_id, token)
            return
        if not device_admin.holds_op(db, trash_id, token):
            raise RuntimeError("lost trash operation")
    count = 0
    if voice_root and batch["owner_id"] is not None:
        voice_storage.trash_device(voice_root, batch["device_id"], batch["owner_id"], trash_id,
                                   legacy_device_owned=True, before=batch["created_at"], token=token)
        count = voice_storage.trash_count(voice_root, trash_id)
    with connect(path) as db:
        # 自己取的 move 编号：完成确认和释放编号在同一个事务里，中间崩溃也不会留下「搬完了但编号没放」。
        sql = ("UPDATE trash SET recordings=?, voice_pending=0" + (", op=NULL, op_token=NULL, op_at=NULL" if release else "")
               + " WHERE id=? AND op_token=?")
        done = db.execute(sql, (count, trash_id, token)).rowcount
        db.commit()
    if done != 1:
        raise RuntimeError("lost trash operation")

def move_trash_with_own_op(path, voice_root, trash_id):
    """解绑收尾、后台补做用：自己取 move 执行权，搬完释放。拿不到（正在恢复 / 删除）就跳过，下轮再来。"""
    token = claim_trash_op(path, voice_root, trash_id, "move")
    if not token:
        return False
    try:
        move_trash_recordings(path, voice_root, trash_id, token, release=True)
    except Exception:
        with connect(path) as db:
            device_admin.release_op(db, trash_id, token)
        raise
    return True

def claim_trash_op(path, voice_root, trash_id, op):
    """取得回收站批次的执行权（主库），并把编号同步到语音库；取不到返回 None。"""
    with connect(path) as db:
        token = device_admin.claim_op(db, trash_id, op)
    if token and voice_root:
        try:
            voice_storage.set_trash_op(voice_root, trash_id, token)
        except Exception:
            with connect(path) as db:
                device_admin.release_op(db, trash_id, token)
            raise
    return token

def op_keeper(path, trash_id, token):
    """给语音库那一步用的「执行权还在吗」检查（每次查都续租）。"""
    def keep_going():
        with connect(path) as db:
            return device_admin.holds_op(db, trash_id, token)
    return keep_going

def purge_trash_everywhere(path, voice_root, trash_id, token, actor_id=None):
    """永久删除一批回收站（调用方已取得 purge 执行权 token）：先补完没搬的录音，再删语音库（先删音频、
    再删行），最后删主库摘要。每个不可逆步骤前都核对执行权；任何一步出错抛出，主库摘要还在，下次接着做。"""
    keep_going = op_keeper(path, trash_id, token)
    if not keep_going():
        raise RuntimeError("lost trash operation")
    move_trash_recordings(path, voice_root, trash_id, token)
    with connect(path) as db:
        if not device_admin.mark_purge_started(db, trash_id, token):
            raise RuntimeError("lost trash operation")
    if voice_root:
        voice_storage.purge_trash(voice_root, trash_id, keep_going, token=token)
    with connect(path) as db:
        if not device_admin.holds_op(db, trash_id, token):
            raise RuntimeError("lost trash operation")
        device_admin.purge_trash(db, trash_id, actor_id)
        db.commit()

def migrate_device_settings_stamp(path, voice_root):
    """保存时间为空的老覆盖（可重入，每次启动都做，只处理空的）：这台还有上一任待清的 → 删掉；
    否则是现机主自己的 → 盖成现在，之后照常生效。"""
    with voice_storage.connection(voice_root) as vdb:
        rows = [r[0] for r in vdb.execute("SELECT device_id FROM device_settings WHERE updated_at IS NULL")]
    if not rows:
        return 0
    with connect(path) as db:
        pending = set(device_admin.pending_settings(db))
    now = time.time()
    with voice_storage.connection(voice_root) as vdb:
        for device in rows:
            if device in pending:
                vdb.execute("DELETE FROM device_settings WHERE device_id=? AND updated_at IS NULL", (device,))
            else:
                vdb.execute("UPDATE device_settings SET updated_at=? WHERE device_id=? AND updated_at IS NULL", (now, device))
    return len(rows)

def clear_device_settings(path, voice_root, device_id, version=None):
    """清这台的单独接听设置（上一任留下的）；成功才删待办，失败留给后台重试。
    动手前复核待办还在（version 给了就要一致）：新机主已经保存了自己的设置（会先删掉待办），就不清，免得误删。"""
    with connect(path) as db:
        row = db.execute("SELECT at FROM pending_settings_clear WHERE device_id=?", (int(device_id),)).fetchone()
    if not row or (version is not None and row["at"] != version):
        return
    if voice_root:
        # 条件删除：只删保存时间早于这次换机主的；新机主之后保存的不动。
        voice_storage.delete_device_settings(voice_root, device_id, older_than=row["at"])
    with connect(path) as db:
        db.execute("DELETE FROM pending_settings_clear WHERE device_id=? AND at=?", (int(device_id), row["at"]))
        db.commit()

def purge_device_trash(path, voice_root, now=None):
    """后台：补做没搬完的录音；过期的回收站永久删除；删除同步记录保留 90 天。"""
    with connect(path) as db:
        pending = device_admin.voice_pending(db)
        ids = device_admin.expired_trash(db, now)
        device_admin.prune(db, now)
        db.commit()
    for item in pending:
        try:
            move_trash_with_own_op(path, voice_root, item["id"])
        except Exception as error:
            print("trash recordings retry failed: %s" % type(error).__name__)
    with connect(path) as db:
        devices = device_admin.pending_settings_items(db)
    for device, version in devices:
        try:
            clear_device_settings(path, voice_root, device, version)
        except Exception as error:
            print("device settings clear retry failed: %s" % type(error).__name__)
    purged = 0
    for trash_id in ids:
        try:
            token = claim_trash_op(path, voice_root, trash_id, "purge")
            if not token:
                continue          # 正在恢复 / 已在删除：这一轮跳过
            try:
                purge_trash_everywhere(path, voice_root, trash_id, token)
                purged += 1
            except Exception:
                with connect(path) as db:
                    device_admin.release_op(db, trash_id, token)
                raise
        except Exception as error:
            print("trash purge failed (will retry): %s" % type(error).__name__)
    return purged

def expire(db):
    db.execute("UPDATE messages SET status='unknown' WHERE status='dispatching' AND id IN (SELECT id FROM delivery WHERE claimed < ?)", (time.time()-180,))
    sms_delivery.prune(db)
    now = time.time()
    # 过期看 expires_at（新行入库时写 now+600）；老行按 created_at 算；计划关机期间会延长到开机后。
    db.execute("UPDATE messages SET status='expired' WHERE status='queued' AND "
               "COALESCE(expires_at, COALESCE(CAST(strftime('%s', created_at) AS REAL), ?) + 600) < ?",
               (now, now))

# 远程升级的最小可用闭环：
#   设备（libfota2）→ GET /v1/fota/check?imei=..&version=..&firmware_name=..
#   需要升级 → 200 + 升级包二进制；不需要/条件不满足 → 300 及以上（libfota2 对自建服务器的硬约定）。
# 升级包与 manifest.json 放在 SIMVOICE_FIRMWARE_DIR（默认 /var/lib/simvoice/firmware）。
FOTA_NO_UPGRADE = 300
# 升级包平台：没标 = 旧板 Air780；"air8000" = 只走 Wi‑Fi 的 Air8000W（底层固件不同，脚本包不能互刷）。
FOTA_PLATFORMS = ("air8000",)
FIRMWARE_DIR = None     # 升级包目录；main 里设置，设备清单用它算「有没有新版本」
FOTA_BUTTON_MIN = "1.3.19"  # 从这个版本起脚本才认识 App 的更新指令；更老的只能用电脑烧录
SIM_TYPES = ("physical", "esim")
BRIDGE_SYSTEMS = ("windows", "macos", "linux", "synology", "fnos")
UPDATE_ALLOW_SECONDS = 1800  # 设备收到更新指令后，多久内可以下载升级包
UPDATE_REQUEST_TTL = 3600   # 更新指令的有效期：过期不再下发，免得设备隔很久突然重启
REBOOT_REQUEST_TTL = 600    # 重启指令的有效期：过期丢弃，免得设备很久以后突然重启
QUIET_OFF_MIN_VERSION = "2.4.7"  # 2.4.5 起认识关机时段；2.4.7 起走 4G 时不关（低于它的都不让设关机）
REBOOT_MIN_VERSION = "1.3.26"  # 从这个版本起脚本才认识服务端的重启指令
LINK_HUB = None         # 设备长连接（门铃）；main 里启动，测试或未启动时为 None，poll 行为不变
POLL_WAIT_MAX = 55      # 设备长轮询最长挂起秒数（nginx 对 /v1/device/poll 单独放宽到 75 秒；要小于 90 秒离线判定）
POLL_WAIT_STEP = 1.0    # 挂起期间查队列的间隔

PRIVACY_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SimVoice 隐私政策 · Privacy Policy</title>
<style>
body{margin:0;background:#f7f7f9;color:#1c1c1e;font:16px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:720px;margin:0 auto;padding:32px 20px 64px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 6px}
p{margin:0 0 10px;color:#3a3a3c}hr{border:0;border-top:1px solid #d9d9de;margin:28px 0}
.small{color:#8e8e93;font-size:13px}
</style></head><body><main>
<h1>SimVoice 隐私政策</h1>
<p class="small">最后更新 2026-11-04</p>
<h2>概要</h2>
<p>SimVoice 把你自己的蜂窝网关连接到 iPhone，用来收发短信和接打电话。为此，我们会在位于美国的服务器上保存短信、通话记录，以及你开启后的录音和转写。我们不投放广告、不做用户画像、不出售个人信息，也不把你的数据交给第三方 AI。</p>
<h2>负责人与联系方式</h2>
<p>SimVoice 的运营者负责处理你的个人信息，并指定隐私负责人处理相关事务。如需咨询、访问或更正数据、投诉，请发邮件至 {{PRIVACY_EMAIL}}。</p>
<h2>我们收集哪些信息</h2>
<p>账户：邮箱、加盐哈希后的密码（不保存明文）、登录会话。</p>
<p>网关与 SIM：IMEI、手机号、运营商和国家、固件版本、在线状态。</p>
<p>通信内容：网关收发的短信内容、号码和时间；通话号码、方向、时间和状态。</p>
<p>录音和转写：仅在你开启后保存通话录音及转写文字。</p>
<p>你填写的内容：通讯录备注、Telegram Bot Token 和 Chat ID，以及你配置的转发渠道信息（Webhook 地址、签名密钥、SendKey、邮箱账号、授权码和收发件地址）。</p>
<p>设备与运行信息：Apple 推送令牌、设备名称、IP 地址、错误日志。</p>
<p>麦克风：仅在通话时使用。App 不读取 iPhone 系统通讯录。短信内容和通话对方的号码来自你的网关；这些信息也涉及与你通信的人。</p>
<h2>我们如何收集</h2>
<p>你在 App 中填写信息；你绑定的网关自动上报；App 和服务器在连接、通话、发送通知时产生。我们不向数据经纪商或其他来源购买信息。</p>
<h2>我们为什么使用这些信息</h2>
<p>登录和保护账户；把短信和来电从网关转到你的 iPhone；保存记录和录音；在你开启后生成转写；发送你开启的通知；排查故障、防止滥用。我们不会将这些信息用于其他目的，除非另行征得你的同意或法律要求。</p>
<h2>保存地点和跨境传输</h2>
<p>数据保存在你的 iPhone 和我们位于美国的服务器上。你所在地可能是加拿大或其他地区，这意味着你的信息会被传输到境外，并受美国法律约束，美国的法院、执法或国家安全机构可能依法要求获取。语音节点上的录音上传到主服务器后即从节点删除。</p>
<h2>录音和转写</h2>
<p>录音默认关闭，由你为每张 SIM 单独开启。转写由我们服务器上自行运行的语音识别模型完成，不发送给第三方 AI。翻译和摘要在你的 iPhone 上处理。不同地区对通话录音的要求不同，有些地区要求所有参与方同意；开启录音前，你有责任了解当地法律，并在需要时告知对方。</p>
<h2>与谁共享</h2>
<p>Apple 推送服务：投递你开启的通知。</p>
<p>服务器托管商：提供运行服务所需的基础设施。</p>
<p>移动运营商：短信和通话本身经其网络传输。</p>
<p>Telegram：仅在你配置并开启后，把短信、来电和转写通知发到你自己的 Bot。Telegram 是你自行选择连接的服务，适用其自己的隐私政策。</p>
<p>企业微信、Server酱、飞书、钉钉和邮箱服务商：仅在你配置并开启后，把短信、来电和转写通知发到你指定的地址。这些是你自行选择连接的服务，适用其自己的隐私政策。</p>
<p>除 Telegram 和上述转发渠道外，上述服务商只为提供服务而处理数据，我们要求其提供不低于本政策的保护。法律要求时，我们可能依法披露信息。我们不出售个人信息。</p>
<h2>保留多久</h2>
<p>短信和通话记录：保留到你删除或账户被删除。</p>
<p>录音和转写：按你选择的期限（30 天、180 天或永久）保留；删除录音时转写一并删除。</p>
<p>运行日志：达到存储上限后自动覆盖，不用于其他目的。</p>
<p>已同步到 iPhone 的内容保留在本机，卸载 App 即可清除。</p>
<h2>注销账户</h2>
<p>在 App 中打开“设置”，滑到最底部，选择“注销账户”，确认后输入密码即可申请。申请后有 7 天等待期，账户照常可用，通知也会继续发送，你可以随时撤销。等待期满后，我们通常会在 24 小时内永久删除账户、短信、通话记录、录音、转写、通讯录备注、Telegram 和其他转发配置以及凭据，并解除网关绑定。删除后只保留：不含邮箱、号码或内容的安全审计记录；未绑定的网关硬件记录（IMEI），用于防止设备被冒用。运行日志可能短暂保留，直到被自动覆盖。</p>
<h2>你的权利和选择</h2>
<p>你可以随时在 App 中关闭录音、转写、通知、Telegram 和其他第三方转发，删除单条录音和备注，或撤回同意并注销账户；撤回后，相关功能可能无法使用。你也有权访问或更正你的个人信息，并了解其使用和披露情况：请发邮件至 {{PRIVACY_EMAIL}}，我们会在 30 天内答复。</p>
<h2>安全</h2>
<p>我们使用 HTTPS 传输 API 数据，使用哈希保护密码，并限制服务器访问。任何系统都不能保证绝对安全。如发生可能对你造成重大损害的数据泄露，我们会按法律要求通知你和监管机构。</p>
<h2>儿童</h2>
<p>本服务不面向 13 岁以下儿童，我们也不会有意收集其个人信息。如你认为我们收集了儿童信息，请联系我们删除。</p>
<h2>投诉</h2>
<p>请先发邮件至 {{PRIVACY_EMAIL}}。如对处理结果不满意，加拿大用户可向加拿大隐私专员办公室（priv.gc.ca，1-800-282-1376）投诉；魁北克用户可联系魁北克信息访问委员会（cai.gouv.qc.ca）。</p>
<h2>政策变更</h2>
<p>如有重大变更，我们会更新本页日期，并在 App 内提示；涉及新的用途时，会重新征得你的同意。</p>
<hr>
<h1>SimVoice Privacy Policy</h1>
<p class="small">Last updated 2026-11-04</p>
<h2>Summary</h2>
<p>SimVoice connects your own cellular gateway to your iPhone so you can send and receive texts and make and answer calls. To do this, we store messages, call records, and, if you turn them on, recordings and transcripts on servers in the United States. We do not run ads, build profiles, sell personal information, or give your data to third-party AI.</p>
<h2>Who is responsible and how to reach us</h2>
<p>The operator of SimVoice is responsible for your personal information and has designated a privacy lead. For questions, access or correction requests, or complaints, email {{PRIVACY_EMAIL}}.</p>
<h2>What we collect</h2>
<p>Account: email, a salted hash of your password (never the password itself), and sign-in sessions.</p>
<p>Gateway and SIM: IMEI, phone number, carrier and country, firmware version, and online status.</p>
<p>Communications: text content, numbers, and times for messages your gateway sends or receives; numbers, direction, time, and state of calls.</p>
<p>Recordings and transcripts: call audio and transcript text, only if you turn them on.</p>
<p>What you enter: contact notes, your Telegram bot token and chat ID, and the forwarding details you set up (webhook addresses, signing secrets, SendKey, email account, app password, and sender and recipient addresses).</p>
<p>Device and operational data: Apple push token, device name, IP address, and error logs.</p>
<p>Microphone: used only during calls. The app does not read your iPhone's system contacts. Message content and the numbers of people you communicate with come from your gateway, and this information also relates to those people.</p>
<h2>How we collect it</h2>
<p>From what you enter in the app; automatically from the gateway you bind; and as the app and servers connect, handle calls, and send notifications. We do not buy information from data brokers or other sources.</p>
<h2>Why we use it</h2>
<p>To sign you in and protect your account; to relay messages and calls between your gateway and iPhone; to store your records and recordings; to create transcripts if you turn them on; to send the notifications you turn on; and to troubleshoot and prevent abuse. We will not use it for other purposes unless you consent or the law requires it.</p>
<h2>Where it is stored and cross-border transfers</h2>
<p>Data is stored on your iPhone and on our servers in the United States. If you are in Canada or elsewhere, your information is transferred outside your jurisdiction and is subject to U.S. law, and U.S. courts, law enforcement, or national security authorities may lawfully obtain access to it. Recordings on voice nodes are deleted from the node after they are uploaded to the main server.</p>
<h2>Recordings and transcripts</h2>
<p>Recording is off by default and is turned on separately for each SIM. Transcription runs on a speech recognition model hosted on our own server and is not sent to third-party AI. Translation and summaries are processed on your iPhone. Call recording laws vary, and some places require the consent of everyone on the call. Before turning on recording, you are responsible for understanding the law that applies and telling the other party when required.</p>
<h2>Who we share it with</h2>
<p>Apple Push Notification service: to deliver the notifications you turn on.</p>
<p>Server hosting providers: for the infrastructure that runs the service.</p>
<p>Mobile carriers: texts and calls travel over their networks.</p>
<p>Telegram: only if you set it up and turn it on, to send message, call, and transcript notices to your own bot. Telegram is a service you choose to connect, and its own privacy policy applies.</p>
<p>WeCom, ServerChan, Feishu, DingTalk, and email providers: only if you set them up and turn them on, to send message, call, and transcript notices to the address you choose. These are services you choose to connect, and their own privacy policies apply.</p>
<p>Other than Telegram and these forwarding services, these providers process data only to provide the service, and we require them to give protection at least equal to this policy. We may disclose information when legally required. We do not sell personal information.</p>
<h2>How long we keep it</h2>
<p>Messages and call records: until you delete them or your account is deleted.</p>
<p>Recordings and transcripts: for the period you choose (30 days, 180 days, or forever); deleting a recording also deletes its transcript.</p>
<p>Operational logs: automatically overwritten when they reach a storage limit, and not used for other purposes.</p>
<p>Content synced to your iPhone stays on it; removing the app clears it.</p>
<h2>Deleting your account</h2>
<p>In the app, open Settings, scroll to the bottom, tap Delete account, confirm, and enter your password. A 7-day waiting period follows, during which your account keeps working, notifications continue, and you can cancel at any time. When it ends, we normally permanently delete your account, messages, call records, recordings, transcripts, contact notes, Telegram and other forwarding settings, and credentials within 24 hours, and unbind your gateways. Afterward we keep only a security audit entry with no email, phone number, or content, and an unbound gateway hardware record (IMEI) to prevent device impersonation. Operational logs may remain briefly until they are overwritten.</p>
<h2>Your rights and choices</h2>
<p>You can turn off recording, transcription, notifications, Telegram, and other third-party forwarding in the app at any time, delete individual recordings and notes, or withdraw consent by deleting your account; some features may stop working as a result. You also have the right to access or correct your personal information and to learn how it has been used and disclosed: email {{PRIVACY_EMAIL}} and we will respond within 30 days.</p>
<h2>Security</h2>
<p>We use HTTPS for API traffic, hash passwords, and restrict server access. No system is perfectly secure. If a breach could cause you significant harm, we will notify you and regulators as the law requires.</p>
<h2>Children</h2>
<p>The service is not directed to children under 13, and we do not knowingly collect their personal information. If you believe we have, contact us and we will delete it.</p>
<h2>Complaints</h2>
<p>Please email {{PRIVACY_EMAIL}} first. If you are not satisfied, users in Canada can complain to the Office of the Privacy Commissioner of Canada (priv.gc.ca, 1-800-282-1376), and users in Quebec can contact the Commission d'accès à l'information (cai.gouv.qc.ca).</p>
<h2>Changes</h2>
<p>If we make a material change, we will update the date on this page and let you know in the app. For new purposes, we will ask for your consent again.</p>
</main></body></html>
"""

# 生产严格模式（SIMVOICE_FOTA_STRICT=1）：只接受分型号清单；
# 每份包必须带版本、文件名、sha256、适配底包（firmware_name）——缺一项整份清单作废，
# 绝不下发约束不全的包；旧单包格式只留作开发入口（不开 strict 时行为与之前一致）。
FOTA_STRICT = os.environ.get("SIMVOICE_FOTA_STRICT", "") == "1"

def fota_version_tuple(text):
    """只接受 A.B.C 三段数字；其它一律当作无效版本（返回 None）。"""
    if not isinstance(text, str):
        return None
    match = re.fullmatch(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})", text)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())

def fota_newer(current, candidate):
    """设备当前版本是否低于待发布版本。三段数字逐段比较，语义直观（不受合宙平台 B 段规则影响）。"""
    one, two = fota_version_tuple(current), fota_version_tuple(candidate)
    return bool(one and two and two > one)

def fota_models(folder):
    """清单里登记了的型号集合（读不出清单就当空）。"""
    try:
        with open(os.path.join(folder, "manifest.json"), encoding="utf-8") as source:
            data = json.load(source)
    except (OSError, ValueError):
        return set()
    packages = data.get("packages") if isinstance(data, dict) else None
    return set(packages) if isinstance(packages, dict) else set()

def fota_manifest(folder, model="", strict=False, imei=""):
    """读取并校验升级清单；任何异常（文件缺失/半包/版本非法）都当作「没有升级包」，绝不下发。

    【分型号 OTA 2026-10-31】清单支持两种写法：
      · 单包（老格式）：顶层直接写 version / file / firmware_name / sha256；
      · 分型号：[packages][型号] 各一份包，另用 default_model 指定「老固件没报型号时用哪一份」。
        设备从 1.3.3 起在请求里带 model：EHN 与 EHV 各自拿自己那一份；型号键没登记就**拒绝**
        （300），绝不回退默认包，防止把别的模组的脚本刷进去。没带 model 的老固件按 default_model
        兜底（当前在网设备全是 EHN，且第 1 步已强制 IMEI 登记，不会落到陌生设备上）。
    【R4 2026-11-01】strict（生产）：只接受分型号清单，且选中的那份必须带齐
        version / file / sha256 / firmware_name 四项，缺一项整份作废。
    """
    if not folder:
        return None
    try:
        with open(os.path.join(folder, "manifest.json"), encoding="utf-8") as source:
            data = json.load(source)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    packages = data.get("packages")
    # 按设备发包：升级包里有这台设备自己的 config.lua（身份和凭据），绝不能发给别的设备。
    # 登记了 IMEI 的设备只认自己那一份，没有就视为无包，不会回落到按型号共用的包。
    devices = data.get("devices")
    per_device = isinstance(devices, dict) and imei in devices
    if per_device:
        entry = devices[imei]
        if not isinstance(entry, dict):
            return None
    elif isinstance(packages, dict):
        key = model or data.get("default_model") or ""
        entry = packages.get(key) if (key in packages) else None
        if not isinstance(entry, dict):
            return None
    elif strict:
        return None   # 生产环境只接受分型号清单；旧单包格式只留作开发入口
    else:
        entry = data
    version = entry.get("version")
    name = entry.get("file")
    if fota_version_tuple(version) is None or not isinstance(name, str) \
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", name):
        return None
    digest = entry.get("sha256")
    if strict:
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        if not isinstance(entry.get("firmware_name"), str) or not entry["firmware_name"]:
            return None
    # 只允许清单目录下的相对文件名：防止 manifest 被改成 ../ 去读服务器上的别的文件。
    path = os.path.join(folder, name)
    if not os.path.isfile(path):
        return None
    # 有 sha256 就必须对得上：防止升级包上传到一半被当成可用包下发（刷坏设备）。
    if isinstance(digest, str) and digest:
        with open(path, "rb") as package:
            if hashlib.sha256(package.read()).hexdigest() != digest.lower():
                return None
    return dict(version=version, path=path, size=os.path.getsize(path),
                firmware_name=entry.get("firmware_name") or "", dtmf_core=entry.get("dtmf_core") is True,
                platform=entry.get("platform") if entry.get("platform") in FOTA_PLATFORMS else "",
                per_device=per_device)

def handler(path, token, device_token=None, voice_account=None, voice_root=None, owner_id=1, firmware_dir=None):
    # 【换共享设备密钥 2026-12-08】过渡期主控同时认新旧两把：SIMVOICE_DEVICE_TOKEN_PREV = 换下来的旧密钥。
    # 板子靠脚本升级换上新密钥后，把 _PREV 删掉，旧固件就连不上了。
    previous = os.environ.get("SIMVOICE_DEVICE_TOKEN_PREV", "")
    shared_keys = [k for k in (device_token, previous if len(previous) >= 32 and previous != token else "") if k]

    def shared_key(supplied):
        return any(hmac.compare_digest(supplied, ("Bearer " + k).encode()) for k in shared_keys)

    class API(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # No phone numbers, content or credentials in access logs.

        def reply(self, code, data):
            raw = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        device_id = 1   # 默认设备 1（旧单设备部署）；设备请求通过注册表鉴权后会被覆盖成真实设备号。
        # 本次请求是不是用「共享设备密钥」鉴权的（旧 env 密钥）：
        # 是的话，poll 时按 IMEI 认设备，而不是一律算设备 1（新增设备就不必手工配 token）。
        legacy_device_key = False
        # 本次请求属于哪个账号；旧 App 密钥映射到管理员账号。
        user_id = None
        user_email = ""
        user_role = "user"
        auth_kind = "none"
        bearer = ""

        def authorized(self):
            # /v1/fota/ 也是设备接口：走每台设备各自的 token（libfota2 支持自定义 header）。
            is_device = self.path.startswith("/v1/device/") or self.path.startswith("/v1/fota/")
            # 注册/登录本身不需要凭据；其余 /v1/auth/* 需要（旧密钥也可以，见下）。
            if self.path in ("/v1/auth/login", "/v1/auth/register"):
                return True
            if is_device and not device_token:
                self.reply(503, {"error": "设备接口未配置"})
                return False
            supplied = self.headers.get("Authorization", "").encode()
            if supplied.startswith(b"Bearer "):
                self.bearer = supplied[7:].decode("utf-8", "replace").strip()
            if not is_device:
                # 1) 旧 App 访问密钥：继续可用，映射到管理员账号（升级时现有手机不掉线）。
                if hmac.compare_digest(supplied, ("Bearer " + token).encode()):
                    self.user_id = owner_id
                    self.user_email = os.environ.get("SIMVOICE_OWNER_EMAIL", "owner@simvoice.local")
                    self.user_role = "admin"
                    self.auth_kind = "legacy"
                    return True
                # 2) 邮箱/密码登录换来的会话 token。
                if self.bearer:
                    try:
                        with connect(path) as db:
                            row = auth.resolve_session(db, self.bearer)
                            if row:
                                self.user_id = int(row["id"])
                                self.user_email = row["email"]
                                self.user_role = row["role"]
                                self.auth_kind = "session"
                                return True
                    except sqlite3.OperationalError:
                        pass
                self.reply(401, {"error": "需要有效的访问密钥"})
                return False
            try:
                with connect(path) as db:
                    rows = db.execute("SELECT id, token, owner_id FROM device WHERE token IS NOT NULL AND token<>''").fetchall()
            except sqlite3.OperationalError:
                rows = []   # 注册表还没建/还没 bootstrap：直接走下面的旧密钥回落
            for row in rows:
                if hmac.compare_digest(supplied, ("Bearer " + row["token"]).encode()):
                    self.device_id = row["id"]
                    self.user_id = int(row["owner_id"]) if row["owner_id"] is not None else owner_id
                    self.auth_kind = "device"
                    # 那把「共享设备密钥」很可能已经写进**设备 1 的注册表行**
                    # （register_legacy_device 会把 env 密钥存给设备 1），于是这一支就命中了、压根走不到下面的回落分支
                    # → legacy_device_key 恒为 False → poll 里的「按 IMEI 认设备」永远不生效（不同 IMEI 都被算成设备 1）。
                    # 所以这里补一次：提交的就是那把共享密钥时，照样标记为共享密钥。
                    if shared_key(supplied):
                        self.legacy_device_key = True
                    return True
            # 注册表里没有匹配（老库刚升级、或测试环境直接传 env 密钥）：回落到旧『单一设备密钥』→ 设备 1。
            if shared_key(supplied):
                self.device_id = 1
                self.user_id = owner_id
                self.auth_kind = "device"
                self.legacy_device_key = True
                return True
            self.reply(401, {"error": "需要有效的设备密钥"})
            return False

        def user_device_ids(self, db):
            """当前账号名下的设备号；用于录音/设置等按设备归属过滤。"""
            if self.user_id is None:
                return []
            return [row[0] for row in db.execute("SELECT id FROM device WHERE owner_id=?", (self.user_id,))]

        def web_credentials(self, db):
            """给当前账号分配/复用 WebRTC 端点（App 和网页共用；号码 = 账号编号 × 10000 + 1，每账号独立密码）。

            网页端点与 App 端点分开：网页只用 WSS + DTLS-SRTP，关掉页面就注销；
            同一个账号的 App 仍走原来的 UDP 端点，互不影响。
            """
            row = db.execute("SELECT endpoint, password FROM user_web_sip WHERE owner_id=?",
                             (self.user_id,)).fetchone()
            if row is None:
                slot = web_endpoint_for(self.user_id)
                password = uuid.uuid4().hex
                db.execute("INSERT INTO user_web_sip(owner_id,endpoint,password,created_at) VALUES(?,?,?,?)",
                           (self.user_id, slot, password, datetime.now(timezone.utc).isoformat()))
                db.commit()
                row = (slot, password)
                write_asterisk(path)   # 新端点要渲染进 simvoice-web-endpoints.conf 才能注册
            # 策略文件里必须有「网页端点 → 账号」映射，AGI 才能授权拨号和来电振铃。
            write_policy(path, voice_root, owner_id)
            # App 会同时注册 US1/US2；网页也照做，按所选 SIM 的 sip_host 选对应 SIP 节点。
            # 两个 WSS 入口都由主控的 nginx 提供：/ws 直达 US1，/ws-us2 隧道到 US2。
            payload = dict(username=row[0], password=row[1],
                           host=SITE["web_servers"][0]["host"], ws_path=SITE["web_servers"][0]["ws_path"],
                           servers=[dict(item) for item in SITE["web_servers"]],
                           stun=["stun:%s:%d" % (VOICE_ROUTES["us1"], SITE["stun_port"])])
            # 网页在公网 NAT 后面时需要 TURN 中继；用短期凭据，避免把静态密码写进前端。
            secret = os.environ.get("SIMVOICE_TURN_SECRET", "")
            if len(secret) >= 16:
                expiry = int(time.time()) + 3600
                username = "%d:%d" % (expiry, int(self.user_id))
                credential = base64.b64encode(
                    hmac.new(secret.encode(), username.encode(), hashlib.sha1).digest()).decode()
                payload["turn"] = dict(
                    username=username, credential=credential, expires_at=expiry,
                    urls=["turn:%s:%d?transport=tcp" % (VOICE_ROUTES["us1"], SITE["stun_port"]),
                          "turn:%s:%d?transport=udp" % (VOICE_ROUTES["us1"], SITE["stun_port"])])
            return payload

        def voice_account(self, db):
            """ 只把通话凭据发给「名下真有带语音 SIM」的账号，且每人一个独立端点。

            原来所有登录账号（包括一台设备都没有的新账号）都拿到同一份 1003 凭据 ——
            SIP 侧分不出谁是谁，任何能注册的人都能顶掉别人的注册、用别人的身份拨号。
            现在：没有带 voice 的设备 → 403；管理员沿用 1003（行为完全不变）；其它账号从端点池各领一个。
            """
            if not voice_account:
                self.reply(503, {"error": "通话尚未配置"}); return
            if self.user_id is None:
                self.reply(401, {"error": "请先登录"}); return
            # capabilities 为空的是老库/占位设备：按默认能力（含 voice）算，避免升级后管理员突然拨不出去。
            has_voice = db.execute("SELECT 1 FROM device WHERE owner_id=? AND claimed=1 "
                                   "AND (capabilities LIKE '%voice%' OR capabilities IS NULL OR capabilities='') "
                                   "LIMIT 1", (self.user_id,)).fetchone()
            if not has_voice:
                self.reply(403, {"error": "这个账号名下还没有带语音的 SIM，先在设置里添加一台网关"}); return
            if self.user_role == "admin":
                payload = dict(voice_account)
                web = self.web_credentials(db)
                if web: payload["web"] = web
                self.reply(200, payload); return
            row = db.execute("SELECT endpoint, password FROM user_sip WHERE owner_id=?",
                             (self.user_id,)).fetchone()
            if row is None:
                used = {item[0] for item in db.execute("SELECT endpoint FROM user_sip")}
                slot, password = None, ""
                for candidate in APP_SIP_POOL:
                    if candidate in used or candidate in STATIC_APP_ENDPOINTS:
                        continue
                    slot, password = candidate, uuid.uuid4().hex
                    break
                if not slot:
                    self.reply(503, {"error": "本机的通话分机已用完，请联系管理员"}); return
                db.execute("INSERT INTO user_sip(owner_id,endpoint,password,created_at) VALUES(?,?,?,?)",
                           (self.user_id, slot, password, datetime.now(timezone.utc).isoformat()))
                db.commit()
                row = (slot, password)
                write_asterisk(path)   # 新段端点要渲染进 simvoice-apps.conf 才能注册
            write_policy(path, voice_root, owner_id)
            payload = dict(host=voice_account["host"], port=voice_account["port"],
                           username=row[0], password=row[1])
            web = self.web_credentials(db)
            if web: payload["web"] = web
            self.reply(200, payload)

        def user_preferences(self, db):
            """当前账号的设置（缺省时用 DEFAULTS；不同账号互不影响）。"""
            row = db.execute("SELECT data FROM user_preferences WHERE owner_id=?", (self.user_id,)).fetchone()
            try:
                stored = json.loads(row[0]) if row else {}
            except ValueError:
                stored = {}
            return settings_with_defaults(stored)

        def telegram_state(self, db):
            if not voice_root:
                self.reply(503, {"error": "语音服务未配置"}); return
            try:
                row = telegram_account(voice_root, self.user_id)
            except (sqlite3.OperationalError, OSError, ValueError):
                self.reply(503, {"error": "语音服务未配置"}); return
            token = row.get("bot_token", "") or ""
            chat = row.get("chat_id", "") or ""
            configured = bool(token and chat)
            global_ready = bool(os.environ.get("SIMVOICE_TELEGRAM_API")
                                and os.environ.get("SIMVOICE_TELEGRAM_CHAT_ID"))
            if configured:
                # 配置过就以账号自己的开关为准；关掉后管理员也不再回落全局（避免「关了还收到」）。
                source = "account" if row.get("enabled") else "none"
            elif self.user_role == "admin" and global_ready:
                source = "global"
            else:
                source = "none"
            self.reply(200, dict(enabled=bool(row.get("enabled")), chat_id=chat,
                                 bot_token_set=configured, bot_token_masked=telegram_mask(token),
                                 source=source))

        def telegram_save(self, db, data):
            if not voice_root:
                self.reply(503, {"error": "语音服务未配置"}); return
            enabled = data.get("enabled")
            if type(enabled) is not bool:
                self.reply(400, {"error": "开关值无效"}); return
            chat = data.get("chat_id")
            if not isinstance(chat, str):
                self.reply(400, {"error": "Chat ID 无效"}); return
            chat = chat.strip()
            if chat and not TG_CHAT_RE.fullmatch(chat):
                self.reply(400, {"error": "Chat ID 必须是数字（群组为负数）"}); return
            try:
                existing = telegram_account(voice_root, self.user_id)
            except (sqlite3.OperationalError, OSError, ValueError):
                self.reply(503, {"error": "语音服务未配置"}); return
            token = existing.get("bot_token", "") or ""
            if data.get("clear_token") is True:
                token = ""
            elif "bot_token" in data:
                value = data.get("bot_token")
                if not isinstance(value, str):
                    self.reply(400, {"error": "Bot Token 无效"}); return
                value = value.strip()
                if value and not TG_TOKEN_RE.fullmatch(value):
                    self.reply(400, {"error": "Bot Token 格式不正确"}); return
                if value:
                    token = value
            if enabled and not chat:
                self.reply(400, {"error": "请填写 Chat ID"}); return
            if enabled and not token:
                self.reply(400, {"error": "请填写 Bot Token"}); return
            save_telegram_account(voice_root, self.user_id, token, chat, enabled)
            self.telegram_state(db)

        def telegram_token(self, db):
            """用户点「复制」时才返回本账号自己的 Bot Token；全局配置的 Token 永远不返回。"""
            if not voice_root:
                self.reply(503, {"error": "语音服务未配置"}); return
            try:
                value = telegram_account(voice_root, self.user_id).get("bot_token", "") or ""
            except (sqlite3.OperationalError, OSError, ValueError):
                self.reply(503, {"error": "语音服务未配置"}); return
            if not value:
                self.reply(404, {"error": "还没有保存 Bot Token"}); return
            db.execute("INSERT INTO security_events(user_id,event,at) VALUES(?,?,?)",
                       (self.user_id, "telegram_token_copied", time.time()))
            db.commit()
            self.reply(200, dict(bot_token=value))

        def telegram_test(self):
            if not voice_root:
                self.reply(503, {"error": "语音服务未配置"}); return
            import tg_notify
            if not tg_notify.has_target(voice_root, self.user_id):
                self.reply(400, {"error": "请先配置并启用 Telegram"}); return
            error = tg_notify.send("SimVoice Telegram 测试消息", self.user_id, voice_root)
            if error is None:
                self.reply(200, {"ok": True})
            else:
                self.reply(502, {"error": "发送失败：" + error})

        def notify_channels_state(self):
            if not voice_root:
                self.reply(503, {"error": "语音服务未配置"}); return
            with voice_storage.connection(voice_root) as db:
                notify_channels.init(db)
                self.reply(200, dict(items=notify_channels.list_channels(db, self.user_id)))

        def notify_channel_action(self, data):
            """POST /v1/notify/channels/{渠道}：保存；.../test：发测试消息；.../delete：删除配置。"""
            if not voice_root:
                self.reply(503, {"error": "语音服务未配置"}); return
            match = re.fullmatch(r"/v1/notify/channels/([a-z]{1,20})(?:/(test|delete))?", self.path)
            if not match or match[1] not in notify_channels.CHANNELS:
                self.reply(404, {"error": "接口不存在"}); return
            channel, action = match[1], match[2]
            with voice_storage.connection(voice_root) as db:
                notify_channels.init(db)
                if action == "delete":
                    notify_channels.delete_channel(db, self.user_id, channel)
                elif action is None:
                    notify_channels.save_channel(db, self.user_id, channel, data.get("enabled"),
                                                 data.get("keywords"), data.get("config", {}))
                else:
                    config = notify_channels.get_config(db, self.user_id, channel)
                    if not config:
                        self.reply(400, {"error": "请先保存配置"}); return
            if action == "test":
                # 发送放在数据库连接外：网络慢时不占着库。
                error = notify_channels.deliver(channel, config, "SimVoice 测试消息")
                if error:
                    self.reply(502, {"error": "发送失败：" + error}); return
            self.reply(200, dict(ok=True))

        def device_quota_full(self, db):
            """ 当前账号已认领设备是否已到 100 台上限。"""
            if self.user_id is None:
                return True
            count = db.execute("SELECT COUNT(*) FROM device WHERE owner_id=? AND claimed=1",
                               (self.user_id,)).fetchone()[0]
            return count >= MAX_DEVICES_PER_ACCOUNT

        def finish_release(self, db, result):
            """移除 / 收回之后：先提交，再把录音搬进回收站（文件移动在提交之后），最后重写策略和 Asterisk。"""
            db.commit()
            # 主库已提交（设备已解绑）。下面任何一步出错都只记日志，策略和 Asterisk 一定重写；
            # 录音没搬完的批次留着 voice_pending=1，后台定时补做。
            try:
                # 设备回到设备池：清掉这台的单独接听设置（自动接听、录音等），下一个机主不继承。
                # 失败时待办（pending_settings_clear，和解绑同一事务写入）留着，后台重试。
                clear_device_settings(path, voice_root, result["device_id"])
            except Exception as error:
                print("release: delete device settings failed (will retry): %s" % type(error).__name__)
            if result.get("trash_id"):
                try:
                    move_trash_with_own_op(path, voice_root, result["trash_id"])
                except Exception as error:
                    print("release: trash recordings failed (will retry): %s" % type(error).__name__)
            write_policy(path, voice_root, owner_id)
            write_asterisk(path)

        def settle_old_settings(self, db, device_id):
            """设备刚被新机主认领 / 绑定：上一任移除时没清掉的单独接听设置，现在立刻清（失败留给后台）。"""
            if int(device_id) in device_admin.pending_settings(db):
                try:
                    clear_device_settings(path, voice_root, device_id)
                except Exception as error:
                    print("settle old device settings failed: %s" % type(error).__name__)

        def require_admin(self):
            if self.user_role != "admin" or self.user_id is None:
                self.reply(403, {"error": "只有管理员能用"}); return False
            return True

        def owns_device(self, db, device_id, strict=False):
            """普通账号只能看、只能用自己名下的设备；别人的设备一律按「不存在」处理，不泄露存在性。
            管理员（用户 2026-12-01 定）：所有设备都能看、能管（短信、日志、切线路、测速、设置、升级、重启等），
            2026-12-02 起也能用别人的卡发短信（短信记在机主名下）。转让、判断「是不是机主本人」两处传
            strict=True，按真实归属判断。"""
            if not strict and self.user_role == "admin":
                return bool(db.execute("SELECT 1 FROM device WHERE id=?", (int(device_id),)).fetchone())
            return bool(db.execute("SELECT 1 FROM device WHERE id=? AND owner_id=?",
                                   (int(device_id), self.user_id)).fetchone())

        def owns_recording(self, ident):
            """录音归属：录的时候属于这个账户（owner_id）；老的没有归属的行退回「这台设备现在是我的」。"""
            if not voice_root or self.user_id is None:
                return False
            owner, device = voice_storage.recording_owner(voice_root, ident)
            if owner is not None:
                return int(owner) == int(self.user_id)
            if device is None:
                return False
            with connect(path) as db:
                allowed = set(self.user_device_ids(db))
            return device in allowed

        def auth_request(self, db, data):
            """邮箱+密码：注册 / 登录 / 退出 / 改密。忘记密码不发邮件，由管理员 CLI 重置。"""
            ip = auth.client_ip(self.headers, self.client_address[0])
            if self.path == "/v1/auth/register":
                key = "reg:" + ip
                wait = auth.REGISTER_THROTTLE.retry_after(key)
                if wait:
                    self.reply(429, {"error": "注册过于频繁，请稍后再试", "retry_after": wait}); return
                try:
                    email = auth.normalize_email(data.get("email"))
                    user_id = auth.create_user(db, email, data.get("password"),
                                               max_users=auth.max_users_from_env())
                except ValueError as error:
                    auth.REGISTER_THROTTLE.fail(key)
                    message = str(error)
                    self.reply(403 if "人数已满" in message else (409 if "已经注册" in message else 400),
                               {"error": message}); return
                token, expires = auth.issue_session(db, user_id, ip)
                db.commit()
                self.reply(201, dict(token=token, email=email, role="user", expires_at=expires))
                return
            if self.path == "/v1/auth/login":
                raw_email = data.get("email") if isinstance(data.get("email"), str) else ""
                key = "login:%s:%s" % (ip, raw_email.strip().lower())
                wait = auth.LOGIN_THROTTLE.retry_after(key)
                if wait:
                    self.reply(429, {"error": "尝试次数过多，请稍后再试", "retry_after": wait}); return
                user = auth.authenticate(db, data.get("email"), data.get("password"))
                if not user:
                    auth.LOGIN_THROTTLE.fail(key)
                    self.reply(401, {"error": "邮箱或密码不正确"}); return
                auth.LOGIN_THROTTLE.succeed(key)
                token, expires = auth.issue_session(db, int(user["id"]), ip)
                db.commit()
                self.reply(200, dict(token=token, email=user["email"], role=user["role"], expires_at=expires,
                                     deletion_purge_at=deletion_purge_at(db, int(user["id"]))))
                return
            if self.path == "/v1/auth/relay-logout":
                # 中转程序退出登录：删掉这个账号的中转机，勾了中转的板子改回直连所选节点。
                removed = relay_remove(db, int(self.user_id))
                db.commit()
                if removed:
                    write_policy(path, voice_root, owner_id)
                self.reply(200, {"ok": True}); return
            if self.path == "/v1/auth/logout":
                if self.auth_kind == "session" and self.bearer:
                    auth.revoke_session(db, self.bearer)
                    db.commit()
                self.reply(200, dict(ok=True)); return
            if self.path == "/v1/auth/password":
                if self.auth_kind != "session" or self.user_id is None:
                    self.reply(403, {"error": "请先用邮箱和密码登录"}); return
                try:
                    auth.change_password(db, self.user_id, data.get("old_password"),
                                         data.get("new_password"), keep_token=self.bearer)
                except ValueError as error:
                    self.reply(400, {"error": str(error)}); return
                # 光改密码哈希不算完：旧 SIP 凭据、旧手机推送一起作废。
                # 当前会话保留（keep_token），App 用它重新领 SIP 凭据、重新登记推送。
                sip_changed = revoke_user_access(db, self.user_id, "password_changed")
                db.commit()
                if sip_changed:
                    write_asterisk(path)
                write_policy(path, voice_root, owner_id)
                self.reply(200, dict(ok=True)); return
            if self.path == "/v1/auth/delete":
                if self.auth_kind != "session" or self.user_id is None:
                    self.reply(403, {"error": "请先用邮箱和密码登录"}); return
                if self.user_role == "admin":
                    self.reply(403, {"error": "管理员账号不能在 App 内注销，请联系维护人员"}); return
                if data.get("confirm") is not True:
                    self.reply(400, {"error": "请先确认要删除账户和全部数据"}); return
                row = db.execute("SELECT password_hash FROM users WHERE id=?", (self.user_id,)).fetchone()
                if not row or not auth.verify_password(data.get("password"), row["password_hash"]):
                    self.reply(403, {"error": "密码不正确"}); return
                purge_at = request_account_deletion(db, self.user_id)
                db.commit()
                self.reply(200, dict(ok=True, pending=True, purge_at=purge_at)); return
            if self.path == "/v1/auth/delete/cancel":
                if self.auth_kind != "session" or self.user_id is None:
                    self.reply(403, {"error": "请先用邮箱和密码登录"}); return
                cancel_account_deletion(db, self.user_id)
                db.commit()
                self.reply(200, dict(ok=True)); return
            self.reply(404, {"error": "接口不存在"})

        def fota_check(self):
            """ 远程升级检查：需要升级就 200 下发升级包，否则 300。

            返回的状态码是合宙 libfota2 对自建服务器的硬约定（>=300 表示无需升级），
            设备侧据此决定「重启安装」还是「什么都不做」。所有判定都记进 fota_events，便于审计。
            """
            query = parse_qs(urlsplit(self.path).query)
            imei = query.get("imei", [""])[0]
            version = query.get("version", [""])[0]
            firmware_name = query.get("firmware_name", [""])[0]
            # 模组型号：只接受安全字符。
            model = query.get("model", [""])[0]

            def record(result, served=None, device=None):
                try:
                    with connect(path) as db:
                        db.execute("INSERT INTO fota_events(imei,device_id,version,firmware_name,served,result,at) "
                                   "VALUES(?,?,?,?,?,?,?)",
                                   (imei or None, device, version or None, firmware_name or None,
                                    served, result, time.time()))
                        db.commit()
                except sqlite3.Error:
                    pass

            # 1) IMEI 必须是本平台登记过的设备：没登记的请求一律不给包（避免被当成公开下载站）。
            device = None
            if re.fullmatch(r"[0-9]{15}", imei or ""):
                try:
                    with connect(path) as db:
                        row = db.execute("SELECT id FROM device WHERE imei=?", (imei,)).fetchone()
                    if row:
                        device = int(row["id"])
                except sqlite3.Error:
                    device = None
            if device is None:
                record("unknown_imei")
                self.reply(FOTA_NO_UPGRADE, {"error": "设备未登记"})
                return
            # 2) 独立 token 部署时，IMEI 必须就是这把 token 对应那台设备；共享密钥部署按 IMEI 认设备（与心跳一致）。
            if not self.legacy_device_key and device != self.device_id:
                record("imei_mismatch", device=device)
                self.reply(403, {"error": "设备与密钥不匹配"})
                return
            # 2a) 新板（platform=air8000）用共享密钥：还要和心跳一样核对这台设备自己的 device_key
            #     （请求头 X-Device-Key），并拒绝已有专属 token 的设备。否则拿到共享密钥、知道 IMEI 的人
            #     就能下载别人的升级包。老板（不带 platform）的升级请求从不带 device_key，保持原样不动。
            if self.legacy_device_key and query.get("platform", [""])[0] == "air8000":
                with connect(path) as db:
                    owner_row = db.execute("SELECT token, device_key_hash FROM device WHERE id=?", (device,)).fetchone()
                dedicated = (owner_row["token"] or "") if owner_row else ""
                if dedicated and not hmac.compare_digest(dedicated, device_token or ""):
                    record("imei_mismatch", device=device)
                    self.reply(403, {"error": "这个 IMEI 属于另一台设备"})
                    return
                # 严格：这台设备必须已经绑定过 device_key（开机第一次心跳就会绑上），且请求头与之一致。
                # 不能沿用心跳的「没绑过就首绑 / 都为空就放行」，否则空头就能拿包。
                # （读完就关连接，再写审计记录，免得两个连接互相锁住。）
                bound = (owner_row["device_key_hash"] or "") if owner_row else ""
                presented = device_key_hash_of({"device_key": self.headers.get("X-Device-Key") or ""})
                if not bound or not presented or not hmac.compare_digest(bound, presented):
                    record("device_key_mismatch", device=device)
                    self.reply(403, {"error": "设备凭据不匹配"})
                    return
            if model and not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", model):
                record("bad_model", device=device)
                self.reply(FOTA_NO_UPGRADE, {"error": "型号无法识别"})
                return
            manifest = fota_manifest(firmware_dir, model, strict=FOTA_STRICT, imei=imei)
            if manifest is None:
                if model and model not in fota_models(firmware_dir):
                    record("model_rejected", device=device)
                    self.reply(FOTA_NO_UPGRADE, {"error": "型号未登记"})
                else:
                    record("no_package", device=device)
                    self.reply(FOTA_NO_UPGRADE, {"error": "暂无升级包"})
                return
            # 3) 型号/core 兼容：清单里写了 firmware_name 就必须完全一致（防止把别的模组/别的底包的脚本刷进来）。
            if manifest["firmware_name"] and manifest["firmware_name"] != firmware_name:
                record("firmware_mismatch", device=device)
                self.reply(FOTA_NO_UPGRADE, {"error": "固件型号不匹配"})
                return
            # 3a) 平台必须一致：新板（Air8000，请求带 platform=air8000）只拿标了同平台的包；
            #     旧板（Air780，不带 platform）只拿没标平台的包。防止两类底层互相刷错脚本。
            platform = query.get("platform", [""])[0]
            platform = platform if platform in FOTA_PLATFORMS else ""
            if manifest["platform"] != platform:
                record("platform_mismatch", device=device)
                self.reply(FOTA_NO_UPGRADE, {"error": "升级包平台不匹配"})
                return
            # 3b) 设备跑的是 DTMF 补丁底层（请求带 dtmf=1）时，只接受清单标了 "dtmf_core": true 的包，
            #     防止用原版底层打的升级包把 cc.sendDtmf 冲掉（按键再次失效）。
            #     这条只管旧板：新板（platform=air8000）原生带 cc.sendDtmf，已按平台匹配过，不受这条约束。
            if not platform and query.get("dtmf", [""])[0] == "1" and not manifest["dtmf_core"]:
                record("dtmf_core_required", device=device)
                self.reply(FOTA_NO_UPGRADE, {"error": "升级包不含 DTMF 补丁底层"})
                return
            # 4) 版本比较：只有设备版本更低才下发；同版本/更高版本一律 300。
            if not fota_newer(version, manifest["version"]):
                record("up_to_date", device=device)
                self.reply(FOTA_NO_UPGRADE, {"error": "已是最新版本", "version": manifest["version"]})
                return
            # 4b) 按设备发布的包必须由用户在 App 确认过：更新可能失败，不能让设备每天的自动检查自己装。
            if manifest["per_device"]:
                with connect(path) as db:
                    allowed = db.execute("SELECT update_allowed_until FROM device WHERE id=?", (device,)).fetchone()
                if not allowed or not allowed["update_allowed_until"] or allowed["update_allowed_until"] < time.time():
                    record("awaiting_user", device=device)
                    self.reply(FOTA_NO_UPGRADE, {"error": "等待用户确认更新"})
                    return
            # 4c) 只检查（probe=1，台架验证请求走 Wi‑Fi 用）：告诉设备有新版本，但不发升级包正文。
            if query.get("probe", [""])[0] == "1":
                record("probe_available", device=device)
                self.reply(FOTA_NO_UPGRADE, {"error": "只检查，不下发", "available": True,
                                             "version": manifest["version"]})
                return
            # 5) 下发二进制：libfota2 要求 200 且 body 就是升级包内容。
            record("served", served=manifest["version"], device=device)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(manifest["size"]))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Fota-Version", manifest["version"])
            self.end_headers()
            with open(manifest["path"], "rb") as package:
                while True:
                    chunk = package.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

        def privacy_page(self):
            """【R8-2】公开隐私政策页：不需要登录，也不读取任何用户数据。"""
            raw = PRIVACY_PAGE.replace("{{PRIVACY_EMAIL}}", SITE["privacy_email"]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(raw)

        def download_owner(self):
            """下载只给账号登录（或旧 App 密钥）用，设备 token 不行。"""
            if self.user_id is None or self.auth_kind not in ("session", "legacy"):
                self.reply(403, {"error": "请用账号的邮箱和密码登录"})
                return None
            return int(self.user_id)

        def downloads_manifest(self):
            owner = self.download_owner()
            if owner is None:
                return
            raw = download_manifest(owner).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def downloads_file(self):
            """发一个文件，支持 Range（断点续传）。路径必须正好是清单里的一项，防止越权读别的文件。"""
            owner = self.download_owner()
            if owner is None:
                return
            rel = unquote(urlsplit(self.path).path[len("/v1/downloads/files/"):])
            full = download_files(owner).get(rel)
            if not full:
                self.reply(404, {"error": "没有这个文件"}); return
            self.send_download(full)

        def range_start(self):
            """请求的起始字节（没带 Range 或格式不对 = 0）。"""
            match = re.match(r"bytes=(\d+)-(\d*)$", (self.headers.get("Range") or "").strip())
            return int(match.group(1)) if match else 0

        def range_length(self, size):
            """这次请求要发多少字节（和 send_download 的 Range 解析一致；越界按 0）。"""
            match = re.match(r"bytes=(\d+)-(\d*)$", (self.headers.get("Range") or "").strip())
            if not match:
                return size
            start = int(match.group(1))
            end = min(int(match.group(2)), size - 1) if match.group(2) else size - 1
            return max(end - start + 1, 0) if start < size else 0

        def send_download(self, full, filename=None):
            """发一个文件，支持 Range（断点续传）。filename 给了就让浏览器按这个名字存。返回实际发出的字节数。"""
            try:
                size = os.path.getsize(full)
                handle = open(full, "rb")
            except OSError:
                self.reply(404, {"error": "没有这个文件"}); return
            with handle:
                start, end, code = 0, size - 1, 200
                match = re.match(r"bytes=(\d+)-(\d*)$", (self.headers.get("Range") or "").strip())
                if match:
                    start = int(match.group(1))
                    end = min(int(match.group(2)), size - 1) if match.group(2) else size - 1
                    if start >= size or end < start:
                        self.send_response(416)
                        self.send_header("Content-Range", "bytes */%d" % size)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return 0
                    code = 206
                self.send_response(code)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                if filename:
                    plain = "".join(c if c.isascii() and (c.isalnum() or c in "._-") else "_" for c in filename)
                    self.send_header("Content-Disposition", "attachment; filename=\"%s\"; filename*=UTF-8''%s"
                                     % (plain, quote(filename)))
                if code == 206:
                    self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
                self.end_headers()
                handle.seek(start)
                left = sent = end - start + 1
                try:
                    while left > 0:
                        chunk = handle.read(min(left, 1 << 16))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
                return sent - left

        def relay_map_request(self):
            """中转程序每 20 秒来拿对照表，同时登记自己（账号登录，和 App 一样）。

            带登录 token：中转机算在这个账号名下，地址取 ?ip=（手动填的公网 IPv4）或来访 IP。
            不带 token：只认已登记过的中转机 IP（老版本中转程序），算在那台的账号名下。"""
            client = auth.client_ip(self.headers, "")
            query = parse_qs(urlsplit(self.path).query)
            if self.headers.get("Authorization"):
                if not self.authorized():
                    return
                if self.user_id is None:
                    self.reply(403, {"error": "请用账号的邮箱和密码登录"}); return
                owner = int(self.user_id)
                wanted = (query.get("ip") or [""])[0].strip()
                host = wanted or client
                if not public_ipv4(host):
                    self.reply(400, {"error": "拿不到这台中转机的公网 IPv4（%s）：请在中转程序里手动填写公网 IP" % (wanted or client)})
                    return
                if cloudflare_ip(host):
                    self.reply(400, {"error": "经过了 Cloudflare 代理（%s），主控拿不到中转机的真实 IP：服务器地址请用直连（灰云）域名，或手动填写公网 IP" % host})
                    return
            else:
                matches = [owner for owner, info in list(RELAYS.items()) if info["host"] == client]
                if not matches:
                    self.reply(404, {}); return
                owner, host = matches[0], client
            name = (query.get("name") or [""])[0].strip()
            version = (query.get("version") or [""])[0].strip()
            with connect(path) as db:
                if not name:
                    name = (relay_of(owner) or {}).get("name") or ""
                changed = relay_register(db, owner, host, name, version)
                result = relay_map(db, owner)
                db.commit()
            if changed:
                print("RELAY_UP owner=%d" % owner, flush=True)
                write_policy(path, voice_root, owner_id)
            result.update(interval=20, host=host, name=name)
            self.reply(200, result)

        def share_download(self):
            """临时分享链接（不用登录）：限时限次，见 download_share.py。打不开时给一行中文原因。"""
            token = urlsplit(self.path).path[len("/v1/share/"):]
            with connect(path) as db:
                row, reason = download_share.check(db, token)
                full = download_share.owner_file(DOWNLOADS, row["owner_id"], row["rel"]) if row else None
                if row and not full:
                    reason = "文件已不在下载区"
                # 续传（Range 不从 0 开始）不记次数，但总共发出的字节不能超过「次数 × 文件大小」，
                # 否则一直从第 1 字节开始请求就能无限下载。
                size = os.path.getsize(full) if full else 0
                if not reason and not download_share.within_budget(row, size, self.range_length(size)):
                    reason = "下载次数已用完"
                if not reason and self.range_start() == 0 and not download_share.count_download(db, row["id"]):
                    reason = "下载次数已用完"
                db.commit()
            if reason:
                raw = (reason + "\n").encode("utf-8")
                self.send_response(404 if reason == "链接无效" else 410)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return
            print("SHARE_DOWNLOAD id=%d start=%d" % (row["id"], self.range_start()), flush=True)
            sent = self.send_download(full, os.path.basename(row["rel"])) or 0
            with connect(path) as db:
                download_share.add_bytes(db, row["id"], sent)
                db.commit()

        def do_GET(self):
            if urlsplit(self.path).path == "/v1/privacy":
                self.privacy_page()
                return
            if urlsplit(self.path).path.startswith("/v1/share/"):
                self.share_download()
                return
            if urlsplit(self.path).path == "/v1/relay/map":
                self.relay_map_request()
                return
            if not self.authorized():
                return
            if urlsplit(self.path).path == "/v1/downloads/manifest":
                self.downloads_manifest()
                return
            if urlsplit(self.path).path.startswith("/v1/downloads/files/"):
                self.downloads_file()
                return
            if urlsplit(self.path).path == "/v1/fota/check":
                self.fota_check()
                return
            if self.path == "/v1/auth/me":
                if self.user_id is None:
                    self.reply(401, {"error": "未登录"}); return
                with connect(path) as db:
                    purge_at = deletion_purge_at(db, self.user_id)
                self.reply(200, dict(email=self.user_email, role=self.user_role, auth=self.auth_kind,
                                     deletion_purge_at=purge_at))
                return
            if self.path.startswith('/v1/recordings'):
                if not voice_root:
                    self.reply(503, {'error':'录音服务未配置'}); return
                if self.path == '/v1/recordings':
                    with connect(path) as db:
                        allowed = self.user_device_ids(db)
                    self.reply(200, voice_storage.listing(voice_root, allowed, owner_id=self.user_id)); return
                match = re.fullmatch(r'/v1/recordings/([0-9a-f]{32})/audio', self.path)
                if not match:
                    self.reply(404, {}); return
                if not self.owns_recording(match[1]):
                    self.reply(404, {}); return
                try:
                    audio = voice_storage.open_audio(voice_root, match[1])
                except FileNotFoundError:
                    self.reply(404, {}); return
                with audio:
                    self.send_response(200)
                    self.send_header('Content-Type','audio/wav')
                    self.send_header('Cache-Control','no-store')
                    self.send_header('Content-Length',str(os.fstat(audio.fileno()).st_size))
                    self.send_header('Content-Disposition','attachment; filename="'+match[1]+'.wav"')
                    self.end_headers()
                    while True:
                        chunk=audio.read(65536)
                        if not chunk: break
                        self.wfile.write(chunk)
                return
            with connect(path) as db:
                expire(db)
                db.commit()
                if self.path.startswith("/v1/sync"):
                    try:
                        query = urlsplit(self.path)
                        if query.path != "/v1/sync":
                            self.reply(404, {}); return
                        after = int(parse_qs(query.query).get("after", ["0"])[0])
                        # 新版 App 带 deleted=1：回收站进出也同步（带 deleted_at）；老版本只看没删的。
                        with_deleted = parse_qs(query.query).get("deleted", [""])[0] == "1"
                        if after < 0: raise ValueError()
                    except ValueError:
                        self.reply(400, {"error": "游标无效"}); return
                    # 管理员看所有账户的短信（用户 2026-12-01 定；未认领设备的无主短信仍不给管理员）；普通账号只看自己的。
                    is_admin = self.user_role == "admin"
                    rows = db.execute("SELECT c.seq,c.id FROM changes c JOIN messages m ON m.id=c.id "
                                      "WHERE (m.owner_id=? OR (? AND m.owner_id IS NOT NULL)) AND c.seq>? ORDER BY c.seq LIMIT 200",
                                      (self.user_id, int(is_admin), after)).fetchall()
                    items = []
                    for r in rows:
                        found = db.execute("SELECT * FROM messages WHERE id=? AND (owner_id=? OR (? AND owner_id IS NOT NULL))",
                                           (r["id"], self.user_id, int(is_admin))).fetchone()
                        if not found:
                            continue
                        item = dict(found)
                        if item.get("deleted_at") is not None and not with_deleted:
                            continue
                        if item.get("deleted_at") is None:
                            item.pop("deleted_at", None)
                        items.append(item)
                    self.reply(200, dict(items=items, cursor=rows[-1]["seq"] if rows else after, more=len(rows)==200))
                elif self.path == "/v1/status":
                    # 状态只看当前账号名下的设备；任意一台在线即算在线。
                    seen = db.execute("SELECT seen, sim_mcc FROM device WHERE owner_id=? ORDER BY id LIMIT 1",
                                      (self.user_id,)).fetchone()
                    online = bool(db.execute("SELECT 1 FROM device WHERE owner_id=? AND seen>?",
                                             (self.user_id, time.time() - 90)).fetchone())
                    prefs = self.user_preferences(db)
                    transcribe_on = bool(prefs.get("transcribe"))
                    self.reply(200, dict(mode="sms_gateway", device_connected=online,
                                        sms_enabled=bool(device_token), calls_enabled=bool(voice_account), transcription_enabled=transcribe_on,
                                        sim_mcc=(seen["sim_mcc"] if seen else None),
                                        devices=list_devices(db, owner_id=self.user_id)))
                elif urlsplit(self.path).path == "/v1/calls/state":
                    # 【2026-11-16】推送唤醒的手机还在响铃、却没收到 SIP 来电时，App 每 2 秒问一次这通电话的状态：
                    # 别的设备接了或对方挂了就立刻收起系统来电界面（取消类 VoIP 推送已停用，见 test_push）。
                    ident = parse_qs(urlsplit(self.path).query).get("id", [""])[0]
                    if not re.fullmatch(r"[A-Za-z0-9:_-]{1,120}", ident):
                        self.reply(400, {"error": "事件 id 无效"}); return
                    row = db.execute("SELECT state FROM calls WHERE id=? AND owner_id=?",
                                     (ident, self.user_id)).fetchone()
                    self.reply(200, dict(state=row["state"] if row else None))
                elif self.path.startswith("/v1/calls"):
                    try:
                        query = urlsplit(self.path)
                        if query.path != "/v1/calls":
                            self.reply(404, {}); return
                        after = int(parse_qs(query.query).get("after", ["0"])[0])
                        if after < 0: raise ValueError()
                    except ValueError:
                        self.reply(400, {"error": "游标无效"}); return
                    rows = db.execute("SELECT cc.seq,cc.id,cc.state,cc.at FROM call_changes cc "
                                      "JOIN calls c ON c.id=cc.id WHERE c.owner_id=? AND cc.seq>? "
                                      "ORDER BY cc.seq LIMIT 200", (self.user_id, after)).fetchall()
                    items = []
                    for row in rows:
                        call = db.execute("SELECT number,direction,source_time,state,created_at,device_id,quiet "
                                          "FROM calls WHERE id=? AND owner_id=?", (row["id"], self.user_id)).fetchone()
                        if call is None: continue
                        # 每条通话事件带上 device_id，App 端按设备过滤（旧的字段全部保留）。
                        items.append(dict(id=row["id"], number=call["number"], direction=call["direction"],
                                          state=row["state"] or call["state"], source_time=call["source_time"],
                                          created_at=row["at"] or call["created_at"], device_id=call["device_id"],
                                          quiet=call["quiet"]))
                    self.reply(200, dict(items=items, cursor=rows[-1]["seq"] if rows else after, more=len(rows)==200))
                elif urlsplit(self.path).path == "/v1/deletions":
                    try:
                        after = int(parse_qs(urlsplit(self.path).query).get("after", ["0"])[0])
                        if after < 0: raise ValueError()
                    except ValueError:
                        self.reply(400, {"error": "游标无效"}); return
                    items, cursor, more, reset = device_admin.deletions_since(db, self.user_id, after)
                    self.reply(200, dict(items=items, cursor=cursor, more=more, reset=reset))
                elif self.path == "/v1/transfers":
                    self.reply(200, device_admin.transfers_for(db, self.user_id))
                elif urlsplit(self.path).path.startswith("/v1/admin/"):
                    if not self.require_admin(): return
                    route = urlsplit(self.path).path
                    query = parse_qs(urlsplit(self.path).query)
                    if route == "/v1/admin/devices":
                        self.reply(200, dict(items=device_admin.admin_devices(db))); return
                    if route == "/v1/admin/trash":
                        self.reply(200, dict(items=device_admin.admin_trash(db))); return
                    content = re.fullmatch(r"/v1/admin/devices/([0-9]{1,9})/(messages|calls|recordings)", route)
                    if not content:
                        self.reply(404, {}); return
                    target, kind = int(content[1]), content[2]
                    if not db.execute("SELECT 1 FROM device WHERE id=?", (target,)).fetchone():
                        self.reply(404, {"error": "设备不存在"}); return
                    before = query.get("before", [None])[0]
                    if before is not None and not re.fullmatch(r"[0-9T:.+\-Z]{10,40}", before):
                        self.reply(400, {"error": "游标无效"}); return
                    # 查看别人的内容要留痕（只在打开某台设备的内容时记，列表刷新不记）。
                    if before is None:
                        device_admin.audit(db, self.user_id, "admin_view_%s:%s" % (kind, target))
                        db.commit()
                    if kind == "messages":
                        items = device_admin.admin_messages(db, target, before)
                    elif kind == "calls":
                        items = device_admin.admin_calls(db, target, before)
                    else:
                        emails = {r[0]: r[1] for r in db.execute("SELECT id, email FROM users")}
                        items = [dict(id=r["id"], number=r["number"], direction=r["direction"],
                                      created_at=r["created_at"], duration=r["duration"],
                                      owner_email=emails.get(r["owner_id"], ""))
                                 for r in (voice_storage.device_recordings(voice_root, target) if voice_root else [])]
                    self.reply(200, dict(items=items))
                elif self.path == "/v1/voice/account":
                    self.voice_account(db)
                elif self.path == "/v1/voice/nodes":
                    self.reply(200, dict(items=voice_nodes(), api_host=SITE["api_host"]))
                elif self.path == "/v1/messages":
                    rows = db.execute("SELECT * FROM messages WHERE (owner_id=? OR (? AND owner_id IS NOT NULL)) AND deleted_at IS NULL "
                                      "ORDER BY created_at DESC LIMIT 200",
                                      (self.user_id, int(self.user_role == "admin")))
                    self.reply(200, [{k: v for k, v in dict(row).items() if k != "deleted_at"} for row in rows])
                elif self.path == "/v1/messages/trash":
                    # 短信回收站：删除时间新的在前；30 天后自动彻底删除。
                    self.reply(200, dict(items=message_trash.list_trash(db, self.user_id),
                                         keep_days=message_trash.KEEP_SECONDS // 86400))
                elif self.path == "/v1/settings":
                    self.reply(200, self.user_preferences(db))
                elif self.path == "/v1/telegram":
                    self.telegram_state(db)
                elif self.path == "/v1/notify/channels":
                    self.notify_channels_state()
                elif self.path == "/v1/devices":
                    # 设备清单：设备台数少，直接全量返回（不做游标）。
                    # 不含 token —— 凭据只在创建时回一次（见 POST /v1/devices）。
                    # 管理员看全部设备（含已分配给其他账号的板子）；普通账号只看自己名下的，互不可见。
                    self.reply(200, dict(items=list_devices(
                        db, owner_id=None if self.user_role == "admin" else self.user_id)))
                elif re.fullmatch(r"/v1/devices/([0-9]{1,9})/logs(\?.*)?", self.path):
                    # 诊断日志：新的在前；?before=<id> 翻页，?level=W 只看警告和错误。
                    target = int(urlsplit(self.path).path.split("/")[3])
                    if not self.owns_device(db, target):
                        self.reply(404, {"error": "设备不存在"}); return
                    query = parse_qs(urlsplit(self.path).query)
                    before = query.get("before", [""])[0]
                    level = query.get("level", [""])[0]
                    result = device_log.query(db, target, before=int(before) if before.isdigit() else None,
                                              level=level if level == "W" else None)
                    row = db.execute("SELECT log_until FROM device WHERE id=?", (target,)).fetchone()
                    result["log_until"] = device_log.state_of(row)
                    self.reply(200, result)
                elif re.fullmatch(r"/v1/devices/([0-9]{1,9})/network", self.path):
                    # 上网方式：当前线路、三条线状态、卡的 4G、命令进度、扫描结果。
                    target = int(self.path.split("/")[3])
                    if not self.owns_device(db, target):
                        self.reply(404, {"error": "设备不存在"}); return
                    info = net_mode.api_get(db, target)
                    db.commit()
                    self.reply(200, info)
                elif self.path.startswith("/v1/devices/"):
                    # 某台网关的设置：返回「覆盖项」与「有效设置」两份 ——
                    # App 按 overrides 知道哪些是被这台单独覆盖的，按 effective 显示当前值。
                    quiet_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/quiet", self.path)
                    if quiet_match:
                        target = int(quiet_match[1])
                        if not self.owns_device(db, target):
                            self.reply(404, {"error": "设备不存在"}); return
                        self.reply(200, quiet_status(db, voice_root, target))
                        return
                    match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/settings", self.path)
                    if not match:
                        self.reply(404, {"error": "接口不存在"}); return
                    if not voice_root:
                        self.reply(503, {"error": "语音服务未配置"}); return
                    target = int(match[1])
                    # 只允许查自己名下的设备（管理员可只读查看；别人的一律 404，不泄露存在性）。
                    if not self.owns_device(db, target):
                        self.reply(404, {"error": "设备不存在"}); return
                    self.reply(200, dict(overrides=voice_storage.device_settings(voice_root, target),
                                         effective=voice_storage.settings_for(voice_root, target)))
                elif self.path == "/v1/contacts":
                    rows = db.execute("SELECT number,name,updated_at FROM contacts WHERE owner_id=? ORDER BY name,number",
                                      (self.user_id,)).fetchall()
                    self.reply(200, dict(items=[dict(row) for row in rows]))
                else:
                    self.reply(404, {"error": "接口不存在"})

        def do_POST(self):
            if not self.authorized():
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 16384:
                    raise ValueError("请求长度无效")
                raw_body = self.rfile.read(size)
                try:
                    data = json.loads(raw_body)
                except UnicodeDecodeError:
                    # 设备上报的正文偶尔不是合法 UTF-8（残断的多字节序列）。
                    # 宽松解码兜底，避免整段请求被判无效而拒收。
                    data = json.loads(raw_body.decode("utf-8", "replace"))
                if not isinstance(data, dict):
                    raise ValueError("请求必须是对象")
                with connect(path) as db:
                    db.execute("BEGIN IMMEDIATE")
                    expire(db)
                    if self.path.startswith("/v1/auth/"):
                        self.auth_request(db, data)
                        return
                    if self.path == "/v1/push/register":
                        # App 把系统推送 token 交给服务器。
                        # 同一个 token 换账号登录时直接改归属（一台手机同时只属于一个账号）。
                        # kind=alert（普通通知）/ voip（来电唤醒）。
                        device_token_value = data.get("token")
                        if not isinstance(device_token_value, str) \
                                or not apns.TOKEN_RE.fullmatch(device_token_value.lower()):
                            raise ValueError("推送 token 无效")
                        device_token_value = device_token_value.lower()
                        kind = data.get("kind", "alert")
                        if kind not in ("alert", "voip"):
                            raise ValueError("推送类型无效")
                        name = data.get("name") if isinstance(data.get("name"), str) else ""
                        cancel_voip = 1 if kind == "voip" and data.get("cancel_voip") is True else 0
                        now = time.time()
                        db.execute("INSERT INTO push_tokens(token,user_id,name,kind,cancel_voip,created_at,updated_at) "
                                   "VALUES(?,?,?,?,?,?,?) ON CONFLICT(token) DO UPDATE SET "
                                   "user_id=excluded.user_id, name=excluded.name, kind=excluded.kind, "
                                   "cancel_voip=excluded.cancel_voip, "
                                   "updated_at=excluded.updated_at",
                                   (device_token_value, self.user_id, name[:60], kind, cancel_voip, now, now))
                        db.commit()
                        write_policy(path, voice_root, owner_id)
                        self.reply(200, dict(ok=True)); return
                    if self.path == "/v1/push/unregister":
                        # 退出登录时删掉这台手机的 token（只删自己账号名下的）。
                        device_token_value = data.get("token")
                        if isinstance(device_token_value, str) \
                                and apns.TOKEN_RE.fullmatch(device_token_value.lower()):
                            db.execute("DELETE FROM push_tokens WHERE token=? AND user_id=?",
                                       (device_token_value.lower(), self.user_id))
                            db.commit()
                        # 解绑同样要刷新策略：旧 token 从策略里消失，转写发送器不再用它。
                        write_policy(path, voice_root, owner_id)
                        self.reply(200, dict(ok=True)); return
                    if self.path.startswith("/v1/device/"):
                        self.device_request(db, data)
                        return
                    transfer_action = re.fullmatch(r"/v1/transfers/([0-9a-f]{24})/(accept|decline|cancel)", self.path)
                    if transfer_action:
                        row = device_admin.transfer_row(db, transfer_action[1])
                        action = transfer_action[2]
                        if not row or (action in ("accept", "decline") and int(row["to_user"]) != int(self.user_id)) \
                                or (action == "cancel" and int(row["from_owner"]) != int(self.user_id)):
                            self.reply(404, {"error": "转让不存在或已过期"}); return
                        if action != "accept":
                            device_admin.transfer_finish(db, row["id"], "declined" if action == "decline" else "cancelled",
                                                         self.user_id)
                            db.commit()
                            self.reply(200, dict(ok=True)); return
                        still = db.execute("SELECT 1 FROM device WHERE id=? AND owner_id=? AND claimed=1",
                                           (row["device_id"], row["from_owner"])).fetchone()
                        if not still:
                            device_admin.transfer_finish(db, row["id"], "cancelled", self.user_id)
                            db.commit()
                            self.reply(409, {"error": "对方已经不再拥有这台设备，转让作废"}); return
                        reason = device_admin.busy_reason(db, row["device_id"])
                        if reason:
                            self.reply(409, {"error": reason}); return
                        if self.device_quota_full(db):
                            self.reply(409, {"error": "每个账户最多 100 台 SIM 设备"}); return
                        if not device_admin.transfer_accept(db, row):
                            db.rollback()
                            self.reply(409, {"error": "对方已经不再拥有这台设备，转让作废"}); return
                        # 换机主：上一任手里的网关 SIP 密码、静音状态、待执行指令一律作废。
                        rotate_gateway_secret(db, row["device_id"])
                        reset_device_runtime(db, row["device_id"])
                        db.commit()
                        if LINK_HUB:
                            LINK_HUB.ring(row["device_id"])   # 让板子立刻 poll，拿新的 SIP 密码
                        # 新机主用自己的默认接听设置，不继承旧机主给这台设的（待办已随转让提交，失败后台重试）；
                        # 不管清理成不成，策略和 Asterisk 都要按新机主重写。
                        self.settle_old_settings(db, row["device_id"])
                        write_policy(path, voice_root, owner_id)
                        write_asterisk(path)
                        self.reply(200, dict(ok=True, device_id=row["device_id"])); return
                    admin_post = re.fullmatch(r"/v1/admin/(devices/([0-9]{1,9})/(reclaim|delete)|trash/([0-9a-f]{32})/(restore|purge))",
                                              self.path)
                    if admin_post:
                        if not self.require_admin(): return
                        if admin_post[2]:
                            target = int(admin_post[2])
                            if not db.execute("SELECT 1 FROM device WHERE id=?", (target,)).fetchone():
                                self.reply(404, {"error": "设备不存在"}); return
                            reason = device_admin.busy_reason(db, target)
                            if reason:
                                self.reply(409, {"error": reason}); return
                            result = device_admin.release_device(db, target, self.user_id, "unbind", by_admin=True)
                            result["device_id"] = target
                            # 只清运行状态；SIP 密码等下一次被认领时再轮换（避免板子先拿旧密码 401 被 fail2ban）。
                            reset_device_runtime(db, target)
                            if admin_post[3] == "delete":
                                # 彻底删除 = 收回 + 删掉设备记录；和收回同一事务，finish_release 再清设置、重写策略和 Asterisk。
                                error = device_admin.delete_device(db, target, self.user_id)
                                if error:
                                    db.rollback(); self.reply(409, {"error": error}); return
                            self.finish_release(db, result)
                            self.reply(200, dict(ok=True)); return
                        trash_id, action = admin_post[4], admin_post[5]
                        if action == "restore":
                            row, error = device_admin.restorable(db, trash_id)
                            if not row:
                                self.reply(409, {"error": error}); return
                            db.commit()
                            token = claim_trash_op(path, voice_root, trash_id, "restore")
                            if not token:
                                busy_op = device_admin.op_of(db, trash_id)
                                self.reply(409, {"error": "这一项正在永久删除，不能恢复" if busy_op == "purge"
                                                 else "这一项正在恢复，请稍后再看"}); return
                            # 先补完没搬的录音、再逐段恢复语音库（每段前核对执行权），最后核对执行权、恢复主库并提交：
                            # 中途失败释放执行编号、返回 500，重试同一个恢复就能补完。
                            try:
                                keep_going = op_keeper(path, trash_id, token)
                                move_trash_recordings(path, voice_root, trash_id, token)
                                if voice_root:
                                    voice_storage.restore_trash(voice_root, trash_id, keep_going, token=token)
                                if not device_admin.holds_op(db, trash_id, token):
                                    raise RuntimeError("lost trash operation")
                                ok, error = device_admin.restore_trash(db, trash_id, self.user_id)
                                if not ok:
                                    db.rollback()
                                    device_admin.release_op(db, trash_id, token)
                                    self.reply(409, {"error": error}); return
                                db.commit()
                            except Exception as error:
                                print("trash restore failed: %s" % type(error).__name__)
                                db.rollback()
                                device_admin.release_op(db, trash_id, token)
                                self.reply(500, {"error": "恢复没有完成，请重试"}); return
                            self.reply(200, dict(ok=True)); return
                        if not db.execute("SELECT 1 FROM trash WHERE id=?", (trash_id,)).fetchone():
                            self.reply(404, {"error": "回收站里没有这一项"}); return
                        db.commit()
                        token = claim_trash_op(path, voice_root, trash_id, "purge")
                        if not token:
                            busy_op = device_admin.op_of(db, trash_id)
                            self.reply(409, {"error": "这一项正在恢复，不能永久删除" if busy_op == "restore"
                                             else "这一项正在永久删除，请稍后再看"}); return
                        try:
                            purge_trash_everywhere(path, voice_root, trash_id, token, self.user_id)
                        except Exception as error:
                            print("trash purge failed: %s" % type(error).__name__)
                            with connect(path) as release_db:
                                device_admin.release_op(release_db, trash_id, token)
                            self.reply(500, {"error": "永久删除没有完成，请重试"}); return
                        self.reply(200, dict(ok=True)); return
                    if self.path == "/v1/messages/delete":
                        # 删除短信 → 进回收站（30 天内可恢复）。三种写法：
                        #   {ids:[...]} 多选的几条；{conversations:[{number, device_id?}]} 多选的几段会话；
                        #   {number, device_id?} 老版 App 删一段会话（有正在发送的就整段不删，回 409，和以前一样）。
                        owns = lambda device: self.owns_device(db, device)
                        try:
                            if "ids" in data or "conversations" in data:
                                rows = message_trash.rows_for(db, self.user_id, ids=data.get("ids") if "ids" in data else None,
                                                              conversations=data.get("conversations") if "conversations" in data else None,
                                                              owns_device=owns)
                            else:
                                conversation = {"number": data.get("number")}
                                if data.get("device_id") is not None:
                                    conversation["device_id"] = data.get("device_id")
                                rows = message_trash.rows_for(db, self.user_id, conversations=[conversation], owns_device=owns)
                                if any(row["status"] in message_trash.IN_FLIGHT for row in rows):
                                    self.reply(409, {"error": "有短信正在发送，稍后再删"}); return
                        except LookupError:
                            self.reply(404, {"error": "设备不存在"}); return
                        deleted, skipped = message_trash.move_to_trash(db, self.user_id, rows)
                        db.commit()
                        self.reply(200, dict(ok=True, deleted=deleted, skipped=skipped))
                        return
                    if self.path in ("/v1/messages/restore", "/v1/messages/purge"):
                        # 回收站：恢复 {ids}；彻底删除 {ids} 或 {all:true}。
                        if self.path.endswith("restore"):
                            count = message_trash.restore(db, self.user_id, data.get("ids"))
                        else:
                            everything = data.get("all") is True
                            count = message_trash.purge(db, self.user_id, ids=None if everything else data.get("ids"),
                                                        everything=everything)
                        db.commit()
                        self.reply(200, dict(ok=True, count=count))
                        return
                    if self.path == "/v1/calls/delete":
                        # 删除一条已结束的通话记录；找不到也返回成功，重试是幂等的。
                        ident = data.get("id")
                        if not isinstance(ident, str) or not ident or len(ident) > 200:
                            raise ValueError("记录编号无效")
                        row = db.execute("SELECT state FROM calls WHERE id=? AND owner_id=?",
                                         (ident, self.user_id)).fetchone()
                        if row and row["state"] in ("ringing", "answered"):
                            self.reply(409, {"error": "通话进行中，结束后再删"}); return
                        _delete_rows(db, "call_changes", "id", [ident])
                        db.execute("DELETE FROM calls WHERE id=? AND owner_id=?", (ident, self.user_id))
                        db.commit()
                        self.reply(200, dict(ok=True, deleted=1 if row else 0))
                        return
                    retry = re.fullmatch(r'/v1/recordings/([0-9a-f]{32})/retry', self.path)
                    if retry:
                        if not voice_root:
                            self.reply(503, {}); return
                        if not self.owns_recording(retry[1]):
                            self.reply(404, {}); return
                        transcription.retry(voice_root,retry[1])
                        self.reply(200,dict(ok=True)); return
                    match = re.fullmatch(r'/v1/recordings/([0-9a-f]{32})/delete', self.path)
                    if match:
                        if not voice_root:
                            self.reply(503, {}); return
                        if not self.owns_recording(match[1]):
                            self.reply(404, {}); return
                        voice_storage.delete(voice_root,match[1])
                        self.reply(200,dict(ok=True)); return
                    if self.path == "/v1/messages":
                        number, body = data.get("number"), data.get("body")
                        if not isinstance(body, str) or not body.strip() or len(body.encode()) > 1500:
                            raise ValueError("短信不能为空或超过1500字节")
                        # App 可以指定「用哪台设备发」；不带则默认设备 1（旧 App 行为不变）。
                        device_id = data.get("device_id", 1)
                        # 管理员可以用任何一张卡发短信（用户 2026-12-02 定）；普通账号只能用自己名下的。
                        if isinstance(device_id, bool) or not isinstance(device_id, int) or device_id < 1 \
                                or not self.owns_device(db, device_id):
                            raise ValueError("指定的设备不存在")
                        # 短信归属跟设备机主走：设备领待发短信时要求 owner 与设备当前机主一致（防串号），
                        # 管理员用别人的卡发的短信记在机主名下（管理员能看到所有账户的短信，不影响显示）。
                        dev_owner = db.execute("SELECT owner_id FROM device WHERE id=?", (device_id,)).fetchone()[0]
                        msg_owner = dev_owner if dev_owner is not None else self.user_id
                        number = normalize_sms_number(number, device_mcc(db, device_id))
                        if not number:
                            raise ValueError("请输入包含国家代码的号码，例如 +1…")
                        # Client UUID makes retrying the HTTP request idempotent.
                        request_id = str(uuid.UUID(data.get("id", "")))
                        old = db.execute("SELECT * FROM messages WHERE id=? AND owner_id IN (?,?)",
                                         (request_id, self.user_id, msg_owner)).fetchone()
                        if old:
                            if old["direction"] != "outbound" or old["number"] != number or old["body"] != body \
                                    or old["device_id"] != device_id:
                                self.reply(409, {"error": "请求编号已被其他内容使用"})
                                return
                            self.reply(200, dict(old))
                            return
                        item = dict(id=request_id, number=number, body=body,
                                    direction="outbound", status="queued" if device_token else "awaiting_device_integration",
                                    created_at=datetime.now(timezone.utc).isoformat(), device_id=device_id,
                                    owner_id=msg_owner)
                        # 计划关机期间发的：保留到开机后 10 分钟（最多 7 天），不再 10 分钟就静默过期。
                        item["expires_at"] = message_expiry(voice_root, device_id) if device_token else None
                        db.execute("INSERT INTO messages(id,number,body,direction,status,created_at,device_id,owner_id,expires_at) "
                                   "VALUES(:id,:number,:body,:direction,:status,:created_at,:device_id,:owner_id,:expires_at)", item)
                        db.commit()
                        self.reply(201, item)
                    elif self.path == "/v1/telegram":
                        self.telegram_save(db, data)
                    elif self.path == "/v1/telegram/token":
                        self.telegram_token(db)
                    elif self.path == "/v1/telegram/test":
                        self.telegram_test()
                    elif self.path.startswith("/v1/notify/channels/"):
                        self.notify_channel_action(data)
                    elif self.path == "/v1/settings":
                        if set(data) != set(DEFAULTS):
                            raise ValueError("设置字段不完整")
                        if data["answer_mode"] not in ("off", "immediate", "after_delay") or data["recording"] not in ("off", "automatic", "all"):
                            raise ValueError("设置选项无效")
                        if data["transcribe_language"] not in ("auto", "zh", "en") or data["transcribe_language_used"] not in ("", "zh", "en"):
                            raise ValueError("识别语言无效")
                        for key in ("transcribe", "translate", "notify_app", "notify_telegram"):
                            if type(data[key]) is not bool:
                                raise ValueError("开关值无效")
                        # 0 = 永久保留（清理任务会跳过），30/180 等 = 天数。
                        # answer_delay 上限同 valid_device_settings：20（设备 25 秒响铃超时）。
                        for key, low, high in (("answer_delay", 5, 20), ("retention_days", 0, 365)):
                            if type(data[key]) is not int or not low <= data[key] <= high:
                                raise ValueError("设置超出范围")
                        if voice_root and self.user_role == "admin":
                            # 语音全局设置暂时仍只有管理员能改；
                            # 其他账号的设置写入 user_preferences，等第 2 期按账号/设备生效。
                            voice_storage.save_settings(voice_root,data)
                        db.execute("INSERT INTO user_preferences(owner_id,data) VALUES(?,?) "
                                   "ON CONFLICT(owner_id) DO UPDATE SET data=excluded.data",
                                   (self.user_id, json.dumps(data)))
                        db.commit()
                        write_policy(path, voice_root, owner_id)
                        self.reply(200, data)
                    elif self.path == "/v1/contacts":
                        # 通讯录 upsert / 删除：name 为空即删除该号码。
                        number = data.get("number")
                        contact_name = data.get("name")
                        if not isinstance(number, str) or not number.strip() or len(number.strip()) > 32:
                            raise ValueError("号码无效")
                        if not isinstance(contact_name, str) or len(contact_name.strip()) > 40:
                            raise ValueError("备注名无效")
                        number = number.strip(); contact_name = contact_name.strip()
                        if not contact_name:
                            db.execute("DELETE FROM contacts WHERE owner_id=? AND number=?", (self.user_id, number))
                        else:
                            db.execute("INSERT INTO contacts(owner_id,number,name,updated_at) VALUES(?,?,?,?) "
                                       "ON CONFLICT(owner_id,number) DO UPDATE SET name=excluded.name, updated_at=excluded.updated_at",
                                       (self.user_id, number, contact_name, datetime.now(timezone.utc).isoformat()))
                        db.commit()
                        self.reply(200, dict(ok=True))
                    elif self.path == "/v1/devices/bind_token":
                        # 像萤石云那样配网：App 先拿一张一次性绑定凭证，连上板子热点后连同 Wi‑Fi 一起交给板子；
                        # 板子联网后在心跳里带上它，主控就把它绑到这个账户（见 device/poll）。
                        # 只存哈希；同一账户同一 IMEI 只留最新一张。
                        bind_imei = data.get("imei")
                        if not isinstance(bind_imei, str) or not re.fullmatch(r"[0-9]{15}", bind_imei):
                            self.reply(400, {"error": "IMEI 必须是 15 位数字"}); return
                        if self.user_id is None:
                            self.reply(403, {"error": "forbidden"}); return
                        owned = db.execute("SELECT owner_id FROM device WHERE imei=?", (bind_imei,)).fetchone()
                        if owned and owned["owner_id"] not in (None, self.user_id):
                            # 别人的设备：和认领一样不泄露，凭证照发但永远绑不上。
                            pass
                        elif not (owned and owned["owner_id"] == self.user_id) and self.device_quota_full(db):
                            self.reply(409, {"error": "每个账户最多 100 台 SIM 设备"}); return
                        now = time.time()
                        db.execute("DELETE FROM bind_token WHERE created_at < ?", (now - BIND_TOKEN_TTL,))
                        db.execute("DELETE FROM bind_token WHERE owner_id=? AND imei=?", (self.user_id, bind_imei))
                        bind_token = secrets.token_urlsafe(24)
                        db.execute("INSERT INTO bind_token(token_hash, owner_id, imei, created_at) VALUES(?,?,?,?)",
                                   (hashlib.sha256(bind_token.encode()).hexdigest(), self.user_id, bind_imei, now))
                        db.commit()
                        self.reply(200, dict(token=bind_token, expires_in=BIND_TOKEN_TTL))
                    elif self.path == "/v1/devices/claim":
                        # 用「IMEI + 该设备上的手机号」认领一台设备：
                        # 校验通过（该 IMEI 近期上报过、且它上报的号码与输入一致）即绑定到本账户。
                        # 一个设备（IMEI）只能绑一个账户 —— 由 device 表上 imei 的唯一索引保证。
                        claim_imei = data.get("imei")
                        claim_number = data.get("number")
                        if not isinstance(claim_imei, str) or not re.fullmatch(r"[0-9]{15}", claim_imei):
                            self.reply(400, {"error": "IMEI 必须是 15 位数字"}); return
                        # 手机号选填：没插卡的 Wi‑Fi 板、读不出本机号码的卡都报不上号码。
                        # 填了就必须和设备上报的一致；不填就不比对（老 App 总会填，行为不变）。
                        if claim_number is None or claim_number == "":
                            claim_number = None
                        elif not isinstance(claim_number, str) or not re.fullmatch(r"\+[0-9]{6,15}", claim_number):
                            self.reply(400, {"error": "请填写带 + 国家码的手机号"}); return
                        row = db.execute("SELECT * FROM device WHERE imei=?", (claim_imei,)).fetchone()
                        if not row:
                            self.reply(404, {"error": "没有找到这台设备：请确认它已开机并连上服务器（要能上报 IMEI）"}); return
                        # 机主再次添加自己已绑定的设备：清掉它的独立凭据（板子清除 KV 后换了新 key，
                        # 心跳被 403、也就不会更新在线时间），下一次心跳带新 key 自动绑上。不要求在线、不比对号码。
                        if row["claimed"] and row["owner_id"] == self.user_id:
                            clear_claim_failures(self.user_id)
                            if row["device_key_hash"]:
                                db.execute("UPDATE device SET device_key_hash=NULL WHERE id=?", (row["id"],))
                                db.commit()
                            self.reply(200, dict(id=row["id"], name=row["name"] or "", imei=row["imei"], own=row["own"],
                                                 capabilities=capabilities_of(row["capabilities"]),
                                                 sip_endpoint=row["sip_endpoint"], dial_prefix=row["dial_prefix"] or "",
                                                 online=bool(row["seen"] and time.time() - row["seen"] < 90),
                                                 rekeyed=bool(row["device_key_hash"])))
                            return
                        if claim_number is not None:
                            if not row["own"]:
                                self.reply(404, {"error": "这台设备还没上报手机号，手机号可以先不填"}); return
                            if row["own"] != claim_number:
                                self.reply(404, {"error": "IMEI 与手机号不匹配，请核对"}); return
                        if not row["seen"] or time.time() - row["seen"] > 1800:
                            self.reply(404, {"error": "这台设备超过 30 分钟没上报，请确认它已开机联网"}); return
                        # 只能认领「自己的」或「还没有归属」的设备；
                        # 别人的设备一律当作不存在，不泄露 IMEI 是否已登记。
                        if row["owner_id"] not in (None, self.user_id):
                            self.reply(404, {"error": "没有找到这台设备：请确认它已开机并连上服务器（要能上报 IMEI）"}); return
                        # 认领一台新设备也占配额（已属于自己的重复认领不算新增）。
                        if row["owner_id"] != self.user_id and self.device_quota_full(db):
                            self.reply(409, {"error": "每个账户最多 100 台 SIM 设备"}); return
                        # 未认领设备必须再提供 6 位一次性认领码（串口日志里看到的）。
                        # 已认领的老设备（claimed=1）跳过这段，行为完全不变。
                        # 占位行（设备 1 还没被认领）同样必须提供。
                        # 验证码二选一：IMEI 后 4 位（贴纸/模组标签上就有，小范围使用，按约定只做确认），
                        # 或串口日志里的 6 位一次性认领码（老 App 用的方式，保留兼容）。
                        # 两种都要求设备 30 分钟内在线、且无主（上面已查）。
                        if not row["claimed"]:
                            code = data.get("code")
                            if not isinstance(code, str) or not re.fullmatch(r"[0-9]{4}|[0-9]{6}", code):
                                self.reply(400, {"error": "请输入验证码（IMEI 后 4 位）"}); return
                            if claim_blocked(self.user_id):
                                self.reply(429, {"error": "验证码错太多次，请 30 分钟后再试"}); return
                            if len(code) == 4:
                                if not hmac.compare_digest(claim_imei[-4:], code):
                                    note_claim_failure(self.user_id)
                                    self.reply(404, {"error": "IMEI 与验证码不匹配，请核对"}); return
                            else:
                                stored, stored_at = row["claim_code"], row["claim_code_at"]
                                if not stored or not stored_at or time.time() - stored_at > 1800:
                                    self.reply(404, {"error": "认领码已过期，请等下一次心跳后重试"}); return
                                if not hmac.compare_digest(stored, code):
                                    note_claim_failure(self.user_id)
                                    self.reply(404, {"error": "IMEI、手机号或认领码不匹配，请核对"}); return
                        name = bind_device_to_owner(db, row["id"], self.user_id)
                        clear_claim_failures(self.user_id)
                        claimed_row = db.execute("SELECT capabilities, sip_endpoint, dial_prefix, sip_password "
                                                 "FROM device WHERE id=?", (row["id"],)).fetchone()
                        db.commit()
                        self.settle_old_settings(db, row["id"])
                        write_policy(path, voice_root, owner_id)
                        write_asterisk(path)
                        if LINK_HUB:
                            LINK_HUB.ring(row["id"])   # 换主轮换过密码：让板子立刻 poll 拿新的
                        self.reply(200, dict(id=row["id"], name=name, imei=row["imei"], own=row["own"],
                                             capabilities=capabilities_of(claimed_row["capabilities"]),
                                             sip_endpoint=claimed_row["sip_endpoint"],
                                             dial_prefix=claimed_row["dial_prefix"] or "",
                                             sip_username=claimed_row["sip_endpoint"],
                                             sip_password=claimed_row["sip_password"],
                                             online=bool(row["seen"] and time.time() - row["seen"] < 90)))
                    elif self.path == "/v1/devices":
                        # IMEI 是实体设备的身份，只能由设备自己心跳上报，再走认领/配网绑定。
                        # 允许手工登记的话，任何登录账号都能先把别人尚未入库的 IMEI 占掉（DoS）。
                        if "imei" in data:
                            raise ValueError("IMEI 由设备上报，不能手工登记")
                        name = data.get("name")
                        location = data.get("location", "")
                        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
                            raise ValueError("设备名无效")
                        if not isinstance(location, str) or len(location.strip()) > 60:
                            raise ValueError("位置无效")
                        # 每账号最多 100 台 SIM 设备。
                        if self.device_quota_full(db):
                            self.reply(409, {"error": "每个账户最多 100 台 SIM 设备"}); return
                        caps = data.get("capabilities", ["sms"])
                        if not isinstance(caps, list) or not caps or \
                                not all(isinstance(c, str) and re.fullmatch(r"[a-z_]{1,20}", c) for c in caps):
                            raise ValueError("能力声明无效")
                        # 语音路由统一走 apply_device_defaults（要先拿到
                        # device_id 才能算「9<设备号>」前缀）：带语音能力的网关分配 SIP 端点与密码；
                        # 纯短信网关不分配（不必注册 SIP）。
                        token_value = uuid.uuid4().hex + uuid.uuid4().hex   # 64 位十六进制，远超 32 字下限
                        cursor = db.execute("INSERT INTO device(name,location,capabilities,created_at,seen,token,claimed,owner_id) "
                                            "VALUES(?,?,?,?,?,?,?,?)",
                                            (name.strip(), location.strip(), ",".join(caps),
                                             datetime.now(timezone.utc).isoformat(), 0, token_value, 1,
                                             self.user_id))
                        device_id = cursor.lastrowid
                        apply_device_defaults(db, device_id, ",".join(caps))
                        created_row = db.execute("SELECT sip_endpoint, dial_prefix, sip_password FROM device WHERE id=?",
                                                 (device_id,)).fetchone()
                        db.commit()
                        write_policy(path, voice_root, owner_id)
                        write_asterisk(path)
                        self.reply(201, dict(id=device_id, name=name.strip(), token=token_value,
                                             capabilities=caps,
                                             sip_endpoint=created_row["sip_endpoint"],
                                             dial_prefix=created_row["dial_prefix"] or "",
                                             sip_username=created_row["sip_endpoint"],
                                             sip_password=created_row["sip_password"]))
                    elif self.path.startswith("/v1/devices/"):
                        # /v1/devices/{id}/rebind：清除 device_key 绑定。
                        # 设备重刷 SOC（fskv 清空）后原 key 丢失，会被 403 挡住；机主在这里清除绑定，
                        # 设备下次心跳带新 key 自动重新绑定。只有机主能用（别人的设备一律 404）。
                        # /v1/devices/{id}/remove：机主移除自己的设备；管理员可以移除任何设备（收回到设备池）。
                        # mode=unbind 只移除绑定（历史留在原机主账户）；mode=wipe 连同这台设备在原机主名下的
                        # 短信、通话、录音一起进回收站（30 天内管理员可恢复）。
                        remove_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/remove", self.path)
                        if remove_match:
                            target = int(remove_match[1])
                            mode = data.get("mode")
                            if mode not in ("unbind", "wipe"):
                                self.reply(400, {"error": "请选择只移除绑定，还是移除并删除全部信息"}); return
                            mine = self.owns_device(db, target, strict=True)
                            if not mine and not (self.user_role == "admin" and
                                                 db.execute("SELECT 1 FROM device WHERE id=?", (target,)).fetchone()):
                                self.reply(404, {"error": "设备不存在"}); return
                            reason = device_admin.busy_reason(db, target)
                            if reason:
                                self.reply(409, {"error": reason}); return
                            result = device_admin.release_device(db, target, self.user_id, mode, by_admin=not mine)
                            result["device_id"] = target
                            # 只清运行状态；SIP 密码等下一次被认领时再轮换（见 bind_device_to_owner）。
                            reset_device_runtime(db, target)
                            self.finish_release(db, result)
                            self.reply(200, dict(ok=True, mode=mode, trashed=bool(result.get("trash_id"))))
                            return
                        # /v1/devices/{id}/transfer：机主把设备转让给另一个账户（对方在 App 里确认）。
                        transfer_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/transfer", self.path)
                        if transfer_match:
                            target = int(transfer_match[1])
                            if not self.owns_device(db, target, strict=True):
                                self.reply(404, {"error": "设备不存在"}); return
                            try:
                                email = auth.normalize_email(data.get("email"))
                            except ValueError:
                                self.reply(400, {"error": "请填写对方的邮箱"}); return
                            to = db.execute("SELECT id FROM users WHERE email=? AND disabled=0", (email,)).fetchone()
                            if not to:
                                self.reply(404, {"error": "没有找到这个账户：请对方先在 App 里注册"}); return
                            if int(to["id"]) == int(self.user_id):
                                self.reply(400, {"error": "不能转让给自己"}); return
                            ident = device_admin.transfer_create(db, target, self.user_id, to["id"])
                            db.commit()
                            self.reply(200, dict(ok=True, id=ident))
                            return
                        rebind_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/rebind", self.path)
                        if rebind_match:
                            target = int(rebind_match[1])
                            if not self.owns_device(db, target):
                                self.reply(404, {"error": "设备不存在"}); return
                            db.execute("UPDATE device SET device_key_hash=NULL WHERE id=?", (target,))
                            db.commit()
                            self.reply(200, dict(ok=True))
                            return
                        # /v1/devices/{id}/route：选这张 SIM 走哪台语音 VPS。网关从心跳收到新地址后，空闲时自动重启切换。
                        route_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/route", self.path)
                        if route_match:
                            target = int(route_match[1])
                            if not self.owns_device(db, target):
                                self.reply(404, {"error": "设备不存在"}); return
                            route = data.get("route")
                            route = VOICE_ROUTE_ALIASES.get(route, route)
                            relay = data.get("relay")
                            if relay is not None and not isinstance(relay, bool):
                                raise ValueError("中转开关无效")
                            row = db.execute("SELECT sip_endpoint, owner_id FROM device WHERE id=?", (target,)).fetchone()
                            if relay and not relay_of(row["owner_id"] if row else None):
                                raise ValueError("还没有中转机：先在中转程序里用这个账号登录")
                            if route not in voice_routes_for(row["sip_endpoint"] if row else None):
                                raise ValueError("线路无效")
                            select_voice_route(db, target, route, relay)
                            db.commit()
                            # 中转线路靠策略里的 relay_endpoints 让节点改语音地址：切线路要马上同步。
                            write_policy(path, voice_root, owner_id)
                            self.reply(200, dict(ok=True, route=route, sip_host=VOICE_ROUTES[route],
                                                 relay=relay_wanted(db.execute(
                                                     "SELECT voice_relay, owner_id FROM device WHERE id=?", (target,)).fetchone())))
                            return
                        # /v1/devices/{id}/route-test：App 手动测速。板子收到后测 10 秒，结果照常经 route-test 上报。
                        # 15 秒内重复点不重新计时；requested_at 是服务器时间，App 拿它判断结果是不是这次测的。
                        test_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/route-test", self.path)
                        if test_match:
                            target = int(test_match[1])
                            if not self.owns_device(db, target):
                                self.reply(404, {"error": "设备不存在"}); return
                            row = db.execute("SELECT sip_endpoint,route_test_requested_at FROM device WHERE id=?",
                                             (target,)).fetchone()
                            if not row["sip_endpoint"]:
                                raise ValueError("这张卡没有语音线路")
                            now = time.time()
                            requested = row["route_test_requested_at"]
                            if not requested or now - requested >= ROUTE_TEST_REPEAT_SECONDS:
                                requested = now
                                db.execute("UPDATE device SET route_test_requested_at=? WHERE id=?", (requested, target))
                                db.commit()
                            self.reply(200, dict(ok=True, requested_at=requested))
                            return
                        # /v1/devices/{id}/wifi：配置设备的 WiFi，设备下次 poll 取走并应用。
                        # /v1/devices/{id}/network[/sim|/scan|/precheck]：上网方式命令（协议 v1）。
                        net_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/network(?:/(sim|scan|precheck))?", self.path)
                        if net_match:
                            target = int(net_match[1])
                            if not self.owns_device(db, target):
                                self.reply(404, {"error": "设备不存在"}); return
                            try:
                                if net_match[2] == "scan":
                                    command_id = net_mode.api_scan(db, target, data)
                                elif net_match[2] == "precheck":
                                    command_id = net_mode.api_precheck(db, target, data)
                                else:
                                    command_id = net_mode.api_apply(db, target, data, sim_only=net_match[2] == "sim")
                            except net_mode.NetError as error:
                                db.commit()
                                self.reply(error.status, {"error": error.message, "code": error.code}); return
                            db.commit()
                            self.reply(200, dict(ok=True, command_id=command_id))
                            return
                        wifi_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/wifi", self.path)
                        if wifi_match:
                            target = int(wifi_match[1])
                            if not self.owns_device(db, target):
                                self.reply(404, {"error": "设备不存在"}); return
                            if net_mode.uses_net_api(db, target):
                                # 新板子：老 App 改 Wi‑Fi 也转成一次事务（主用线路、卡的 4G 保持不变）。
                                ssid, password = parse_wifi_config(data)
                                try:
                                    net_mode.api_apply(db, target, {"wifi": {"ssid": ssid, "password": password}, "replace": True})
                                except net_mode.NetError as error:
                                    db.commit()
                                    self.reply(error.status, {"error": error.message}); return
                                db.commit()
                                self.reply(200, dict(ok=True))
                                return
                            ssid, password = parse_wifi_config(data)
                            row = db.execute("SELECT net_caps,wifi_password,wifi_rev FROM device WHERE id=?",
                                             (target,)).fetchone()
                            if "wifi" not in (row["net_caps"] or "").split(","):
                                self.reply(409, {"error": "这台设备没有 WiFi"}); return
                            if password is None:
                                password = row["wifi_password"] or ""
                            db.execute("UPDATE device SET wifi_ssid=?,wifi_password=?,wifi_rev=? WHERE id=?",
                                       (ssid, password, (row["wifi_rev"] or 0) + 1, target))
                            db.commit()
                            self.reply(200, dict(ok=True))
                            return
                        # /v1/devices/{id}/update：一键更新脚本。只记一个请求，设备下次 poll 取走。
                        update_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/update", self.path)
                        if update_match:
                            target = int(update_match[1])
                            if not self.owns_device(db, target):
                                self.reply(404, {"error": "设备不存在"}); return
                            row = db.execute("SELECT seen,version,model,imei FROM device WHERE id=?",
                                             (target,)).fetchone()
                            info = device_update_info(row)
                            if not row["seen"] or time.time() - row["seen"] >= 90:
                                self.reply(409, {"error": "设备不在线，无法更新"}); return
                            if not info["update_supported"]:
                                self.reply(409, {"error": "这台设备的脚本太旧，请联系管理员用电脑更新"}); return
                            if not info["update_available"]:
                                self.reply(409, {"error": "已是最新版本"}); return
                            db.execute("UPDATE device SET update_requested_at=? WHERE id=?", (time.time(), target))
                            db.commit()
                            self.reply(200, dict(ok=True, version=info["latest_version"]))
                            return
                        # /v1/devices/{id}/logs：诊断日志开关 {minutes: 30|120|1440|0}；
                        # /logs/now：让板子马上传一次缓存里的日志；/logs/clear：删掉已存的日志。
                        logs_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/logs(?:/(now|clear))?", self.path)
                        if logs_match:
                            target = int(logs_match[1])
                            if not self.owns_device(db, target):
                                self.reply(404, {"error": "设备不存在"}); return
                            row = db.execute("SELECT version, log_gen FROM device WHERE id=?", (target,)).fetchone()
                            if logs_match[2] == "clear":
                                device_log.clear(db, target)
                                db.commit()
                                self.reply(200, dict(ok=True)); return
                            # 关开关总是允许；打开 / 立即上传要脚本支持（换过机主后要 2.4.1 起，见 device_log.supported）
                            turning_off = logs_match[2] is None and data.get("minutes") == 0
                            if not turning_off and not device_log.supported(row["version"], row["log_gen"], fota_newer):
                                self.reply(409, {"error": "这台设备的脚本太旧，先更新脚本"}); return
                            if logs_match[2] == "now":
                                device_log.request_now(db, target)
                                db.commit()
                                self.reply(200, dict(ok=True)); return
                            minutes = data.get("minutes")
                            if not isinstance(minutes, int) or isinstance(minutes, bool):
                                raise ValueError("时长无效")
                            until = device_log.set_upload(db, target, minutes)
                            db.commit()
                            self.reply(200, dict(ok=True, log_until=until)); return
                        # /v1/devices/{id}/reboot：一键重启。设备空闲时在下次 poll 取走；忙时保留到空闲。
                        reboot_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/reboot", self.path)
                        if reboot_match:
                            target = int(reboot_match[1])
                            if not self.owns_device(db, target):
                                self.reply(404, {"error": "设备不存在"}); return
                            row = db.execute("SELECT seen,version,reboot_requested_at FROM device WHERE id=?",
                                             (target,)).fetchone()
                            if not row["seen"] or time.time() - row["seen"] >= 90:
                                self.reply(409, {"error": "设备不在线，无法重启"}); return
                            if not row["version"] or fota_newer(row["version"], REBOOT_MIN_VERSION):
                                self.reply(409, {"error": "这台设备的脚本太旧，先更新脚本再重启"}); return
                            if row["reboot_requested_at"] and \
                                    time.time() - row["reboot_requested_at"] < REBOOT_REQUEST_TTL:
                                self.reply(409, {"error": "已请求重启，等设备空闲后执行"}); return
                            db.execute("UPDATE device SET reboot_requested_at=? WHERE id=?", (time.time(), target))
                            db.commit()
                            self.reply(200, dict(ok=True))
                            return
                        # /v1/devices/{id}/settings：写「这台网关的设置覆盖」；
                        # 空对象 {} = 清除覆盖，回到全局设置。只允许覆盖 DEVICE_SETTING_KEYS 里那几项。
                        # /v1/devices/{id}/quiet：改定时静音 / 关机（只改传了的项）。
                        # {"skip_current": true} = 提前结束正在进行的这一段（下一段照常）。
                        quiet_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/quiet", self.path)
                        if quiet_match:
                            if not voice_root:
                                self.reply(503, {"error": "语音服务未配置"}); return
                            target = int(quiet_match[1])
                            if not self.owns_device(db, target):
                                self.reply(404, {"error": "设备不存在"}); return
                            changes = quiet.validate(data)
                            if changes.get("quiet_mode") == "poweroff":
                                block = quiet_poweroff_block(db.execute(
                                    "SELECT version, net FROM device WHERE id=?", (target,)).fetchone())
                                if block:
                                    self.reply(400, {"error": block, "code": "poweroff_not_allowed"}); return
                            current = voice_storage.device_settings(voice_root, target)
                            merged = {**current, **changes}
                            if merged.get("quiet_start") and merged.get("quiet_start") == merged.get("quiet_end"):
                                raise ValueError("开始和结束时间不能相同")
                            if data.get("skip_current") is True:
                                window = quiet.current_window(merged)
                                if window:
                                    merged["quiet_skip_until"] = window[1]
                            elif changes.keys() - {"quiet_tz", "quiet_tz_follow"}:
                                # 改了时段 / 模式：之前「提前结束本次」的标记作废，按新设置重新算。
                                merged.pop("quiet_skip_until", None)
                            voice_storage.save_device_settings(voice_root, target, merged)
                            db.execute("DELETE FROM pending_settings_clear WHERE device_id=?", (target,))
                            db.commit()
                            # 关机时段变了：敲门让板子马上来 poll 取新时段（不在线就等它下次 poll）。
                            if LINK_HUB:
                                LINK_HUB.ring(target)
                            self.reply(200, quiet_status(db, voice_root, target))
                            return
                        settings_match = re.fullmatch(r"/v1/devices/([0-9]{1,9})/settings", self.path)
                        if settings_match:
                            if not voice_root:
                                self.reply(503, {"error": "语音服务未配置"}); return
                            target = int(settings_match[1])
                            if not self.owns_device(db, target):
                                self.reply(404, {"error": "设备不存在"}); return
                            overrides = valid_device_settings(data)
                            # 静音 / 关机设置存在同一份覆盖里，但由 /quiet 单独改：这里整份覆盖时原样保留。
                            kept = {k: v for k, v in voice_storage.device_settings(voice_root, target).items()
                                    if k in quiet.KEYS}
                            voice_storage.save_device_settings(voice_root, target, {**overrides, **kept})
                            # 新设置已写进语音库（整份覆盖、带保存时间）：上一任的待清理这时才结掉；
                            # 写失败会抛出，待办留着，后台照样清。
                            db.execute("DELETE FROM pending_settings_clear WHERE device_id=?", (target,))
                            db.commit()
                            db.commit()
                            self.reply(200, dict(ok=True, overrides=overrides))
                            return
                        match = re.fullmatch(r"/v1/devices/([0-9]{1,9})", self.path)
                        if not match:
                            self.reply(404, {"error": "接口不存在"}); return
                        target = int(match[1])
                        if not self.owns_device(db, target):
                            self.reply(404, {"error": "设备不存在"}); return
                        fields = []
                        if "name" in data:
                            rename = data["name"]
                            if not isinstance(rename, str) or not rename.strip() or len(rename.strip()) > 40:
                                raise ValueError("设备名无效")
                            fields.append(("name", rename.strip()))
                        if "location" in data:
                            place = data["location"]
                            if not isinstance(place, str) or len(place.strip()) > 60:
                                raise ValueError("位置无效")
                            fields.append(("location", place.strip()))
                        if fields:
                            db.execute("UPDATE device SET " + ",".join("%s=?" % key for key, _ in fields) + " WHERE id=?",
                                       tuple(value for _, value in fields) + (target,))
                            db.commit()
                        self.reply(200, dict(ok=True))
                    else:
                        self.reply(404, {"error": "接口不存在"})
            except (ValueError, TypeError, AttributeError):
                self.reply(400, {"error": "请求格式或内容无效"})
            except Exception as error:
                print("do_POST: %s: %s" % (type(error).__name__, error))
                self.reply(500, {"error": "服务内部错误"})
        def verify_device_key(self, db, device_id, data):
            """ 共享密钥请求必须带上这台设备已绑定的 device_key。

            这台设备已经绑定过独立凭据 → 不带/带错一律 403；没绑定 → 第一次带合法 key 就绑上
            （老固件从不带 key，行保持未绑定，行为与之前一致）。
            专属 token 本身已是这台设备的凭据，不再重复校验。
            """
            if not self.legacy_device_key:
                return True
            row = db.execute("SELECT device_key_hash FROM device WHERE id=?", (int(device_id),)).fetchone()
            if not row:
                return True
            bound = row["device_key_hash"] or ""
            presented = device_key_hash_of(data)
            if bound and presented and not hmac.compare_digest(bound, presented):
                # 板子清除过 KV（重烧勾了「清除 KV」）→ 生成了新 key。机主在 App 里重新配网时，板子带着
                # 机主刚拿的绑定凭证来：凭证有效、IMEI 是这台、凭证账户就是机主（或设备无主）→ 换成新 key。
                # 凭证本身留给下面的 poll 绑定逻辑消耗。
                token_row = bind_token_row(db, data.get("bind_token"))
                device_row = db.execute("SELECT imei, owner_id FROM device WHERE id=?", (int(device_id),)).fetchone()
                if token_row and device_row and device_row["imei"] == token_row["imei"] \
                        and device_row["owner_id"] in (None, token_row["owner_id"]):
                    db.execute("UPDATE device SET device_key_hash=? WHERE id=?", (presented, int(device_id)))
                    print("REKEY device=%s by owner bind token" % device_id)
                    return True
            if bound and not hmac.compare_digest(bound, presented):
                self.reply(403, {"error": "这台设备已绑定独立凭据，请升级固件或联系机主重新绑定"})
                return False
            if not bound and presented:
                db.execute("UPDATE device SET device_key_hash=? WHERE id=? AND "
                           "(device_key_hash IS NULL OR device_key_hash='')", (presented, int(device_id)))
            return True

        def resolve_device(self, db, data):
            """ /v1/device/* **所有**路由共用的身份解析。

            原来只有 poll 会按 IMEI 认设备（而且只在共享密钥那一支生效），result/incoming/call/notify
            仍一律用 token 解析出的设备号 —— 于是共享密钥设备 poll 领到的是自己的命令，提交回执却被判
            「这条命令不属于这台设备」403（Lua 侧会保留 pending 重试，下发队列直接卡死），它上报的短信
            又记到设备 1 名下。现在统一成一套：

              1. 报文里带了合法的 15 位 IMEI → **按 IMEI 认设备**（这台物理设备的唯一身份）。
                 · 用「专属 token」的设备报出**别人**的 IMEI → 403（伪造其他设备身份必须拒绝）；
                 · 用「专属 token」的设备报出没登记过的 IMEI → 认它自己那张行（poll 里补登记 IMEI）；
                 · 用「共享密钥」的设备报出没登记过的 IMEI → 接管占位设备 1 或新建一行（见 adopt_new_imei）。
              2. 报文没带 IMEI（老固件）→ 回落到 token 身份：共享密钥 = 设备 1，专属 token = 它自己。

            返回设备号；解析失败时返回 None，并且已经回好了错误响应。
            """
            imei = data.get("imei")
            if not (isinstance(imei, str) and re.fullmatch(r"[0-9]{15}", imei)):
                return self.device_id if self.verify_device_key(db, self.device_id, data) else None
            row = db.execute("SELECT id, token, device_key_hash FROM device WHERE imei=?", (imei,)).fetchone()
            if row:
                if not self.legacy_device_key and row["id"] != self.device_id:
                    self.reply(403, {"error": "这个 IMEI 属于另一台设备"})
                    return None
                if self.legacy_device_key and row["id"] != self.device_id:
                    # 共享密钥只代表「还没有专属 token 的老设备」。
                    # 一台设备一旦有了自己的随机 token，就必须用它自己的 token 提交 IMEI ——
                    # 否则任何拿到共享密钥的人都能冒用别人的 IMEI 领取别人的短信任务 / 伪造上报。
                    dedicated = (row["token"] or "")
                    if dedicated and not hmac.compare_digest(dedicated, device_token):
                        self.reply(403, {"error": "这个 IMEI 属于另一台设备"})
                        return None
                if not self.verify_device_key(db, row["id"], data):
                    return None
                return row["id"]
            if not self.legacy_device_key:
                return self.device_id
            return adopt_new_imei(db, imei, self.user_id, device_key_hash_of(data))

        def device_request(self, db, data):
            # 先解析身份，poll / result / incoming / call / notify 全都用同一个结果。
            device = self.resolve_device(db, data)
            if device is None:
                return
            device_row = db.execute("SELECT owner_id, claimed FROM device WHERE id=?", (device,)).fetchone()
            if device_row and device_row["claimed"]:
                self.user_id = int(device_row["owner_id"]) if device_row["owner_id"] is not None else None
            else:
                self.user_id = None
            if self.path == "/v1/device/poll":
                # 心跳落到**这台设备自己那一行**；upsert 只更新 seen，
                # 保留已登记的 sim_mcc/名字/能力（不能整行 REPLACE，否则每次心跳都把卡归属抹掉）。
                db.execute("INSERT INTO device(id,seen) VALUES (?,?) "
                           "ON CONFLICT(id) DO UPDATE SET seen=excluded.seen", (device, time.time()))
                # 出口网络：nginx 给的真实客户端 IP（X-Real-IP）。
                store_egress(db, device, auth.client_ip(self.headers, ""))
                mcc = data.get("mcc")
                if isinstance(mcc, str) and re.fullmatch(r"[0-9]{3}", mcc):
                    db.execute("UPDATE device SET sim_mcc=? WHERE id=?", (mcc, device))
                # MNC 与「本机号码」随心跳上来：App 用 MCC+MNC 显示运营商名与号码。
                mnc = data.get("mnc")
                if isinstance(mnc, str) and re.fullmatch(r"[0-9]{2,3}", mnc):
                    db.execute("UPDATE device SET mnc=? WHERE id=?", (mnc, device))
                own = data.get("own")
                if isinstance(own, str) and re.fullmatch(r"\+[0-9]{6,15}", own):
                    db.execute("UPDATE device SET own=? WHERE id=?", (own, device))
                # IMEI（15 位硬件标识）：设备手动读出来上报，App 用它认这台网关。
                # 只允许写到「还没认领、还没有 IMEI」的行：已认领行不能被改写成别人的 IMEI，
                # 否则任何账号都能先占掉别人尚未入库的 IMEI（真机随后会被 403 挡死）。
                imei = data.get("imei")
                if isinstance(imei, str) and re.fullmatch(r"[0-9]{15}", imei):
                    other = db.execute("SELECT id FROM device WHERE imei=? AND id<>?", (imei, device)).fetchone()
                    if other:
                        print("IMEI_REJECTED device=%s by=%s (registered to %s)" % (device, imei[-4:], other["id"]))
                    else:
                        db.execute("UPDATE device SET imei=? WHERE id=? AND (imei IS NULL OR imei='') AND claimed=0",
                                   (imei, device))
                store_sip_state(db, device, data)
                failed_route = check_route_switch(db, device)
                report_route_failure(db, path, device, failed_route)
                if check_relay_fallback(db, device) or failed_route:
                    db.commit()
                    write_policy(path, voice_root, owner_id)
                # 定时关机（2.4.5 起）：板子报现在是不是按计划开着飞行模式。没报（老脚本）就不动。
                quiet_fly = data.get("quiet_fly")
                if quiet_fly in (0, 1) and not isinstance(quiet_fly, bool):
                    was = db.execute("SELECT quiet_fly FROM device WHERE id=?", (device,)).fetchone()
                    if not was or (was["quiet_fly"] or 0) != quiet_fly:
                        db.execute("UPDATE device SET quiet_fly=?, quiet_fly_at=? WHERE id=?",
                                   (quiet_fly, time.time() if quiet_fly else None, device))
                        # 刚进入计划关机：队列里的出站短信保留到开机后，别让 10 分钟过期规则把它们丢掉。
                        if quiet_fly == 1:
                            _, qmode, quntil, qok = device_quiet_strict(voice_root, device)
                            if qok and qmode == "poweroff" and quntil:
                                hold = min(float(quntil) + 600, time.time() + 7 * 86400)
                                db.execute("UPDATE messages SET expires_at=? WHERE device_id=? AND status='queued' "
                                           "AND (expires_at IS NULL OR expires_at < ?)", (hold, device, hold))
                # 脚本版本随心跳上来：升级重启后这里会变，能直接判断升级是否生效。
                version = data.get("version")
                previous_version = None
                if isinstance(version, str) and re.fullmatch(r"\d{1,6}\.\d{1,6}\.\d{1,6}", version):
                    previous = db.execute("SELECT version FROM device WHERE id=?", (device,)).fetchone()
                    previous_version = previous[0] if previous else None
                    db.execute("UPDATE device SET version=? WHERE id=?", (version, device))
                # FOTA 状态随心跳上来：白名单字符（小写/数字/:/_/./-），
                # 非法值直接忽略，绝不因为遥测字段拒绝整条心跳。
                ota_state = data.get("ota_state")
                # 装完重启后板子还会报上一次的「installing / downloaded」（要等下次检查才变），
                # App 会因此一直不让点更新：版本号已经是升级包的版本了，就把这类过时进度清掉。
                if ota_state in ("installing", "downloaded"):
                    current = db.execute("SELECT version, model, imei FROM device WHERE id=?", (device,)).fetchone()
                    info = device_update_info(current) if current else None
                    # 版本号刚变（装完重启回来了），或已经是清单里的版本：这个进度是上一次升级的
                    if (previous_version and version != previous_version) or \
                            (info and info["latest_version"] and not info["update_available"]):
                        ota_state = "up_to_date"
                if isinstance(ota_state, str) and re.fullmatch(r"[a-z0-9_:.\-]{1,40}", ota_state):
                    ota_state = ota_effective_state(db, device, data.get("ota_state"), ota_state)
                    db.execute("UPDATE device SET ota_state=? WHERE id=?", (ota_state, device))
                # 配网时 App 交给板子的一次性绑定凭证：有效、IMEI 对得上、设备无主（或已是这个账户的）
                # 就绑上。不管成没成都告诉设备结果，设备收到就删掉凭证，不会一直带着。
                bind_result = None
                bind_token = data.get("bind_token")
                if isinstance(bind_token, str) and re.fullmatch(r"[A-Za-z0-9_\-]{16,64}", bind_token):
                    token_hash = hashlib.sha256(bind_token.encode()).hexdigest()
                    token_row = db.execute("SELECT owner_id, imei, created_at FROM bind_token WHERE token_hash=?",
                                           (token_hash,)).fetchone()
                    device_now = db.execute("SELECT imei, owner_id, claimed FROM device WHERE id=?", (device,)).fetchone()
                    bind_result = "invalid"
                    if token_row and device_now and time.time() - token_row["created_at"] < BIND_TOKEN_TTL \
                            and device_now["imei"] == token_row["imei"] \
                            and db.execute("SELECT 1 FROM users WHERE id=? AND disabled=0",
                                           (token_row["owner_id"],)).fetchone():
                        if device_now["claimed"] and device_now["owner_id"] == token_row["owner_id"]:
                            bind_result = "ok"
                        elif device_now["owner_id"] is None and not device_now["claimed"] \
                                and not device_quota_full_for(db, token_row["owner_id"]):
                            bind_device_to_owner(db, device, token_row["owner_id"])
                            self.user_id = token_row["owner_id"]
                            bind_result = "ok"
                            print("BIND device=%s by app token" % device)
                    if token_row:
                        db.execute("DELETE FROM bind_token WHERE token_hash=?", (token_hash,))
                    db.commit()
                    if bind_result == "ok":
                        self.settle_old_settings(db, device)
                        write_policy(path, voice_root, owner_id)
                        write_asterisk(path)
                claim_row = db.execute("SELECT claimed, claim_code, claim_code_at FROM device WHERE id=?",
                                       (device,)).fetchone()
                claim_code_out = None
                # 家用烧录包：第一次上线自动勾「经阿里云中转」（这一轮回复就带中转地址）。
                if apply_relay_default(db, device, data):
                    db.commit()
                    write_policy(path, voice_root, owner_id)
                sip_server_row = db.execute("SELECT sip_server,voice_relay,owner_id,relay_fb_since FROM device WHERE id=?",
                                            (device,)).fetchone()
                if claim_row and (claim_row["claimed"] in (0, None)):
                    want = data.get("claim_code_hash")
                    if isinstance(want, str) and re.fullmatch(r"[0-9a-fA-F]{64}", want):
                        want = want.lower()
                        now = time.time()
                        stored, stored_at = claim_row["claim_code"], claim_row["claim_code_at"]
                        # 已有未过期码：与上报哈希一致则原样下发（串口日志重启后能再次看到它）；
                        # 不一致（=设备换了码）→ 按新哈希重新生成；过期 → 重新生成。
                        if stored and stored_at and now - stored_at < 1800 \
                                and hmac.compare_digest(hashlib.sha256(stored.encode()).hexdigest(), want):
                            claim_code_out = stored
                        else:
                            claim_code_out = "%06d" % (int.from_bytes(os.urandom(4), "big") % 1000000)
                            db.execute("UPDATE device SET claim_code=?, claim_code_at=? WHERE id=?",
                                       (claim_code_out, now, device))
                    elif want is not None:
                        # 诊断用：格式不合法的哈希只记长度，不落任何内容。
                        print("claim_code_hash 格式异常 device=%s len=%s" % (device, len(want)))
                def claim_command():
                    # 板子按计划关着手机网络时发不了短信：任务留在队列里，开机后再领。
                    if data.get("quiet_fly") == 1:
                        return None
                    if data.get("ready") is not True:
                        return None
                    # 先结束前面心跳/认领码的写事务，再用 IMMEDIATE 把「忙检查 + 选一条 + 置 dispatching」
                    # 放进同一个短事务：两个并发 poll 不会各领一条，让板子同时收到两条任务。
                    db.commit()
                    try:
                        db.execute("BEGIN IMMEDIATE")
                        if db.execute("SELECT 1 FROM messages WHERE status='dispatching' AND device_id=?",
                                      (device,)).fetchone():
                            db.commit()
                            return None
                        row = db.execute("SELECT * FROM messages WHERE status='queued' AND device_id=? "
                                         "AND (owner_id IS NULL OR (owner_id=(SELECT owner_id FROM device WHERE id=?) "
                                         "AND EXISTS(SELECT 1 FROM users u WHERE u.id=messages.owner_id AND u.disabled=0))) "
                                         "ORDER BY created_at LIMIT 1", (device, device)).fetchone()
                        if not row:
                            db.commit()
                            return None
                        claimed = db.execute("UPDATE messages SET status='dispatching' WHERE id=? AND status='queued'",
                                             (row["id"],)).rowcount
                        if claimed != 1:
                            db.commit()
                            return None
                        db.execute("INSERT OR IGNORE INTO delivery VALUES (?,?)", (row["id"], time.time()))
                        db.commit()
                        found = dict(row)
                        found["status"] = "dispatching"
                        return found
                    except Exception:
                        db.rollback()
                        raise
                item = claim_command()
                db.commit()  # Claim is never reissued, even if the HTTP response is lost.
                # 长轮询：设备带 wait=N 时，没有任务就挂住最多 N 秒（上限 55），每秒查一次队列，
                # 有新短信任务立即返回。设备因此不用每 2 秒新建一次 HTTPS，流量降一个数量级。
                wait = data.get("wait")
                if item is None and claim_code_out is None and isinstance(wait, int) and not isinstance(wait, bool) and wait > 0:
                    deadline = time.time() + min(wait, POLL_WAIT_MAX)
                    while item is None and time.time() < deadline:
                        time.sleep(POLL_WAIT_STEP)
                        item = claim_command()
                        # 用户刚切了线路：不等这轮心跳挂满，立刻把新地址告诉网关。
                        # 用户刚点了重启：同样立刻结束挂起，让下一段响应把 reboot 带回去。
                        latest = db.execute("SELECT sip_server,voice_relay,owner_id,relay_fb_since,reboot_requested_at,route_test_requested_at "
                                            "FROM device WHERE id=?", (device,)).fetchone()
                        changed = latest and sip_server_row and sip_target(latest) != sip_target(sip_server_row)
                        reboot_waiting = bool(latest and latest["reboot_requested_at"])
                        test_waiting = bool(latest and latest["route_test_requested_at"])
                        # App 发了上网方式命令：也立刻返回。
                        net_waiting = data.get("network_api") == 1 and net_mode.has_pending(db, device)
                        log_row = db.execute("SELECT log_req_at, log_now_req FROM device WHERE id=?",
                                             (device,)).fetchone()
                        log_waiting = bool(log_row and (log_row["log_req_at"] or log_row["log_now_req"]))
                        db.commit()
                        if changed or reboot_waiting or test_waiting or net_waiting or log_waiting:
                            if changed:
                                sip_server_row = latest
                            break
                # 把 VPS 侧消费到的 Telegram 游标带给设备：设备在中继模式下把它写进
                # 自己的 fskv 游标，日后切回直连时就不会把 VPS 已经执行过的 TG 指令再执行一遍。
                # 表还不存在（tg_commands.py 没跑过）就当没有，不影响心跳。TG 目前归设备 1（单 bot 单消费者）。
                try:
                    cursor_row = db.execute("SELECT offset FROM tg_state WHERE id=1").fetchone()
                    tg_cursor = cursor_row["offset"] if cursor_row and self.user_id == owner_id else None
                except sqlite3.OperationalError:
                    tg_cursor = None
                response = dict(command=item, tg_cursor=tg_cursor, device_id=device, bind_result=bind_result,
                                # 未认领设备心跳时把明文认领码带给设备，让它打一行串口日志。
                                # 已认领设备始终 None，不带任何新字段。
                                claim_code=claim_code_out,
                                # 走 HTTPS 下发，不依赖 SIP：中继故障时也能把网关切回直连。
                                sip_server=sip_target(sip_server_row) if sip_server_row else None)
                sec_row = db.execute("SELECT media_sec, media_dtls, sip_server, sip_endpoint FROM device WHERE id=?",
                                     (device,)).fetchone()
                # 板子自己发起的呼叫（有人打进来）要不要用加密 offer；节点发来的 offer 板子照对方的来。
                response["media_dtls"] = bool(sec_row and dtls_on(sec_row))
                # 支持长连接的设备才带 net / link：节奏由服务器按网络类型决定，老设备不受影响。
                net = data.get("net") if data.get("net") in device_link.LINK_POLICY else None
                model = data.get("model")
                if net:
                    db.execute("UPDATE device SET net=? WHERE id=?", (net, device))
                if isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9_.\-]{1,32}", model):
                    db.execute("UPDATE device SET model=? WHERE id=?", (model, device))
                db.commit()
                # 把 App 的更新指令交给设备。只给一次：设备收到后自己上报进度。
                update_row = db.execute("SELECT update_requested_at FROM device WHERE id=?", (device,)).fetchone()
                if update_row and update_row["update_requested_at"]:
                    if time.time() - update_row["update_requested_at"] < UPDATE_REQUEST_TTL:
                        response["fota_check"] = True
                        db.execute("UPDATE device SET update_allowed_until=? WHERE id=?",
                                   (time.time() + UPDATE_ALLOW_SECONDS, device))
                    db.execute("UPDATE device SET update_requested_at=NULL WHERE id=?", (device,))
                # 把 App 的重启指令交给设备：本轮没领到短信任务（空闲）才下发，避免打断发送。
                reboot_row = db.execute("SELECT reboot_requested_at FROM device WHERE id=?", (device,)).fetchone()
                if reboot_row and reboot_row["reboot_requested_at"]:
                    expired = time.time() - reboot_row["reboot_requested_at"] >= REBOOT_REQUEST_TTL
                    if item is None and not expired:
                        response["reboot"] = True
                    if item is None or expired:
                        db.execute("UPDATE device SET reboot_requested_at=NULL WHERE id=?", (device,))
                # 新设备认领后自动下发专属 SIP 凭据：设备写进 fskv 并重建 SIP。
                # 换主 / 移除时密码会轮换，而板子只上报用户名、不上报密码；
                # 所以每次 poll 都带（板子按 fskv 值去重，内容没变不会重建 SIP）。
                sip_user = data.get("sip_user")
                if isinstance(sip_user, str) and len(sip_user) <= 8:
                    sip_auth_row = db.execute("SELECT claimed,sip_endpoint,sip_password FROM device WHERE id=?",
                                              (device,)).fetchone()
                    if sip_auth_row and sip_auth_row["claimed"] and sip_auth_row["sip_endpoint"] \
                            and sip_auth_row["sip_password"]:
                        response["sip_auth"] = dict(username=sip_auth_row["sip_endpoint"],
                                                    password=sip_auth_row["sip_password"])
                store_device_hardware(db, device, data)
                # 板子新报了加密能力：先改节点配置（这一轮回给板子的 media_dtls 还是旧值，下一轮才开），
                # 保证节点先能接加密 offer，板子后开始发。
                if store_media_sec(db, device, data):
                    db.commit()
                    write_policy(path, voice_root, owner_id)
                # 上网方式协议 v1：存状态，带上待执行命令 / 卡策略；这类设备不再走老的 wifi 下发。
                sim_policy = net_mode.store_device_state(db, device, data)
                if sim_policy:
                    response["sim_policy"] = sim_policy
                net_api = data.get("network_api") == 1
                if net_api:
                    net_cmd = net_mode.pending_cmd(db, device)
                    if net_cmd:
                        response["net_cmd"] = net_cmd
                # 定时关机时段（绝对时间戳）：每次都带，板子据此自己开关飞行模式；空表 = 没有关机计划。
                # 板子离线时也能按存下的时段执行，所以一次给 8 天。
                # 读语音库失败时宁可不带 quiet（板子保持原状），也不能下发空表让它退出飞行模式。
                qcfg, _, _, qok = device_quiet_strict(voice_root, device)
                if qok:
                    response["quiet"] = dict(off=quiet.board_windows(qcfg), now=int(time.time()))
                # App 点了「测速」：长连接没送到时由 poll 带上（只给一次）。
                if take_route_test_request(db, device):
                    response["route_test"] = True
                # 诊断日志开关（2.3.0 起）：开着时每次都带剩余秒数，板子重启后也能接着传。
                log_state = device_log.for_poll(db, device)
                if log_state:
                    response["log"] = log_state
                wifi = None if net_api else pending_wifi_config(db, device)
                if wifi:
                    response["wifi"] = wifi
                db.commit()
                # link=1：要长连接票据；link=2：同时认得服务器直接推送线路（1.3.34 起）。
                want_link = data.get("link") in (1, 2) and not isinstance(data.get("link"), bool)
                if LINK_HUB and (net or want_link):
                    response["link"] = dict(device_link.policy_for(net))
                    # 未认领的设备要靠 poll 拿认领码，不给票据，继续长轮询。
                    if want_link and claim_row and claim_row["claimed"]:
                        response["link"]["ticket"] = LINK_HUB.issue(
                            device, net, sip_target(sip_server_row) if sip_server_row else None,
                            push=data.get("link") == 2)
                self.reply(200, response)
            elif self.path == "/v1/device/sip-state":
                store_sip_state(db, device, data)
                store_egress(db, device, auth.client_ip(self.headers, ""))
                # 网络切换时 SIP 会重新注册，这里顺带更新网络，App 不用等下一次 poll。
                store_device_hardware(db, device, data)
                net_mode.store_device_state(db, device, data)
                failed_route = check_route_switch(db, device)
                report_route_failure(db, path, device, failed_route)
                if check_relay_fallback(db, device) or failed_route:
                    db.commit()
                    write_policy(path, voice_root, owner_id)
                db.commit()
                self.reply(200, dict(ok=True))
            elif self.path == "/v1/device/log":
                # 板子传诊断日志：开关没开、也不在「立即上传」窗口里就不存，回 keep=false 让板子停。
                stored = device_log.store(db, device, data)
                keep = device_log.accepting(db, device)
                db.commit()
                self.reply(200, dict(ok=True, stored=stored, keep=keep))
            elif self.path == "/v1/device/route-test":
                store_route_test(db, device, data)
                db.commit()
                self.reply(200, dict(ok=True))
            elif self.path == "/v1/device/net-report":
                # 上网方式命令的进度 / 结果 / 扫描列表。
                net_mode.handle_report(db, device, data)
                db.commit()
                self.reply(200, dict(ok=True))
            elif self.path == "/v1/device/net-probe":
                # 板子经候选网卡证明「这条线能到主控、身份有效」。无副作用：不更新在线、不领任务。
                nonce = data.get("nonce")
                self.reply(200, dict(ok=True, nonce=nonce if isinstance(nonce, str) and len(nonce) <= 64 else None))
            elif self.path == "/v1/device/result":
                if not isinstance(data.get("id"), str): raise ValueError()
                status = data.get("status")
                if status not in ("submitted", "unknown", "failed"):
                    raise ValueError()
                row = db.execute("SELECT m.* FROM messages m JOIN delivery d ON d.id=m.id WHERE m.id=?", (data.get("id"),)).fetchone()
                if not row:
                    self.reply(404, {"error": "命令不存在"}); return
                # 回执必须属于**提交这条命令的那台设备**。
                # 原先只按 id 查、不校验归属，于是设备 2 能提交设备 1 的短信回执并改它的状态（越权 + 破坏数据）。
                if row["device_id"] != device:
                    self.reply(403, {"error": "这条命令不属于这台设备"}); return
                # 送达报告已经先到、把状态推进成 delivered / undelivered：板子重报 submitted 不能把它改回去。
                if row["status"] in ("delivered", "undelivered") and status == "submitted":
                    sms_delivery.note_parts(db, device, row["id"], row["number"], data.get("refs"))
                    db.commit()
                    self.reply(200, dict(ok=True)); return
                if row["status"] in ("submitted", "failed") and row["status"] != status:
                    self.reply(409, {"error": "终态不能改变"}); return
                if row["status"] != status:
                    db.execute("UPDATE messages SET status=? WHERE id=?", (status, row["id"]))
                # 板子 2.4.24 起带上每段的消息编号，之后靠它把运营商的送达报告对到这条短信。
                if status == "submitted":
                    sms_delivery.note_parts(db, device, row["id"], row["number"], data.get("refs"))
                db.commit()
                self.reply(200, dict(ok=True))
            elif self.path == "/v1/device/report":
                # 运营商的短信送达报告（板子 2.4.24+）。格式不对回 400，板子会丢掉这条继续。
                if not sms_delivery.store_report(db, device, data):
                    raise ValueError()
                db.commit()
                self.reply(200, dict(ok=True))
            elif self.path == "/v1/device/incoming":
                event, number, body = data.get("id"), data.get("number"), data.get("body")
                if not isinstance(event, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,100}", event):
                    raise ValueError()
                if not isinstance(number, str) or not 0 < len(number) <= 80 or any(ord(c)<32 for c in number):
                    raise ValueError()
                if not isinstance(body, str):
                    raise ValueError()
                body = safe_text(body)   # 去掉孤立代理字符，避免后面 encode/入库抛 UnicodeEncodeError 被误判 400
                if len(body.encode()) > 10000:
                    raise ValueError()
                raw_number = number
                if data.get("region") == "NANP":
                    if re.fullmatch(r"[2-9][0-9]{2}[2-9][0-9]{6}", number): number = "+1" + number
                    elif re.fullmatch(r"1[2-9][0-9]{2}[2-9][0-9]{6}", number): number = "+" + number
                source_time = data.get("source_time", "")
                if not isinstance(source_time,str) or len(source_time)>80: raise ValueError()
                # 事件 id 带上设备号，避免两台设备同一 id 撞车；
                # 但**设备 1 仍沿用旧前缀 `device:`** —— 老设备正在重试的事件 id 一字不变，不会重复入库。
                event = ("device:" if device == 1 else "device:%d:" % device) + event
                old = db.execute("SELECT * FROM messages WHERE id=?", (event,)).fetchone()
                if old and (old["number"] != number or old["body"] != body):
                    self.reply(409, {"error": "事件内容冲突"}); return
                # 静音 / 关机时段里收到的：照常入库，但标上时段、不推送不转发（时段结束时发一条汇总）。
                sms_quiet = device_quiet(voice_root, device)[1] if not old else None
                if not old:
                    db.execute("INSERT INTO messages(id,number,body,direction,status,created_at,device_id,owner_id,quiet) "
                               "VALUES(?,?,?,?,?,?,?,?,?)",
                               (event, number, body, "inbound", "received",
                                datetime.now(timezone.utc).isoformat(), device, self.user_id, sms_quiet))
                    db.execute("INSERT INTO incoming_metadata VALUES (?,?,?)", (event, raw_number, source_time))
                db.commit()
                if not old and not sms_quiet:
                    # 只有设备自己发不了 TG（事件里 tg=0）时 VPS 才代发：
                    # 设备能直连时它自己发得更快，代发只会造成重复。
                    # 按这台设备的权威归属投递到该账号自己的 bot；
                    # 未认领设备（owner None）不排任何 TG。
                    if self.user_id is not None and device_wants_relay(db, data, device):
                        enqueue_telegram(voice_root, event,
                                         sms_telegram_text(number, body, source_time,
                                                           own_number(data), device_info_line(data),
                                                           relay_gateway(db, device)),
                                         self.user_id)
                    # 手机不在线（没在轮询）时推一条；在线则由 App 的本地通知负责。
                    notify_push(db, path, self.user_id, "新短信 · " + number,
                                notification_body(body), event, voice_root=voice_root)
                self.reply(200, dict(ok=True))
            elif self.path == "/v1/device/call":
                event = data.get("id")
                if not isinstance(event, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,100}", event):
                    raise ValueError()
                number = data.get("number")
                if not isinstance(number, str) or not 0 < len(number) <= 80 or any(ord(c)<32 for c in number):
                    raise ValueError()
                # 号码归一化：与 /v1/device/incoming 完全一致（北美 10/11 位补 +1）
                if data.get("region") == "NANP":
                    if re.fullmatch(r"[2-9][0-9]{2}[2-9][0-9]{6}", number): number = "+1" + number
                    elif re.fullmatch(r"1[2-9][0-9]{2}[2-9][0-9]{6}", number): number = "+" + number
                direction = data.get("direction", "incoming")
                if direction not in ("incoming", "outgoing"):
                    raise ValueError()
                state = data.get("state")
                if state not in ("ringing", "answered", "ended", "missed"):
                    raise ValueError()
                source_time = data.get("source_time", "")
                if not isinstance(source_time, str) or len(source_time) > 80:
                    raise ValueError()
                # 与短信同样：事件 id 前缀设备号（设备 1 仍沿用旧前缀）。
                event = ("device:" if device == 1 else "device:%d:" % device) + event
                old = db.execute("SELECT * FROM calls WHERE id=?", (event,)).fetchone()
                if old and (old["number"] != number or old["direction"] != direction):
                    self.reply(409, {"error": "通话事件内容冲突"}); return
                if old and old["state"] in ("ended", "missed") and old["state"] != state:
                    self.reply(409, {"error": "终态不能再改变"}); return
                if old:
                    if old["state"] != state or (source_time and old["source_time"] != source_time):
                        db.execute("UPDATE calls SET state=?, source_time=? WHERE id=?",
                                   (state, source_time or old["source_time"], event))
                else:
                    # 来电落在静音 / 关机时段里：标上时段（App 里显示「静音期间」），下面不推送、不转发 TG。
                    call_quiet = device_quiet(voice_root, device)[1] if direction == "incoming" else None
                    db.execute("INSERT INTO calls(id,number,direction,state,source_time,created_at,device_id,owner_id,quiet) "
                               "VALUES (?,?,?,?,?,?,?,?,?)",
                               (event, number, direction, state, source_time,
                                datetime.now(timezone.utc).isoformat(), device, self.user_id, call_quiet))
                db.commit()
                quiet_row = db.execute("SELECT quiet FROM calls WHERE id=?", (event,)).fetchone()
                call_quiet = quiet_row["quiet"] if quiet_row else None
                # 只在「来电方向 + 三种关键状态」通知，并且**只在设备自己发不了 TG 时**
                # （事件里 tg=0）才由 VPS 代发；用「事件 id + 状态」当 outbox 主键，同一状态重复上报会去重。
                # 同上：投递到设备所属账号自己的 bot。
                if direction == "incoming" and state in ("ringing", "ended", "missed") and not call_quiet \
                        and self.user_id is not None and device_wants_relay(db, data, device):
                    enqueue_telegram(voice_root, event + "#" + state,
                                     call_telegram_text(number, state, source_time,
                                                        own_number(data), device_info_line(data),
                                                        relay_gateway(db, device)),
                                     self.user_id)
                if direction == "incoming" and state == "ringing" and not call_quiet \
                        and not (old and old["state"] == "ringing"):
                    voip_tokens = push_tokens_for(db, self.user_id, "voip")
                    if voip_tokens and apns.configured():
                        apns.enqueue_voip(voip_tokens, number, event,
                                          on_dead=lambda dead: drop_push_tokens(path, dead, voice_root),
                                          device=device)
                    else:
                        notify_push(db, path, self.user_id, "来电 · " + number,
                                    "SimVoice SIM 收到来电，正在响铃", event,
                                    respect_app_setting=False, voice_root=voice_root)
                pass
                self.reply(200, dict(ok=True))
            elif self.path == "/v1/device/notify":
                tag = data.get("tag")
                if not isinstance(tag, str) or not re.fullmatch(r"#[A-Za-z0-9_]{1,40}", tag):
                    raise ValueError()
                ident = data.get("id")
                if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,100}", ident):
                    raise ValueError()
                if self.user_id is not None and device_wants_relay(db, data, device):
                    enqueue_telegram(voice_root, "device:" + ident,
                                     keepalive_telegram_text(tag, data, relay_gateway(db, device)),
                                     self.user_id)
                self.reply(200, dict(ok=True))
            else:
                self.reply(404, {"error": "接口不存在"})
    return API

if __name__ == "__main__":
    token = os.environ.get("SIMVOICE_APP_TOKEN", "")
    if len(token) < 32:
        raise SystemExit("请设置至少32字符的 SIMVOICE_APP_TOKEN")
    device_token = os.environ.get("SIMVOICE_DEVICE_TOKEN", "")
    if len(device_token) < 32 or device_token == token:
        raise SystemExit("设备密钥必须独立，至少32字符")
    site_config.require_configured()
    os.umask(0o077)
    path = os.environ.get("SIMVOICE_APP_DB", "simvoice.sqlite3")
    owner_id = init(path)
    # 把旧的单设备密钥登记成设备 1（幂等；已登记过就原样不动）。
    register_legacy_device(path, device_token)
    # 开机按数据库全量渲染一次 SIP 端点：库里有、配置里没有的端点（曾经 3002 就这样漏了）开机就补上；
    # 分机号迁移（10001…）也靠这一次生效。内容没变且已应用过就什么都不做。
    write_asterisk(path)
    voice_account = None
    voice_path = os.environ.get("SIMVOICE_VOICE_CONFIG")
    if voice_path:
        with open(voice_path) as source:
            voice_account = json.load(source)
        if (set(voice_account) != {"host", "port", "username", "password"}
                or voice_account["host"] != VOICE_ROUTES["us1"]
                or voice_account["port"] != SITE["sip_port"] or voice_account["username"] != ADMIN_SIP_ENDPOINT
                or not isinstance(voice_account["password"], str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", voice_account["password"])):
            raise SystemExit("Invalid voice configuration")
    voice_root=os.environ.get('SIMVOICE_VOICE_ROOT')
    # 升级包目录：manifest.json + 量产 .bin。目录不存在时一律「暂无升级包」，不影响其他功能。
    firmware_dir = os.environ.get("SIMVOICE_FIRMWARE_DIR", "/var/lib/simvoice/firmware")
    FIRMWARE_DIR = firmware_dir
    if voice_root:
        voice_storage.init(voice_root,DEFAULTS)
        try:
            write_policy(path, voice_root, owner_id)
        except Exception as error:
            print("startup: write_policy failed (sender will fail-closed until retry): %s" % error)
        try:
            migrate_device_settings_stamp(path, voice_root)
        except Exception as error:
            print("startup: device settings stamp failed: %s" % type(error).__name__)
        try:
            if backfill_recording_owners(path, voice_root):
                print("startup: recording owners backfilled")
        except Exception as error:
            print("startup: recording owner backfill failed: %s" % type(error).__name__)
    write_asterisk(path)
    threading.Thread(target=account_purge_loop, args=(path, voice_root, owner_id), daemon=True).start()
    threading.Thread(target=registration_watch_loop, args=(path,), daemon=True).start()
    threading.Thread(target=quiet_watch_loop, args=(path, voice_root), daemon=True).start()
    threading.Thread(target=relay_watch_loop, args=(path, voice_root, owner_id), daemon=True).start()
    try:
        LINK_HUB = device_link.LinkHub(path)
        LINK_HUB.target = sip_target   # 长连接推送的线路也要考虑阿里云中转（含中转机掉线时自动直连）
        LINK_HUB.start()
    except OSError as error:
        # 起不来也不影响现有功能：设备拿不到票据，继续长轮询。
        print("startup: device link disabled: %s" % error)
    print("SMS API: http://127.0.0.1:8787; HTTPS proxy required")
    ThreadingHTTPServer(("127.0.0.1", 8787), handler(path, token, device_token, voice_account, voice_root, owner_id, firmware_dir)).serve_forever()

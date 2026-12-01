"""第三方转发：企业微信、Server酱（个人微信）、飞书、钉钉、邮箱、自定义 POST。

转发在服务器做，不在设备上做，所以和板子型号、联网方式都无关。
入队只写本地库（转写进程没有网络，也能调用）；真正的网络请求只在 tg_notify.py 的发送进程里。
每个账号各用各的配置，配置和待发内容都在注销账户时清除。接口绝不返回密钥。
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import re
import smtplib
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

ATTEMPTS = 3
SEND_LIMIT_PER_RUN = 50
SENT_KEEP_SECONDS = 7 * 86400
MAX_KEYWORDS = 20
MAX_KEYWORD_LENGTH = 40
UNSAFE_REGEX = re.compile(r"\\[1-9]|\(\?[=!<]|\([^)]*[+*{][^)]*\)\s*[+*{?]")
EMAIL_RE = re.compile(r"[^@\s,;<>]{1,64}@[^@\s,;<>]{1,190}")
HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.\-]{0,251}[A-Za-z0-9])?")

# 只允许发到各平台的官方地址：这台服务器有内网权限，不能替别人请求任意 URL。
WEBHOOK_HOSTS = {
    "wecom": ("qyapi.weixin.qq.com",),
    "feishu": ("open.feishu.cn", "open.larksuite.com"),
    "dingtalk": ("oapi.dingtalk.com",),
}
# 各平台单条消息的字节上限（留一点余量）。
BYTE_LIMITS = {"wecom": 2000, "serverchan": 30000, "feishu": 20000, "dingtalk": 18000, "email": 60000,
               "custom": 30000}
MATCH_LIMIT = 2000  # 正则只匹配消息开头这一段，防止超长短信拖慢发送进程
REGEX_TIMEOUT = 0.5  # 用户正则在独立进程里匹配，超时直接杀掉、算不匹配
_REGEX_WORKER = (
    "import json,re,sys\n"
    "d=json.load(sys.stdin)\n"
    "sys.stdout.write('1' if re.compile(d['p'], re.IGNORECASE).search(d['t']) else '0')\n"
)


def regex_search(pattern, text, timeout=REGEX_TIMEOUT):
    """在独立进程里跑用户正则。UNSAFE_REGEX 挡不住所有会回溯爆炸的写法（例如有歧义的重复分支），
    放在主进程里一条短信就能拖住整个服务；这里超时就杀掉子进程、按不匹配处理。"""
    try:
        done = subprocess.run([sys.executable, "-I", "-c", _REGEX_WORKER],
                              input=json.dumps({"p": pattern, "t": text}), capture_output=True,
                              text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        print("notify regex timeout; treated as no match")
        return False
    except OSError:
        return False
    return done.returncode == 0 and done.stdout == "1"
# 每个渠道的字段；secret=True 的只存不返回，保存时留空表示不修改。
FIELDS = {
    "wecom": {"webhook": dict(secret=True, required=True)},
    "serverchan": {"send_key": dict(secret=True, required=True)},
    "feishu": {"webhook": dict(secret=True, required=True), "secret": dict(secret=True, required=False)},
    "dingtalk": {"webhook": dict(secret=True, required=True), "secret": dict(secret=True, required=False)},
    "email": {"host": dict(secret=False, required=True), "port": dict(secret=False, required=True),
              "username": dict(secret=False, required=True), "password": dict(secret=True, required=True),
              "mail_from": dict(secret=False, required=True), "mail_to": dict(secret=False, required=True)},
    "custom": {"url": dict(secret=True, required=True), "body": dict(secret=False, required=False)},
}
CHANNELS = tuple(FIELDS)


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS notify_channel (
        owner_id INTEGER NOT NULL, channel TEXT NOT NULL, config TEXT NOT NULL DEFAULT '{}',
        enabled INTEGER NOT NULL DEFAULT 0, keywords TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(owner_id, channel))""")
    db.execute("""CREATE TABLE IF NOT EXISTS notify_outbox (
        id TEXT NOT NULL, channel TEXT NOT NULL, owner_id INTEGER NOT NULL, message TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL, sent_at REAL, error TEXT NOT NULL DEFAULT '', PRIMARY KEY(id, channel))""")


# ------------------------------------------------------------------ 校验
def webhook_url(channel, value):
    """校验 webhook：必须是该平台官方域名的 HTTPS 地址。"""
    if not isinstance(value, str) or len(value) > 512:
        raise ValueError("Webhook 地址无效")
    parts = urllib.parse.urlsplit(value.strip())
    if parts.scheme != "https" or parts.hostname not in WEBHOOK_HOSTS[channel] or parts.port not in (None, 443) \
            or parts.username or parts.password:
        raise ValueError("Webhook 地址要用平台提供的 HTTPS 地址")
    return value.strip()


def custom_url(value):
    """自定义地址：必须 HTTPS。是不是公网地址在发送时再查，因为域名解析结果会变。"""
    parts = urllib.parse.urlsplit(value)
    if len(value) > 512 or parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("地址要用 HTTPS")
    return value


def custom_body(value):
    """自定义内容：JSON 模板，{msg} 会替换成消息。留空时发 {"message": 消息}。"""
    if not value:
        return ""
    if len(value) > 2000 or "{msg}" not in value:
        raise ValueError("内容模板要包含 {msg}，最长 2000 字")
    try:
        json.loads(value.replace("{msg}", "x"))
    except ValueError:
        raise ValueError("内容模板要是合法的 JSON")
    return value


def normalize_config(channel, submitted, existing):
    """合并并校验配置。留空的密钥沿用旧值。返回完整配置。"""
    if channel not in FIELDS:
        raise ValueError("不支持这个渠道")
    if not isinstance(submitted, dict) or set(submitted) - set(FIELDS[channel]):
        raise ValueError("配置字段无效")
    config = {}
    for name, rule in FIELDS[channel].items():
        value = submitted.get(name, "")
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str):
            raise ValueError("配置字段无效")
        value = value.strip()
        if not value and rule["secret"]:
            value = existing.get(name, "")
        if not value and rule["required"]:
            raise ValueError("请填写完整")
        config[name] = value
    if channel in WEBHOOK_HOSTS:
        config["webhook"] = webhook_url(channel, config["webhook"])
    if channel == "custom":
        config["url"] = custom_url(config["url"])
        config["body"] = custom_body(config["body"])
    if channel == "serverchan" and not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", config["send_key"]):
        raise ValueError("SendKey 格式不对")
    if channel == "email":
        if not HOST_RE.fullmatch(config["host"]):
            raise ValueError("SMTP 服务器地址无效")
        if config["port"] not in ("465", "587"):
            raise ValueError("SMTP 端口只支持 465 或 587")
        if not EMAIL_RE.fullmatch(config["mail_from"]) or not EMAIL_RE.fullmatch(config["mail_to"]):
            raise ValueError("邮箱地址无效")
        if len(config["username"]) > 190 or len(config["password"]) > 256:
            raise ValueError("账号或授权码太长")
    return config


def normalize_keywords(value):
    """关键词：逗号或换行分隔，空表示全部转发。/内容/ 表示正则，正则里的逗号要改用换行分隔。"""
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        raise ValueError("关键词无效")
    words = []
    for line in value.split("\n"):
        line = line.strip()
        if len(line) > 2 and line.startswith("/") and line.endswith("/"):
            words.append(line)
        else:
            words += [w.strip() for w in re.split(r"[,，]", line) if w.strip()]
    if len(words) > MAX_KEYWORDS or any(len(w) > MAX_KEYWORD_LENGTH for w in words):
        raise ValueError("关键词最多 20 个，每个不超过 40 字")
    for word in words:
        if len(word) > 2 and word.startswith("/") and word.endswith("/"):
            safe_regex(word[1:-1])
    return "\n".join(words)


def safe_regex(pattern):
    """这是多用户服务器：拒绝可能卡死的写法（量词套量词、反向引用、环视）。"""
    if UNSAFE_REGEX.search(pattern):
        raise ValueError("正则太复杂，请去掉嵌套重复、反向引用和环视")
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        raise ValueError("正则写法不对")


def matches(keywords, message):
    words = [w for w in (keywords or "").split("\n") if w]
    if not words:
        return True
    lowered = message.lower()
    for word in words:
        if len(word) > 2 and word.startswith("/") and word.endswith("/"):
            try:
                safe_regex(word[1:-1])
            except ValueError:
                continue
            if regex_search(word[1:-1], message[:MATCH_LIMIT]):
                return True
        elif word.lower() in lowered:
            return True
    return False


def public_host(host, label="SMTP 服务器"):
    """用户能填任意地址的渠道，都必须是公网地址：不能让服务器去连内网。"""
    try:
        addresses = socket.getaddrinfo(host, None)
    except OSError:
        raise ValueError("找不到%s" % label)
    for item in addresses:
        if not ipaddress.ip_address(item[4][0].split("%")[0]).is_global:
            raise ValueError("%s不能是内网地址" % label)


def mask(value):
    if not value:
        return ""
    return "••••" + value[-4:] if len(value) > 8 else "••••"


# ------------------------------------------------------------------ 账号配置
def list_channels(db, owner_id):
    """给 App 的列表：密钥只给掩码。"""
    rows = {row["channel"]: row for row in db.execute(
        "SELECT channel,config,enabled,keywords FROM notify_channel WHERE owner_id=?", (int(owner_id),))}
    items = []
    for channel, fields in FIELDS.items():
        row = rows.get(channel)
        config = json.loads(row["config"]) if row else {}
        items.append(dict(channel=channel, enabled=bool(row and row["enabled"]),
                          configured=bool(config), keywords=(row["keywords"] if row else "").replace("\n", ", "),
                          values={k: config.get(k, "") for k, r in fields.items() if not r["secret"]},
                          masked={k: mask(config.get(k, "")) for k, r in fields.items() if r["secret"]}))
    return items


def get_config(db, owner_id, channel):
    row = db.execute("SELECT config FROM notify_channel WHERE owner_id=? AND channel=?",
                     (int(owner_id), channel)).fetchone()
    return json.loads(row["config"]) if row else {}


def save_channel(db, owner_id, channel, enabled, keywords, submitted):
    if type(enabled) is not bool:
        raise ValueError("开关无效")
    config = normalize_config(channel, submitted, get_config(db, owner_id, channel))
    db.execute("INSERT INTO notify_channel(owner_id,channel,config,enabled,keywords,updated_at) VALUES(?,?,?,?,?,?) "
               "ON CONFLICT(owner_id,channel) DO UPDATE SET config=excluded.config,enabled=excluded.enabled,"
               "keywords=excluded.keywords,updated_at=excluded.updated_at",
               (int(owner_id), channel, json.dumps(config), int(enabled), normalize_keywords(keywords), time.time()))


def delete_channel(db, owner_id, channel):
    if channel not in FIELDS:
        raise ValueError("不支持这个渠道")
    db.execute("DELETE FROM notify_channel WHERE owner_id=? AND channel=?", (int(owner_id), channel))
    db.execute("DELETE FROM notify_outbox WHERE owner_id=? AND channel=?", (int(owner_id), channel))


# ------------------------------------------------------------------ 入队（无网络）
def enqueue(db, ident, text, owner_id):
    """给这个账号启用的渠道各排一条。同一事件重复上报不会重复排队。"""
    if owner_id is None:
        return
    init(db)
    rows = db.execute("SELECT channel,keywords FROM notify_channel WHERE owner_id=? AND enabled=1",
                      (int(owner_id),)).fetchall()
    for row in rows:
        if matches(row["keywords"], text):
            db.execute("INSERT OR IGNORE INTO notify_outbox(id,channel,owner_id,message,created_at) VALUES(?,?,?,?,?)",
                       (ident, row["channel"], int(owner_id), text, time.time()))


# ------------------------------------------------------------------ 发送
def clip(channel, message):
    limit = BYTE_LIMITS[channel]
    raw = message.encode()
    if len(raw) <= limit:
        return message
    return raw[:limit].decode("utf-8", "ignore") + "…（内容过长，已截断）"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟随跳转：否则校验过的地址可以再跳到内网。"""

    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def post_json(url, body):
    request = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with OPENER.open(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8", "replace") or "{}")


def platform_error(reply, *keys):
    """平台返回 200 也可能失败，要看业务错误码。"""
    for key in keys:
        code = reply.get(key)
        if code not in (None, 0):
            return "平台返回错误 %s" % code
    return None


def send_wecom(config, message):
    reply = post_json(config["webhook"], {"msgtype": "text", "text": {"content": message}})
    return platform_error(reply, "errcode")


def send_serverchan(config, message):
    title = message.split("\n", 1)[0][:32] or "SimVoice"
    url = "https://sctapi.ftqq.com/%s.send" % urllib.parse.quote(config["send_key"], safe="")
    reply = post_json(url, {"title": title, "desp": message})
    return platform_error(reply, "code")


def send_feishu(config, message, now=None):
    body = {"msg_type": "text", "content": {"text": message}}
    if config.get("secret"):
        stamp = str(int(now if now is not None else time.time()))
        # 飞书的算法：时间戳 + 换行 + 密钥 作为 HMAC 的 key，消息体为空。
        sign = hmac.new(("%s\n%s" % (stamp, config["secret"])).encode(), b"", hashlib.sha256).digest()
        body.update(timestamp=stamp, sign=base64.b64encode(sign).decode())
    reply = post_json(config["webhook"], body)
    return platform_error(reply, "code", "StatusCode")


def send_dingtalk(config, message, now=None):
    url = config["webhook"]
    if config.get("secret"):
        stamp = str(int((now if now is not None else time.time()) * 1000))
        sign = hmac.new(config["secret"].encode(), ("%s\n%s" % (stamp, config["secret"])).encode(),
                        hashlib.sha256).digest()
        joiner = "&" if "?" in url else "?"
        url += "%stimestamp=%s&sign=%s" % (joiner, stamp, urllib.parse.quote(base64.b64encode(sign).decode(), safe=""))
    reply = post_json(url, {"msgtype": "text", "text": {"content": message}})
    return platform_error(reply, "errcode")


def send_custom(config, message):
    parts = urllib.parse.urlsplit(config["url"])
    public_host(parts.hostname, "这个地址")
    if config.get("body"):
        # 先转成 JSON 字符串再替换，消息里的引号和换行才不会破坏模板。
        raw = config["body"].replace("{msg}", json.dumps(message, ensure_ascii=False)[1:-1])
    else:
        raw = json.dumps({"message": message}, ensure_ascii=False)
    request = urllib.request.Request(config["url"], data=raw.encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with OPENER.open(request, timeout=15):
        return None


def send_email(config, message):
    public_host(config["host"])
    mail = EmailMessage()
    mail["Subject"] = message.split("\n", 1)[0][:60] or "SimVoice"
    mail["From"] = config["mail_from"]
    mail["To"] = config["mail_to"]
    mail.set_content(message)
    context = ssl.create_default_context()
    port = int(config["port"])
    if port == 465:
        with smtplib.SMTP_SSL(config["host"], port, timeout=20, context=context) as server:
            server.login(config["username"], config["password"])
            server.send_message(mail)
    else:
        with smtplib.SMTP(config["host"], port, timeout=20) as server:
            server.starttls(context=context)
            server.login(config["username"], config["password"])
            server.send_message(mail)
    return None


SENDERS = {"wecom": send_wecom, "serverchan": send_serverchan, "feishu": send_feishu,
           "dingtalk": send_dingtalk, "email": send_email, "custom": send_custom}


def deliver(channel, config, message):
    """发一条。成功返回 None；失败返回一句不含密钥的说明。"""
    try:
        return SENDERS[channel](config, clip(channel, message))
    except ValueError as error:
        return str(error)
    except smtplib.SMTPAuthenticationError:
        return "邮箱账号或授权码不对"
    except smtplib.SMTPException:
        return "邮件发送失败"
    except urllib.error.HTTPError as error:
        return "平台返回 HTTP %s" % error.code
    except (urllib.error.URLError, OSError):
        return "连不上对方服务器"
    except Exception as error:
        return "发送失败（%s）" % type(error).__name__


def run(connection, allowed):
    """发送排队的消息。connection() 给数据库连接，allowed(owner_id) 判断账户是否还能发。"""
    with connection() as db:
        init(db)
        # 发到一半进程挂了：对方可能已收到，不重发。
        db.execute("UPDATE notify_outbox SET status='unknown',message='' WHERE status='sending'")
        db.execute("DELETE FROM notify_outbox WHERE status!='queued' AND created_at<?",
                   (time.time() - SENT_KEEP_SECONDS,))
        rows = [dict(row) for row in db.execute(
            "SELECT o.id,o.channel,o.owner_id,o.message,c.config,c.enabled FROM notify_outbox o "
            "LEFT JOIN notify_channel c ON c.owner_id=o.owner_id AND c.channel=o.channel "
            "WHERE o.status='queued' ORDER BY o.created_at LIMIT ?", (SEND_LIMIT_PER_RUN,))]
    for row in rows:
        key = (row["id"], row["channel"])
        if not row["enabled"] or not allowed(row["owner_id"]):
            with connection() as db:
                db.execute("DELETE FROM notify_outbox WHERE id=? AND channel=? AND status='queued'", key)
            continue
        with connection() as db:
            db.execute("UPDATE notify_outbox SET status='sending' WHERE id=? AND channel=?", key)
        error = deliver(row["channel"], json.loads(row["config"]), row["message"])
        with connection() as db:
            # 发完就清掉正文：短信内容不在转发队列里多留。
            if error is None:
                db.execute("UPDATE notify_outbox SET status='sent',sent_at=?,error='',message='' "
                           "WHERE id=? AND channel=?", (time.time(),) + key)
            else:
                db.execute("UPDATE notify_outbox SET attempts=attempts+1,error=?,"
                           "status=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'queued' END,"
                           "message=CASE WHEN attempts+1>=? THEN '' ELSE message END WHERE id=? AND channel=?",
                           (error, ATTEMPTS, ATTEMPTS) + key)

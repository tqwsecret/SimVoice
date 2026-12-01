"""APNs（苹果推送）发送器 —— 只用标准库 + 系统里的 `openssl` / `curl`。

为什么是 curl：Python 标准库没有 HTTP/2，而 APNs 只收 HTTP/2。服务器上的 curl 带 nghttp2，
所以用 `curl --http2` 就够，不需要 pip 安装任何东西（保持服务端「纯标准库」的部署方式）。

鉴权用「令牌认证」（.p8 密钥，推荐方式）：
  · 需要你在 developer.apple.com → Keys 里创建一把 **Apple Push Notifications service (APNs)** 密钥，
    下载的 .p8 只给一次；
  · 服务器用 openssl 做 ES256（JWT）签名，再拿这个 JWT 调 APNs。
环境变量（写进 /etc/simvoice.env）：
  SIMVOICE_APNS_KEY=/etc/simvoice-apns/AuthKey_REDACTEDXX.p8
  SIMVOICE_APNS_KEY_ID=REDACTEDXX          # 创建密钥时就显示（10 位）
  SIMVOICE_APNS_TEAM_ID=<Apple 团队 ID>         # 你的开发者 Team ID
  SIMVOICE_APNS_TOPIC=<App 的 bundle id>    # 可省略，默认取统一配置
没配置这些变量时，本模块**什么都不做**（不推送、不报错），其它功能完全不受影响。
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import threading
import time

from site_config import SITE

TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_TOPIC = SITE["apns_topic"]
JWT_LIFETIME = 45 * 60          # 苹果要求「不要超过 1 小时」，留点余量
_lock = threading.Lock()
_cache = {}                     # (key,key_id,team) -> (jwt, issued_at)

def config():
    """返回配置 dict；没配全或密钥文件不存在时返回 None。"""
    key = os.environ.get("SIMVOICE_APNS_KEY", "")
    key_id = os.environ.get("SIMVOICE_APNS_KEY_ID", "")
    team = os.environ.get("SIMVOICE_APNS_TEAM_ID", "")
    if not key or not key_id or not team or not os.path.isfile(key):
        return None
    return dict(key=key, key_id=key_id, team=team,
                topic=os.environ.get("SIMVOICE_APNS_TOPIC", DEFAULT_TOPIC))

def configured() -> bool:
    return config() is not None

def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

def _der_to_raw(der: bytes) -> bytes:
    """把 openssl 输出的 DER（SEQUENCE{r,s}）转成 JWT 需要的 64 字节 r||s。"""
    def read_length(buf, index):
        first = buf[index]
        index += 1
        if first < 0x80:
            return first, index
        count = first - 0x80
        return int.from_bytes(buf[index:index + count], "big"), index + count

    if not der or der[0] != 0x30:
        raise ValueError("签名格式不对")
    _, index = read_length(der, 1)
    if der[index] != 0x02:
        raise ValueError("签名格式不对")
    length, index = read_length(der, index + 1)
    r = der[index:index + length]
    index += length
    if der[index] != 0x02:
        raise ValueError("签名格式不对")
    length, index = read_length(der, index + 1)
    s = der[index:index + length]
    # DER 的 INTEGER 可能带 0x00 前导，去掉后左补到 32 字节。
    r = r.lstrip(b"\x00").rjust(32, b"\x00")
    s = s.lstrip(b"\x00").rjust(32, b"\x00")
    if len(r) != 32 or len(s) != 32:
        raise ValueError("签名长度不对")
    return r + s

def _jwt(cfg):
    """生成（并缓存 45 分钟）APNs 用的 ES256 JWT；失败返回 None。"""
    cache_key = (cfg["key"], cfg["key_id"], cfg["team"])
    now = int(time.time())
    with _lock:
        cached = _cache.get(cache_key)
        if cached and now - cached[1] < JWT_LIFETIME:
            return cached[0]
    header = _b64(json.dumps({"alg": "ES256", "kid": cfg["key_id"]},
                             separators=(",", ":")).encode())
    claims = _b64(json.dumps({"iss": cfg["team"], "iat": now},
                             separators=(",", ":")).encode())
    signing_input = (header + "." + claims).encode()
    try:
        done = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", cfg["key"], "-binary"],
            input=signing_input, capture_output=True, timeout=10)
        if done.returncode != 0:
            return None
        token = header + "." + claims + "." + _b64(_der_to_raw(done.stdout))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    with _lock:
        _cache[cache_key] = (token, now)
    return token

def _push_one(token, payload, cfg, production, push_type="alert", topic=None):
    """发一条。返回 (HTTP 状态码, 苹果给的 reason)；异常时返回 (0, "")。"""
    jwt = _jwt(cfg)
    if not jwt:
        return 0, ""
    host = "api.push.apple.com" if production else "api.sandbox.push.apple.com"
    command = [
        "curl", "--http2", "-s", "-m", "10", "-X", "POST",
        "-w", "\n%{http_code}",
        "-H", "authorization: bearer " + jwt,
        "-H", "apns-topic: " + (topic or cfg["topic"]),
        "-H", "apns-push-type: " + push_type,
        "-H", "apns-priority: 10",
        "-H", "content-type: application/json",
        "--data-binary", "@-",
        "https://%s/3/device/%s" % (host, token),
    ]
    try:
        done = subprocess.run(command,
                              input=json.dumps(payload, ensure_ascii=False).encode(),
                              capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return 0, ""
    text = (done.stdout or b"").decode("utf-8", "replace").strip()
    body, _, status_text = text.rpartition("\n")
    try:
        status = int(status_text.strip())
    except ValueError:
        return 0, ""
    reason = ""
    if body:
        try:
            reason = json.loads(body).get("reason", "")
        except ValueError:
            reason = ""
        except AttributeError:
            reason = ""
    return status, reason

def _deliver(tokens, payload, on_dead, push_type="alert", topic=None):
    cfg = config()
    if not cfg:
        return
    dead = []
    for token in tokens:
        status, reason = _push_one(token, payload, cfg, production=True,
                                   push_type=push_type, topic=topic)
        if status == 200:
            continue
        if status == 410 or reason == "Unregistered":
            dead.append(token)
            continue
        # 开发构建（Xcode 直装）拿到的是 sandbox token，生产网关会回 BadDeviceToken；
        # 反过来也一样。所以失败一次后换另一个环境再试，两边都不行就先留着，等下次。
        status2, reason2 = _push_one(token, payload, cfg, production=False,
                                     push_type=push_type, topic=topic)
        if status2 == 200:
            continue
        if status2 == 410 or reason2 == "Unregistered":
            dead.append(token)
    if dead and on_dead:
        try:
            on_dead(dead)
        except Exception:
            pass

def enqueue(tokens, title, body, ident=None, on_dead=None, background=True):
    """异步推送（每条单独一个线程，失败不影响请求处理）。没配置密钥时直接返回。"""
    tokens = [token for token in (tokens or []) if isinstance(token, str) and TOKEN_RE.fullmatch(token)]
    if not tokens or not configured():
        return
    payload = {"aps": {"alert": {"title": title, "body": body}, "sound": "default"}}
    if ident:
        payload["id"] = ident
    if not background:
        _deliver(tokens, payload, on_dead)
        return
    thread = threading.Thread(target=_deliver, args=(tokens, payload, on_dead), daemon=True)
    thread.start()

def enqueue_voip(tokens, number, ident=None, reason=None, on_dead=None, device=None):
    """ VoIP 推送：把被系统挂起 / 被杀掉的 App 直接唤醒。

    和普通推送有三处必须不同，苹果是硬性要求（写错会被 APNs 拒收）：
      · topic 必须是 `<App 的 bundle id>.voip`（普通推送是 bundle id 本身）；
      · apns-push-type 必须是 voip（普通推送是 alert）；
      · 收到推送后 App 必须立刻用 CallKit 报告一通来电，否则系统会杀掉 App 并停发后续推送。
    payload 只放业务字段（号码 + 事件 id），不放大标题/正文——界面由 CallKit 自己画。
    【来电取消 2026-10-31】reason="ended" 表示这通电话已被接听/挂断/未接：
    App 收到后按事件 id 收起还在响铃的系统来电界面，而不是再报一通新来电。
    只发给注册时声明支持取消的 token（老版本不认 reason，会把它当成新来电）。
    """
    tokens = [token for token in (tokens or []) if isinstance(token, str) and TOKEN_RE.fullmatch(token)]
    if not tokens or not configured():
        return
    cfg = config()
    payload = {"number": number, "id": ident or ""}
    if device is not None:
        payload["device"] = device
    if reason:
        payload["reason"] = reason
    thread = threading.Thread(target=_deliver,
                              args=(tokens, payload, on_dead),
                              kwargs={"push_type": "voip", "topic": cfg["topic"] + ".voip"},
                              daemon=True)
    thread.start()

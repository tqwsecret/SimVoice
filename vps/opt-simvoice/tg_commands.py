#!/usr/bin/python3
"""Telegram 指令轮询器（方案A 的第二步：TG 指令方向）。

背景：大陆设备连不上 api.telegram.org，所以设备侧的 `telegram_sms.lua` 在「中继模式」下会停止
轮询 Telegram；改由本脚本在 VPS 上取回指令，塞进设备**已有的**命令队列（messages 表 status='queued'），
设备照旧通过 `/v1/device/poll` 领取、用 `/v1/device/result` 回报，最后由本脚本把结果回一条到 TG。

**谁拥有 Telegram（互斥，不能两边同时轮询）**
- 设备能直连（`device.tg_direct = 1`）→ 设备自己处理指令，本脚本**一行都不碰** getUpdates，直接退出。
- 设备连不上（`tg_direct = 0`）→ 由本脚本轮询；设备侧同时停止 getUpdates（只用 getMe 探测恢复），
  所以不存在两边抢同一条 update（Telegram 的 offset 也保证同一条只会被消费一次）。

**游标同步（防止模式切换时重复执行）**
本脚本每消费一段 update 就把新 offset 写进 `tg_state`；服务端在 `/v1/device/poll` 的响应里带上
`tg_cursor`，设备把它存进自己的 fskv 游标。这样设备切回直连时不会把已经执行过的指令再执行一遍。
"""
import json, os, re, sqlite3, time, urllib.error, urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone

KEY = "simvoice-tg-commands"   # 状态表里的标记，避免和其它模块抢同名表

@contextmanager
def connect(path):
    # 不再用 `with db` 把整个轮询周期包进一个事务：
    # 曾经 init() 的 INSERT 隐式开启写事务，随后 getUpdates 长轮询约 10 秒一直握着写锁，
    # timer 每 10 秒拉起一轮、轮与轮几乎无缝 → sms.sqlite3 写锁长期被占 →
    # 主服务所有写操作（登录写会话、last_seen 等）全部 database is locked，App 被踢回登录页。
    # 现在：各处写完立即显式 commit（见 init/handle/report_results），写锁只持有毫秒级；
    # 万一中途崩溃，连接关闭时未提交的变更自动回滚，原子性不受影响。
    # timeout 10→30：等其它写者的短事务更从容（锁现在以毫秒计，30 秒足够）。
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        yield db
    finally:
        db.close()

def init(db):
    # offset 是 TG 的 update_id 游标；created/notified 记录「本脚本排出去的指令」和「结果是否已回 TG」。
    # bot 记录「这个游标属于哪个机器人」：update_id 是每个 bot 自己的序列，换 bot 必须清零游标。
    db.executescript('''
    CREATE TABLE IF NOT EXISTS tg_state(id INTEGER PRIMARY KEY, offset INTEGER NOT NULL DEFAULT 0, bot TEXT);
    CREATE TABLE IF NOT EXISTS tg_state_account(owner_id INTEGER PRIMARY KEY, offset INTEGER NOT NULL DEFAULT 0, bot TEXT);
    CREATE TABLE IF NOT EXISTS tg_commands(id TEXT PRIMARY KEY, created REAL NOT NULL, notified REAL);''')
    db.execute("INSERT OR IGNORE INTO tg_state(id,offset) VALUES(1,0)")
    # 老库补 bot 列。补出来是 NULL：代表「不知道这个游标属于谁」，
    # 这种情况下**绝不能**清零游标——否则会把已执行过的更新重新拉回来再发一遍短信。
    for table in ("tg_state", "tg_state_account"):
        if "bot" not in {row[1] for row in db.execute("PRAGMA table_info(%s)" % table)}:
            db.execute("ALTER TABLE %s ADD COLUMN bot TEXT" % table)
    db.commit()

def device_relay_mode(db):
    """设备是不是处在「连不上 TG、需要 VPS 代管」的状态。只有这里是 0，本脚本才动 Telegram。"""
    try:
        row = db.execute("SELECT tg_direct FROM device WHERE id=1").fetchone()
    except sqlite3.OperationalError:
        return False
    return bool(row and row["tg_direct"] == 0)

def api_endpoint():
    """从环境变量里的 sendMessage 地址推出 API 前缀（同一个 bot）。"""
    url = os.environ.get("SIMVOICE_TELEGRAM_API", "")
    if not re.fullmatch(r"https://api\.telegram\.org/bot[0-9A-Za-z:_-]+/sendMessage", url):
        return None
    return url[: -len("sendMessage")]

def chat_id():
    value = os.environ.get("SIMVOICE_TELEGRAM_CHAT_ID", "")
    return value if re.fullmatch(r"-?[0-9]+", value) else None

def bot_key(endpoint):
    """机器人的稳定身份：token 里冒号前的数字 id（换 token 密钥不会变）。取不到返回 None。"""
    match = re.search(r"/bot([0-9]+):[0-9A-Za-z_-]+/", endpoint or "")
    return match.group(1) if match else None

def message_scope(endpoint, state_owner):
    """指令去重用的命名空间。

    【R1 2026-11-01】update_id 是**每个 bot 自己的**序列，不同账户的 bot 完全可能同时给出
    update_id=777。原来用全局 "tg:<update_id>" 当消息主键，第二条就被 INSERT OR IGNORE
    当成重复吞掉，而两个账户的游标照样前进——指令永久丢失。
    现在按「bot 身份 + 账户」分命名空间；endpoint 解析不出 bot id 时（测试/自建网关）退回账户维度。
    """
    key = bot_key(endpoint)
    if key:
        return key
    return "acct%d" % int(state_owner) if state_owner is not None else "global"

def call(endpoint, method, payload, timeout=30):
    """调用 Telegram Bot API。成功返回 result，失败返回 None（错误只记在日志里，不抛）。"""
    request = urllib.request.Request(endpoint + method,
                                     data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode())
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError):
        return None
    return body.get("result") if body.get("ok") else None

def send(text, owner_id=None, root=None):
    """回一条消息给用户。

    【每账号 TG 2026-10-31】owner_id 不为空时用该账号自己的 bot/chat；为空时沿用全局 env
    （管理员未配置账号 bot 的兼容路径）。root 是语音库目录，按账号查配置时必需。
    """
    import tg_notify
    return tg_notify.send(text, owner_id, root) is None

def normalize(raw, mcc):
    """把用户手输的号码整理成 E.164（必须带 +，服务端命令队列只接受这种）。

    与设备侧同一口径：**只允许**数字、开头的 +、以及空格/(/)/-/. 这类分隔符；
    出现字母或其它字符就整条拒绝（绝不静默删字符、绝不猜）。
    大陆卡（MCC 460）下，11 位 1 开头按 +86 补；其余按北美习惯（10 位补 +1）。
    """
    if not isinstance(raw, str):
        return None
    value = raw.strip().replace("（", "(").replace("）", ")")
    if not value or re.search(r"[^0-9+()\-. ]", value):
        return None
    value = re.sub(r"[()\-. ]", "", value)
    if not re.fullmatch(r"\+?[0-9]+", value):
        return None
    digits = value.lstrip("+")
    if not 3 <= len(digits) <= 15:
        return None
    if value.startswith("+"):
        return "+" + digits
    if mcc == "460" and len(digits) == 11 and digits.startswith("1"):
        return "+86" + digits
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return None

def reply_number(reply):
    """从「被回复的那条通知」里取出对方的号码（VPS 自己发的卡片和旧格式都认）。"""
    if not isinstance(reply, dict):
        return None
    text = reply.get("text")
    if not isinstance(text, str):
        return None
    match = re.search(r"(?:发送号码：|发件号码: )([^\n]+)", text)
    return match.group(1).strip() if match else None

def command_device_ref(message):
    """/smsN 里显式指定的设备序号（1 起，按该账号设备列表数）。不是 /smsN 形式返回 None。"""
    text = message.get("text")
    if not isinstance(text, str):
        return None
    match = re.match(r"^/sms(\d{1,4})\s", text)
    return int(match.group(1)) if match else None

def reply_sim_ref(reply):
    """回复卡片里的 SIM 行 → (名字, 稳定设备 id 或 None)。

    新卡片是「SIM：名字（#3）」（【安全 2026-11-02】名字后带稳定 id，同名 SIM 也能精确路由）；
    旧卡片只有「SIM：名字」，id 为 None，调用方按名字兜底（多台同名必须拒发，不能猜）。
    """
    if not isinstance(reply, dict):
        return None, None
    text = reply.get("text")
    if not isinstance(text, str):
        return None, None
    match = re.search(r"^SIM：(.+?)（#(\d+)）\s*$", text, re.M)
    if match:
        return match.group(1).strip(), int(match.group(2))
    match = re.search(r"^SIM：(.+)$", text, re.M)
    return (match.group(1).strip(), None) if match else (None, None)

def parse_command(message, mcc):
    """把一条 TG 消息解析成命令或一段要回给用户的提示。

    返回 (number, content, None) 或 (None, None, 提示文案)。
    """
    text = message.get("text")
    if not isinstance(text, str):
        return None, None, None
    if text in ("/start", "/help"):
        return None, None, ("发短信：/sms +19295550105 内容\n"
                            "多台设备：/sms2 +号码 内容 用第 2 台设备发（序号按 App 设备列表）。\n"
                            "回复短信：长按本机器人的短信通知→回复→输入内容（多设备时按通知里的 SIM 行路由）。\n"
                            "首次启用前的命令不会执行；失败或结果不确定时不会自动重发短信。")
    # /smsN 显式选卡：N 是该账号设备列表里的序号（见 resolve_device）。
    match = re.match(r"^/sms(\d{1,4})?\s+(\S+)\s+(.+)$", text, re.S)
    if match:
        destination, content = normalize(match.group(2), mcc), match.group(3)
    elif message.get("reply_to_message") and not text.startswith("/"):
        destination, content = normalize(reply_number(message.get("reply_to_message")), mcc), text
    else:
        return None, None, "请使用 /sms 号码 内容，或回复本机器人的短信通知。"
    if not destination:
        return None, None, "无法识别发送号码。请用 /sms +国家码号码 内容。"
    if not content.strip() or len(content.encode()) > 1500:
        return None, None, "短信内容不能为空，且不能超过1500个UTF-8字节。"
    stamp = message.get("date")
    now = time.time()
    if not isinstance(stamp, int) or now < stamp - 60 or now - stamp > 600:
        return None, None, "命令已过期或设备时间未同步，请重新发送。"
    return destination, content, None

def authorized(message, chat=None, user_env=True):
    """只接受该 bot 配置的私聊。chat 为空时用全局 env；user_env=False 用于普通账号的 bot
    （它们的 chat 已由账号配置限定，不存在跨账号的全局 user id 可校验）。"""
    message_chat = message.get("chat") or {}
    sender = message.get("from") or {}
    expected = chat_id() if chat is None else str(chat)
    if message_chat.get("type") != "private" or sender.get("is_bot"):
        return False
    if str(message_chat.get("id")) != expected:
        return False
    if user_env:
        user = os.environ.get("SIMVOICE_TELEGRAM_USER_ID")
        if user and str(sender.get("id")) != str(user):
            return False
    return True

def account_device_valid(db, owner_id, device_id):
    """落库前复核（必须与写入同一个事务）：账户仍存在 + 目标设备当前仍是该账户名下已认领设备。

    【安全 2026-11-02 E2】poll 拿着的是 getUpdates 返回前的旧 owner/device 快照；
    等待 TG 网络响应期间账户可能已注销、设备已解绑/转让。owner 为 None 的老路径不拦截
    （单设备老部署没有归属概念）。
    """
    if owner_id is None:
        return True
    if not db.execute("SELECT 1 FROM users WHERE id=? AND disabled=0", (int(owner_id),)).fetchone():
        return False
    return db.execute("SELECT 1 FROM device WHERE id=? AND owner_id=? AND claimed=1",
                      (int(device_id), int(owner_id))).fetchone() is not None

def handle(db, endpoint, update, mcc, owner_id=None, device_id=1, chat=None, user_env=True,
           root=None, state_owner=None):
    """处理一条 update；返回 True 表示可以继续处理后面的。

    【每账号 TG 2026-10-31】
      · state_owner=None → 全局 bot 的老路径：游标写 tg_state，指令给设备 1；
      · state_owner=<账号 id> → 该账号自己的 bot：游标写 tg_state_account，指令给该账号的设备。
    【锁修复 2026-11-01】命令入库、去重、游标推进仍在同一个事务里原子完成（崩了也不会出现
    「命令插了但游标没动」），但必须是**毫秒级短事务**：所有 TG 网络回执(send)都移到
    commit 之后执行，写事务绝不横跨网络调用。
    """
    uid = update.get("update_id")
    if not isinstance(uid, int):
        return True
    scope = message_scope(endpoint, state_owner)
    message = update.get("message")
    notice = None
    queued = None   # 要在短事务里落库的命令：(ident, destination, content, now, owner_id, device_id)
    if isinstance(message, dict) and authorized(message, chat, user_env):
        # 管理员的老路径（owner 未显式给出）仍按设备 1 的归属入库。
        if owner_id is None:
            owner_row = db.execute("SELECT owner_id FROM device WHERE id=?", (device_id,)).fetchone()
            owner_id = owner_row[0] if owner_row and owner_row[0] is not None else None
        # 多设备账户：/smsN 显式选卡、回复按卡片 SIM 行路由；
        # 号码按选中设备的 sim_mcc 归一化（大陆卡 11 位补 +86）。
        target_id, target_mcc, notice = resolve_device(db, owner_id, command_device_ref(message),
                                                       message.get("reply_to_message"), device_id, mcc)
        if target_id is not None:
            destination, content, notice = parse_command(message, target_mcc or mcc)
            if destination:
                ident = "tg:%s:%d" % (scope, uid)
                now = datetime.now(timezone.utc).isoformat()
                queued = (ident, destination, content, now, owner_id, target_id)
    inserted = False
    db.execute("BEGIN IMMEDIATE")
    # 账户已注销（users 行没了）：什么都不写——指令不入库、游标行也绝不复活（注销刚把它清掉）。
    # 账户仍在但设备归属已变：拒发并回执提示，但游标照推（账户活着，这条 update 必须消费掉，
    # 否则它会被 getUpdates 反复返回、堵住后面的指令）。
    alive = state_owner is None or db.execute(
        "SELECT 1 FROM users WHERE id=?", (int(state_owner),)).fetchone() is not None
    if not alive:
        queued = None
        notice = None
    if queued:
        ident, destination, content, now, owner, target_id = queued
        if not account_device_valid(db, owner, target_id):
            queued = None
            notice = "账户或设备状态已变化，短信未发送。请在 App 确认设备后用 /sms序号 重新发送。"
    if queued:
        ident, destination, content, now, owner, target_id = queued
        # rowcount=0 说明这条 update 是重放（ident 已在库里）：游标照推，但不再重复排队、重复回执。
        inserted = db.execute("INSERT OR IGNORE INTO messages(id,number,body,direction,status,created_at,device_id,owner_id) "
                              "VALUES (?,?,?,?,?,?,?,?)",
                              (ident, destination, content, "outbound", "queued", now, target_id, owner)).rowcount > 0
        db.execute("INSERT OR IGNORE INTO tg_commands VALUES (?,?,NULL)", (ident, time.time()))
    bot = bot_key(endpoint)
    if alive:
        if state_owner is None:
            db.execute("UPDATE tg_state SET offset=MAX(offset,?), bot=COALESCE(?,bot) WHERE id=1", (uid + 1, bot))
        else:
            db.execute("INSERT INTO tg_state_account(owner_id,offset,bot) VALUES(?,?,?) "
                       "ON CONFLICT(owner_id) DO UPDATE SET offset=MAX(tg_state_account.offset,excluded.offset), "
                       "bot=COALESCE(excluded.bot, tg_state_account.bot)",
                       (int(state_owner), uid + 1, bot))
    db.commit()
    # —— 写锁已释放，以下 send 都是纯网络回执，占锁时间与之无关 ——
    if notice:
        send(notice, owner_id, root)
    elif queued and inserted:
        send("📨 已排给设备发送\n接收号码：" + queued[1] + "\n" + queued[2], queued[4], root)
    return True

def report_results(db, root=None):
    """把设备的执行结果回一条到 TG（submitted/failed/unknown 三种终态）。

    每条命令按 messages.owner_id 回到对应账号的 bot；没有归属的旧命令走全局 env。
    【锁修复 2026-11-01】先查完、再逐条发 TG（纯网络、不占写锁），最后一个短事务批量标记
    notified——不再「边发边写」，否则一轮通知会把写锁握满整个网络往返。
    """
    rows = list(db.execute("SELECT id FROM tg_commands WHERE notified IS NULL ORDER BY created LIMIT 10"))
    done = []
    for row in rows:
        command = db.execute("SELECT number,body,status,owner_id FROM messages WHERE id=?",
                             (row["id"],)).fetchone()
        if not command or command["status"] not in ("submitted", "failed", "unknown", "delivered", "undelivered"):
            continue
        if command["status"] in ("submitted", "delivered"):
            send("📤 已提交运营商发送\n接收号码：" + command["number"] + "\n" + command["body"],
                 command["owner_id"], root)
        else:
            send("❌ 短信发送失败或结果不确定\n接收号码：" + command["number"]
                 + "\n请确认手机是否收到后再决定重发。", command["owner_id"], root)
        done.append(row["id"])
    if done:
        stamp = time.time()
        db.executemany("UPDATE tg_commands SET notified=? WHERE id=?",
                       [(stamp, ident) for ident in done])
        db.commit()

def account_targets(voice_root):
    """voice 库里所有启用账号 bot 的 (owner, endpoint, chat)。读不到就返回空表（回落全局 env）。

    只读打开（mode=ro）：本脚本可能没有语音库的写权限，也不该在这里建表。
    """
    path = os.path.join(voice_root, "voice.sqlite3")
    try:
        db = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            rows = [dict(row) for row in db.execute(
                "SELECT owner_id,bot_token,chat_id FROM tg_account "
                "WHERE enabled=1 AND bot_token!='' AND chat_id!=''")]
        finally:
            db.close()
        return [(int(row["owner_id"]),
                "https://api.telegram.org/bot" + row["bot_token"] + "/",
                str(row["chat_id"])) for row in rows]
    except Exception:
        return []

def device_for(db, owner_id):
    """该账号首选一台已认领的设备收指令（优先声明了短信能力的），返回 (id, mcc)。"""
    row = db.execute("SELECT id,sim_mcc FROM device WHERE claimed=1 AND owner_id=? "
                     "ORDER BY (capabilities LIKE '%sms%') DESC, id LIMIT 1",
                     (int(owner_id),)).fetchone()
    return (row["id"], row["sim_mcc"]) if row else (None, None)

def owner_devices(db, owner_id):
    """该账号已认领设备（/smsN 的序号就按这个顺序数，与 App 设备列表一致：按 id 升序）。"""
    return [dict(row) for row in db.execute(
        "SELECT id,name,sim_mcc FROM device WHERE claimed=1 AND owner_id=? ORDER BY id",
        (int(owner_id),))]

def device_display(device):
    """卡片/列表里的显示名：与服务端 list_devices、relay_gateway 同一公式。"""
    return device["name"] or ("SIM%d" % device["id"])

def device_listing(devices):
    """拒发提示里的设备清单：序号=名字（#稳定 id），用户照着序号用 /smsN 重发。"""
    return "、".join("%d=%s（#%d）" % (index + 1, device_display(device), device["id"])
                    for index, device in enumerate(devices))

def resolve_device(db, owner_id, ref, reply, fallback_id, fallback_mcc=None):
    """这条指令由哪台设备发：/smsN 显式序号 > 回复卡片里的 SIM（稳定 id 优先）> 首选设备。

    返回 (device_id, mcc, notice)。notice 非空表示这条指令不能自动路由
    （序号无效 / 卡片 id 已失效 / 同名 SIM 歧义 / 原卡无法识别），调用方把 notice 回给用户、**绝不入队**。
    【安全 2026-11-02 E1】**回复**场景只要无法可靠识别原卡——卡名已改名/删除一个都对不上、
    同名多台、旧卡片没有 SIM 行而名下不止一台、#id 已不在名下——一律拒发并列出 /sms序号，
    绝不允许把「回复」降级成「新建命令的默认卡」发错 SIM。只有新建 /sms（不带序号）才回首选设备。
    """
    if owner_id is None:
        return fallback_id, fallback_mcc, None
    devices = owner_devices(db, owner_id)
    if not devices:
        # 名下已没有已认领设备：回复/新建都没有合法目标（落库前还有事务内复核兜底，见 handle）。
        return None, None, "你的账户下当前没有可用设备，短信未发送。请先在 App 绑定设备。"
    if ref is not None:
        if 1 <= ref <= len(devices):
            chosen = devices[ref - 1]
            return chosen["id"], chosen["sim_mcc"], None
        return None, None, ("没有第 %d 台设备。你的设备（按序号）：%s"
                            % (ref, device_listing(devices)))
    name, ident = reply_sim_ref(reply)
    if ident is not None:
        for device in devices:
            if device["id"] == ident:
                return device["id"], device["sim_mcc"], None
        # 删卡/解绑/转让：这个 id 已不在本账户名下，绝不回退首选设备。
        return None, None, ("这张卡片对应的 SIM（#%d）已不在你的设备里，短信未发送。"
                            "请用 /sms序号 重新发送（按序号）：%s" % (ident, device_listing(devices)))
    if name:
        matches = [device for device in devices if device_display(device) == name]
        if len(matches) == 1:
            return matches[0]["id"], matches[0]["sim_mcc"], None
        if len(matches) > 1:
            # 旧卡片只有名字、又有多台同名：猜哪台都可能发错卡，拒绝自动发送。
            return None, None, ("有多台同名 SIM「%s」，回复无法确定用哪张卡，短信未发送。"
                                "请用 /sms序号 重新发送（按序号）：%s" % (name, device_listing(devices)))
        return None, None, ("找不到名为「%s」的 SIM（可能已改名或移除），短信未发送。"
                            "请用 /sms序号 重新发送（按序号）：%s" % (name, device_listing(devices)))
    if reply is not None and len(devices) > 1:
        return None, None, ("这张旧通知卡片没有 SIM 信息，无法确定用哪张卡回复，短信未发送。"
                            "请用 /sms序号 重新发送（按序号）：%s" % device_listing(devices))
    for device in devices:
        if device["id"] == fallback_id:
            return device["id"], device["sim_mcc"], None
    return devices[0]["id"], devices[0]["sim_mcc"], None

def persist_identity(db, state_owner, bot, state):
    """getMe 成功后把「当前 bot 的身份」落库——**即使这轮一条更新都没有**。

    【R1-M1 2026-11-01】原来只在 handle() 处理过更新后才写 bot 列：旧库迁移（bot=NULL）的账户
    第一次轮询若恰好没有新消息，身份永远不写；之后配置换成新 bot，「state.bot 非空且不同」的
    换 bot 检测永远不触发，新 bot 沿用旧游标——低于旧游标的指令全部被跳过（漏收）。
    规则：
      · 库里身份 NULL（旧库迁移，游标属于谁未知）→ 绑定为当前 bot、**保留游标**
        （迁移前就是这份配置在跑，盲目清零会把已执行的更新重放成重复短信）；
      · 库里身份与当前不同 → 换 bot：内存里的 offset 已被 poll 清零，这里把「新身份 + 零游标」落库；
      · 相同 → 什么都不写。
    本函数只写库、不碰网络（网络调用都在 getMe/getUpdates 里），写锁毫秒级。
    """
    if not bot:
        return
    known = state["bot"] if state else None
    if known == bot:
        return
    db.execute("BEGIN IMMEDIATE")
    if state_owner is not None and not db.execute(
            "SELECT 1 FROM users WHERE id=?", (int(state_owner),)).fetchone():
        db.commit()
        return
    if state_owner is None:
        if known is not None:
            db.execute("UPDATE tg_state SET bot=?, offset=0 WHERE id=1", (bot,))
        else:
            db.execute("UPDATE tg_state SET bot=? WHERE id=1", (bot,))
    elif state is None:
        db.execute("INSERT INTO tg_state_account(owner_id,offset,bot) VALUES(?,?,?)",
                   (int(state_owner), 0, bot))
    elif known is not None:
        db.execute("UPDATE tg_state_account SET bot=?, offset=0 WHERE owner_id=?",
                   (bot, int(state_owner)))
    else:
        db.execute("UPDATE tg_state_account SET bot=? WHERE owner_id=?",
                   (bot, int(state_owner)))
    db.commit()

def poll(db, endpoint, chat, mcc, owner_id, device_id, root, state_owner=None, user_env=True):
    """轮询一个 bot 一次：getMe → getUpdates → 逐条处理 → 推进游标。失败只打印，不抛。"""
    bot = bot_key(endpoint)
    if state_owner is None:
        state = db.execute("SELECT offset,bot FROM tg_state WHERE id=1").fetchone()
    else:
        state = db.execute("SELECT offset,bot FROM tg_state_account WHERE owner_id=?",
                           (int(state_owner),)).fetchone()
    offset = state["offset"] if state else 0
    if state and state["bot"] and bot and state["bot"] != bot:
        print("tg owner=%s: bot changed %s -> %s; reset cursor" % (owner_id, state["bot"], bot))
        offset = 0
    me = call(endpoint, "getMe", {})
    if not me:
        print("telegram unreachable; skip owner=%s" % owner_id)
        return
    # getMe 成功即代表当前 bot 身份可信：先把身份落库再拉更新，
    # 空轮询也照写——否则「旧库 bot=NULL → 首次空轮询 → 换 bot」永远识别不出换 bot。
    persist_identity(db, state_owner, bot, state)
    updates = call(endpoint, "getUpdates",
                   {"offset": offset, "limit": 10, "timeout": 10, "allowed_updates": ["message"]})
    if updates is None:
        print("getUpdates failed; skip owner=%s" % owner_id)
        return
    for update in updates:
        if not isinstance(update, dict) or not isinstance(update.get("update_id"), int):
            continue
        handle(db, endpoint, update, mcc, owner_id, device_id, chat, user_env,
               root, state_owner)
    if state_owner is None:
        state = db.execute("SELECT offset FROM tg_state WHERE id=1").fetchone()
    else:
        state = db.execute("SELECT offset FROM tg_state_account WHERE owner_id=?",
                           (int(state_owner),)).fetchone()
    print("tg owner=%s: consumed %d update(s), cursor %s"
          % (owner_id, len(updates), state["offset"] if state else 0))

def run(path, voice_root=None):
    """轮询所有已配置账号的 bot；管理员没配账号 bot时回落全局 env（老部署兼容）。"""
    voice_root = voice_root or os.environ.get("SIMVOICE_VOICE_ROOT", "/var/lib/simvoice-voice")
    targets = account_targets(voice_root)
    endpoint = api_endpoint()
    legacy_chat = chat_id()
    with connect(path) as db:
        init(db)
        # 普通账号和已配置账号 bot 的管理员：设备从未持有这些 bot 的凭据，可以一直轮询。
        for owner_id, account_endpoint, chat in targets:
            # 已停用账号不再轮询它的 bot：停用后所有业务链路都应停下，别白耗请求、也别积压指令。
            disabled = db.execute("SELECT disabled FROM users WHERE id=?", (owner_id,)).fetchone()
            if disabled and disabled["disabled"]:
                continue
            device_id, mcc = device_for(db, owner_id)
            if device_id is None:
                print("tg owner=%s: no claimed device; skip" % owner_id)
                continue
            poll(db, account_endpoint, chat, mcc, owner_id, device_id, voice_root,
                 state_owner=owner_id, user_env=False)
        # 全局 env 只给管理员：设备能直连时不动（会跟设备抢同一条 update）。
        try:
            import tg_notify
            admin = tg_notify.admin_id(voice_root)
        except Exception:
            admin = None
        if endpoint and legacy_chat and admin not in {owner for owner, _, _ in targets}:
            if not device_relay_mode(db):
                print("device owns Telegram (tg_direct=1); skip legacy bot")
            else:
                mcc_row = db.execute("SELECT sim_mcc FROM device WHERE id=1").fetchone()
                mcc = mcc_row["sim_mcc"] if mcc_row else None
                poll(db, endpoint, legacy_chat, mcc, admin, 1, voice_root)
        report_results(db, voice_root)

if __name__ == "__main__":
    run(os.environ.get("SIMVOICE_APP_DB", "simvoice.sqlite3"))

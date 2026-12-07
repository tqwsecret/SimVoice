"""设备长连接（「门铃」）：和厂商、芯片都无关。

这条连接不传任何业务数据，只做两件事：
  1. 设备隔一段时间发一个字节的心跳，服务器据此知道它还在线；
  2. 服务器有事（短信任务、切线路）时发一个字节「敲门」，设备再走普通 HTTPS 接口来取。
鉴权、业务全部留在 HTTPS 接口里：设备先 poll，拿到一次性票据，再用票据开这条连接。

线路协议（nginx 终止 TLS 后转发到这里，升级后就是纯字节流）：
  设备 → GET /v1/device/link HTTP/1.1
         Authorization: Bearer <票据>
         Connection: Upgrade
         Upgrade: simvoice-link
  服务 → HTTP/1.1 101 Switching Protocols（票据无效时 403 并关闭）
  设备 → b"p"  心跳        服务 → b"o"  回应
  服务 → b"r"  有事，请来 poll
  服务 → b"s<地址>\n"  直接告诉设备该用哪台语音服务器（设备 poll 时带 link=2 才发；连上时先发一次当前值）
  服务 → b"t"  App 点了「测速」，马上测一次线路（同样只发给 link=2 的设备；老设备靠 poll 带上）

切线路是「期望状态」：服务器把新地址直接推下去，设备不用再走一次 HTTPS 来问。
跨国线路差的时候，新建 HTTPS 要握手好几趟，常常卡几分钟；已经连着的这条连接只要一个小包。
"""
import re
import secrets
import socket
import sqlite3
import threading
import time
from contextlib import closing

LINK_PORT = 8788
TICKET_TTL = 600          # 票据只用于马上开连接，过期作废
HEADER_LIMIT = 4096
MAX_LINKS = 1000
SWEEP_SECONDS = 1         # 扫描队列的间隔：决定 App 发短信后最快多久能敲到门
SEEN_SECONDS = 30         # 在线的设备多久写一次 seen（App 按 90 秒判离线）
RING_RETRY_SECONDS = 30   # 敲了门任务还在（比如板子正在通话）时，隔多久再敲
ROUTE_TEST_TTL = 60       # App 的测速请求多久内有效：超过就不再通知，App 那边也会提示没测成
MISSED_HEARTBEATS = 2.5   # 超过这么多个心跳周期没动静就断开，设备会自己重连

# 按设备所用的网络决定节奏：计流量的网络省着用，不计流量的网络可以勤快。
# 这里改数字就能调整，不用重新烧录设备。hb=心跳秒数，poll=兜底 poll 秒数。
LINK_POLICY = {
    "cellular": {"hb": 120, "poll": 1800},
    "wifi": {"hb": 25, "poll": 300},
    "ethernet": {"hb": 25, "poll": 300},
    "usb": {"hb": 25, "poll": 300},
}

# 和 server.py 的 claim_command 条件一致：只有 poll 真能领到任务时才敲门，否则白耗流量。
RINGABLE_SQL = """
    SELECT DISTINCT m.device_id FROM messages m
    WHERE m.status='queued'
      AND (m.owner_id IS NULL OR (m.owner_id=(SELECT owner_id FROM device WHERE id=m.device_id)
           AND EXISTS(SELECT 1 FROM users u WHERE u.id=m.owner_id AND u.disabled=0)))
      AND NOT EXISTS(SELECT 1 FROM messages d WHERE d.device_id=m.device_id AND d.status='dispatching')
"""


def policy_for(net):
    """未知或没上报网络类型的设备，一律按计流量的蜂窝网处理。"""
    return LINK_POLICY.get(net, LINK_POLICY["cellular"])


def route_message(sip_server):
    """推给设备的线路消息；地址格式不对就不推（设备会照旧靠 poll 拿到）。"""
    if isinstance(sip_server, str) and re.fullmatch(r"[A-Za-z0-9.\-]{1,64}", sip_server):
        return b"s" + sip_server.encode() + b"\n"
    return None


def now_ring_due(link):
    return time.time() - link.last_ring >= RING_RETRY_SECONDS


class _Link:
    def __init__(self, conn, device, hb, sip_server, now, push=False):
        self.conn = conn
        self.device = device
        self.hb = hb
        self.sip_server = sip_server
        self.push = push       # 设备认得 b"s<地址>\n"
        self.last_seen = now
        self.last_ring = 0.0
        self.write_lock = threading.Lock()

    def send(self, data):
        with self.write_lock:
            self.conn.sendall(data)


class LinkHub:
    def __init__(self, db_path, host="127.0.0.1", port=LINK_PORT):
        self.db_path = db_path
        self.host = host
        self.port = port
        self.lock = threading.Lock()
        self.tickets = {}
        self.links = {}
        self.listener = None
        self.stopped = threading.Event()
        # 设备行 → 下发给网关的 SIP 地址。server.py 换成 sip_target（勾了阿里云中转且中转机在线时是中转机 IP）。
        self.target = lambda row: row["sip_server"]

    # ------------------------------------------------------------- 给 server.py 用
    def issue(self, device, net, sip_server, push=False):
        """签发一次性票据。调用方必须已经用 HTTPS 接口验明设备身份。push=设备认得线路推送。"""
        now = time.time()
        ticket = secrets.token_urlsafe(24)
        with self.lock:
            self.tickets = {k: v for k, v in self.tickets.items() if v["expires"] > now}
            self.tickets[ticket] = dict(device=device, hb=policy_for(net)["hb"], sip_server=sip_server,
                                        push=bool(push), expires=now + TICKET_TTL)
        return ticket

    def ring(self, device):
        with self.lock:
            link = self.links.get(device)
        if not link:
            return False
        try:
            link.send(b"r")
        except OSError:
            self._drop(link)
            return False
        link.last_ring = time.time()
        return True

    def push_route(self, device, sip_server):
        """把线路直接推给设备；老设备或地址不对时退回敲门，让它自己来 poll。"""
        with self.lock:
            link = self.links.get(device)
        if not link:
            return False
        message = route_message(sip_server) if link.push else None
        if not message:
            return self.ring(device)
        try:
            link.send(message)    # 不算敲门：有短信任务时下一轮扫描照常敲
        except OSError:
            self._drop(link)
            return False
        return True

    def request_route_test(self, device, link, requested_at):
        """把 App 的测速请求交给设备：认得 b"t" 的直接通知并清掉请求；老设备敲门让它来 poll 取。"""
        if not link.push:
            if now_ring_due(link):
                self.ring(device)
            return
        try:
            link.send(b"t")
        except OSError:
            self._drop(link)
            return
        with closing(sqlite3.connect(self.db_path, timeout=5)) as db, db:
            db.execute("UPDATE device SET route_test_requested_at=NULL WHERE id=? AND route_test_requested_at=?",
                       (device, requested_at))

    def connected(self, device):
        with self.lock:
            return device in self.links

    # ------------------------------------------------------------- 生命周期
    def start(self):
        self.listener = socket.create_server((self.host, self.port), backlog=64)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept_loop, daemon=True).start()
        threading.Thread(target=self._sweep_loop, daemon=True).start()
        return self

    def stop(self):
        self.stopped.set()
        if self.listener:
            self.listener.close()
        with self.lock:
            links = list(self.links.values())
        for link in links:
            self._drop(link)

    # ------------------------------------------------------------- 连接处理
    def _accept_loop(self):
        while not self.stopped.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _read_ticket(conn):
        """读 HTTP 请求头，取出票据。格式不对返回 None。"""
        raw = b""
        conn.settimeout(10)
        while b"\r\n\r\n" not in raw:
            chunk = conn.recv(512)
            if not chunk or len(raw) + len(chunk) > HEADER_LIMIT:
                return None
            raw += chunk
        lines = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
        if not lines[0].startswith("GET /v1/device/link "):
            return None
        for line in lines[1:]:
            name, _, value = line.partition(":")
            if name.strip().lower() == "authorization" and value.strip().startswith("Bearer "):
                return value.strip()[7:].strip()
        return None

    def _serve(self, conn):
        link = None
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            ticket = self._read_ticket(conn)
            now = time.time()
            with self.lock:
                grant = self.tickets.pop(ticket, None) if ticket else None
                full = len(self.links) >= MAX_LINKS
            if not grant or grant["expires"] <= now or full:
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                return
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: simvoice-link\r\n"
                         b"Connection: Upgrade\r\n\r\n")
            link = _Link(conn, grant["device"], grant["hb"], grant["sip_server"], now, grant.get("push", False))
            with self.lock:
                old = self.links.get(link.device)
                self.links[link.device] = link   # 同一设备只留最新的连接
            if old:
                self._close(old)
            # 每次连上先告诉设备当前该用哪台：掉线期间切过线路也不会漏掉。
            message = route_message(link.sip_server) if link.push else None
            if message:
                link.send(message)
            try:
                self._touch_seen([link.device])
            except sqlite3.Error as error:
                print("device_link: seen update failed: %s" % error)  # 只是遥测，不断连接
            conn.settimeout(link.hb * MISSED_HEARTBEATS)
            while not self.stopped.is_set():
                data = conn.recv(64)
                if not data:
                    return
                link.last_seen = time.time()
                if b"p" in data:
                    link.send(b"o")
        except OSError:
            pass
        finally:
            if link:
                self._drop(link)
            else:
                self._close_socket(conn)

    @staticmethod
    def _close_socket(conn):
        try:
            conn.close()
        except OSError:
            pass

    def _close(self, link):
        # 先 shutdown：另一个线程正阻塞在 recv 上，只 close 不会把它叫醒。
        try:
            link.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._close_socket(link.conn)

    def _drop(self, link):
        with self.lock:
            if self.links.get(link.device) is link:
                del self.links[link.device]
        self._close(link)

    # ------------------------------------------------------------- 定时扫描
    def _touch_seen(self, devices):
        if not devices:
            return
        with closing(sqlite3.connect(self.db_path, timeout=5)) as db, db:
            db.executemany("UPDATE device SET seen=? WHERE id=?", [(time.time(), d) for d in devices])

    def sweep(self):
        """找出需要敲门的设备：有能领的短信任务，或者线路被切换了。"""
        with self.lock:
            links = dict(self.links)
        if not links:
            return
        marks = ",".join("?" * len(links))
        with closing(sqlite3.connect(self.db_path, timeout=5)) as db:
            queued = {row[0] for row in db.execute(RINGABLE_SQL)}
            # App 点了更新：也要敲门，让设备马上来取指令。
            queued |= {row[0] for row in db.execute(
                "SELECT id FROM device WHERE update_requested_at IS NOT NULL")}
            # App 点了重启：同样敲门；设备忙时服务器会保留请求，等它空闲再下发。
            queued |= {row[0] for row in db.execute(
                "SELECT id FROM device WHERE reboot_requested_at IS NOT NULL")}
            # App 发了上网方式命令（协议 v1）：敲门让设备马上来取。
            queued |= {row[0] for row in db.execute("SELECT id FROM device WHERE net_cmd IS NOT NULL")}
            # App 改了诊断日志开关或点了「立即上传」（2.3.0 起）：敲门让设备马上来取。
            try:
                queued |= {row[0] for row in db.execute(
                    "SELECT id FROM device WHERE log_req_at IS NOT NULL OR log_now_req IS NOT NULL")}
            except sqlite3.OperationalError:
                pass
            # App 改了 WiFi：设备支持 WiFi 又还没应用时敲门。
            queued |= {row[0] for row in db.execute(
                "SELECT id FROM device WHERE wifi_rev IS NOT NULL AND wifi_rev IS NOT wifi_applied_rev "
                "AND ','||COALESCE(net_caps,'')||',' LIKE '%,wifi,%'")}
            try:
                rows = db.execute("SELECT id, sip_server, voice_relay, owner_id FROM device WHERE id IN (%s)" % marks,
                                  tuple(links)).fetchall()
            except sqlite3.OperationalError:   # 老库还没有 voice_relay 列
                rows = db.execute("SELECT id, sip_server, 0 AS voice_relay, NULL AS owner_id FROM device WHERE id IN (%s)" % marks,
                                  tuple(links)).fetchall()
            servers = {row[0]: self.target({"sip_server": row[1], "voice_relay": row[2], "owner_id": row[3]}) for row in rows}
            tests = dict(db.execute("SELECT id, route_test_requested_at FROM device WHERE id IN (%s) "
                                    "AND route_test_requested_at > ?" % marks, tuple(links) + (time.time() - ROUTE_TEST_TTL,)))
        now = time.time()
        for device, link in links.items():
            changed = servers.get(device) != link.sip_server
            if changed:
                link.sip_server = servers.get(device)
                self.push_route(device, link.sip_server)
                continue
            if device in tests:
                self.request_route_test(device, link, tests[device])
            if device in queued and now - link.last_ring >= RING_RETRY_SECONDS:
                self.ring(device)

    def _sweep_loop(self):
        last_seen_write = 0.0
        while not self.stopped.wait(SWEEP_SECONDS):
            try:
                self.sweep()
                if time.time() - last_seen_write >= SEEN_SECONDS:
                    with self.lock:
                        devices = list(self.links)
                    self._touch_seen(devices)
                    last_seen_write = time.time()
            except (sqlite3.Error, OSError) as error:
                print("device_link: sweep failed: %s" % error)

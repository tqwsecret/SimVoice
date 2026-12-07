#!/usr/bin/env python3
"""SimVoice 桥接程序：让 USB 连接的板子用这台电脑或 NAS 的网络。

板子的虚拟网卡把 IP 包经 USB 虚拟串口发到这里，这里用系统普通的 socket 替它连外网。
只用 Python 标准库，不需要管理员权限，也不改系统网络设置。

串口帧：A5 5A + 2 字节长度 + IP 包；A5 5C + 2 字节长度 + JSON 控制消息。
"""
import argparse
import glob
import ipaddress
import json
import logging
import os
import platform
import queue
import selectors
import socket
import struct
import sys
import threading
import time

VERSION = "1.0.0"
BOARD_IP = "10.77.0.2"
BRIDGE_IP = "10.77.0.1"
DNS_UPSTREAMS = ("223.5.5.5", "8.8.8.8")
HELLO_SECONDS = 2
UDP_IDLE_SECONDS = 180
TCP_IDLE_SECONDS = 3900          # 比服务器长连接的超时更长
TCP_MSS = 1200
TCP_MAX_INFLIGHT = 8192          # 板子内存有限，发给它的数据不能太多
TCP_RETRANSMIT_SECONDS = 1.0
TCP_MAX_RETRANSMITS = 12
MAX_FLOWS = 64
FIN, SYN, RST, PSH, ACK = 1, 2, 4, 8, 16
log = logging.getLogger("simvoice-bridge")


def checksum(data):
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def ip_packet(src, dst, protocol, payload):
    header = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(payload), 0, 0x4000, 64, protocol, 0,
                         socket.inet_aton(src), socket.inet_aton(dst))
    return header[:10] + struct.pack("!H", checksum(header)) + header[12:] + payload


def transport_checksum(src, dst, protocol, segment):
    pseudo = socket.inet_aton(src) + socket.inet_aton(dst) + struct.pack("!BBH", 0, protocol, len(segment))
    return checksum(pseudo + segment)


def udp_packet(src, sport, dst, dport, data):
    segment = struct.pack("!HHHH", sport, dport, 8 + len(data), 0) + data
    value = transport_checksum(src, dst, 17, segment) or 0xFFFF
    return ip_packet(src, dst, 17, segment[:6] + struct.pack("!H", value) + segment[8:])


def tcp_packet(src, sport, dst, dport, seq, ack, flags, data=b"", window=16384, options=b""):
    offset = (20 + len(options)) // 4
    segment = struct.pack("!HHIIBBHHH", sport, dport, seq & 0xFFFFFFFF, ack & 0xFFFFFFFF, offset << 4, flags,
                          window, 0, 0) + options + data
    value = transport_checksum(src, dst, 6, segment)
    return ip_packet(src, dst, 6, segment[:16] + struct.pack("!H", value) + segment[18:])


class TcpFlow:
    """替板子维持一条 TCP 连接。板子一侧是 lwIP，这里只实现转发需要的最小状态机。"""

    def __init__(self, bridge, key, seq, peer_window):
        self.bridge = bridge
        self.key = key
        self.sport, self.dst, self.dport = key
        self.rcv_nxt = (seq + 1) & 0xFFFFFFFF
        self.iss = int.from_bytes(os.urandom(4), "big")
        self.snd_una = self.snd_nxt = self.iss
        self.peer_window = peer_window
        self.unacked = bytearray()
        self.to_remote = bytearray()
        self.connected = False
        self.established = False
        self.fin_to_board_seq = None
        self.remote_eof = False
        self.board_fin = False
        self.last_send = 0.0
        self.retransmits = 0
        self.last_activity = time.monotonic()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setblocking(False)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.connect_ex((self.dst, self.dport))
        self.registered = None
        self.update_selector()

    def emit(self, seq, flags, data=b"", options=b""):
        self.bridge.send_packet(tcp_packet(self.dst, self.dport, BOARD_IP, self.sport, seq, self.rcv_nxt, flags,
                                           data, options=options))

    def update_selector(self):
        wanted = 0
        if not self.connected or self.to_remote:
            wanted |= selectors.EVENT_WRITE
        if self.connected and not self.remote_eof and len(self.unacked) < self.send_window():
            wanted |= selectors.EVENT_READ
        selector = self.bridge.selector
        if wanted == self.registered:
            return
        if self.registered:
            if wanted:
                selector.modify(self.sock, wanted, self)
            else:
                selector.unregister(self.sock)
        elif wanted:
            selector.register(self.sock, wanted, self)
        self.registered = wanted

    def send_window(self):
        return min(self.peer_window, TCP_MAX_INFLIGHT)

    def on_socket(self, events):
        self.last_activity = time.monotonic()
        if not self.connected:
            error = self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if error:
                self.reset()
                return
            self.connected = True
            self.snd_nxt = (self.iss + 1) & 0xFFFFFFFF
            self.emit(self.iss, SYN | ACK, options=struct.pack("!BBH", 2, 4, TCP_MSS))
            self.last_send = time.monotonic()
        if events & selectors.EVENT_WRITE and self.to_remote:
            try:
                sent = self.sock.send(self.to_remote)
                del self.to_remote[:sent]
            except BlockingIOError:
                pass
            except OSError:
                self.reset()
                return
            if not self.to_remote and self.board_fin:
                self.shutdown_remote()
        if events & selectors.EVENT_READ:
            self.read_remote()
        if not self.closed:
            self.update_selector()

    closed = False

    def read_remote(self):
        room = self.send_window() - len(self.unacked)
        if room <= 0:
            return
        try:
            data = self.sock.recv(min(room, TCP_MSS * 4))
        except BlockingIOError:
            return
        except OSError:
            self.reset()
            return
        if not data:
            self.remote_eof = True
            if not self.unacked:
                self.send_fin()
            return
        for start in range(0, len(data), TCP_MSS):
            piece = data[start:start + TCP_MSS]
            self.emit(self.snd_nxt, ACK | PSH, piece)
            self.snd_nxt = (self.snd_nxt + len(piece)) & 0xFFFFFFFF
        self.unacked += data
        self.last_send = time.monotonic()
        self.retransmits = 0

    def send_fin(self):
        if self.fin_to_board_seq is None:
            self.fin_to_board_seq = self.snd_nxt
            self.emit(self.snd_nxt, FIN | ACK)
            self.snd_nxt = (self.snd_nxt + 1) & 0xFFFFFFFF
            self.last_send = time.monotonic()

    def shutdown_remote(self):
        try:
            self.sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def on_packet(self, seq, ack_number, flags, window, data):
        self.last_activity = time.monotonic()
        self.peer_window = window
        if flags & RST:
            self.close()
            return
        if flags & SYN:
            # 板子重发 SYN：连接已建立就再回一次，否则等连接结果。
            if self.connected and not self.established:
                self.emit(self.iss, SYN | ACK, options=struct.pack("!BBH", 2, 4, TCP_MSS))
            return
        if flags & ACK:
            self.established = True
            acked = (ack_number - self.snd_una) & 0xFFFFFFFF
            if 0 < acked <= ((self.snd_nxt - self.snd_una) & 0xFFFFFFFF):
                self.retransmits = 0
                self.last_send = time.monotonic()
                self.snd_una = ack_number
                if self.snd_una != self.iss + 1 or self.unacked:
                    data_acked = min(acked, len(self.unacked))
                    # 第一个 ACK 确认的是 SYN，不占数据字节。
                    if (self.snd_una - acked) & 0xFFFFFFFF == self.iss:
                        data_acked = min(max(acked - 1, 0), len(self.unacked))
                    del self.unacked[:data_acked]
        if data:
            if seq == self.rcv_nxt:
                self.to_remote += data
                self.rcv_nxt = (self.rcv_nxt + len(data)) & 0xFFFFFFFF
            self.emit(self.snd_nxt, ACK)   # 乱序或重发也回 ACK，让对方知道进度
        if flags & FIN and seq + len(data) == self.rcv_nxt:
            self.rcv_nxt = (self.rcv_nxt + 1) & 0xFFFFFFFF
            self.board_fin = True
            self.emit(self.snd_nxt, ACK)
            if not self.to_remote:
                self.shutdown_remote()
        if self.remote_eof and not self.unacked:
            self.send_fin()
        if self.fin_to_board_seq is not None and self.board_fin and self.snd_una == self.snd_nxt:
            self.close()
            return
        if self.connected:
            self.on_socket(selectors.EVENT_WRITE if self.to_remote else 0)

    def tick(self, now):
        if now - self.last_activity > TCP_IDLE_SECONDS:
            self.reset()
            return
        if not self.connected:
            return
        pending = (self.snd_nxt - self.snd_una) & 0xFFFFFFFF
        if pending and now - self.last_send >= TCP_RETRANSMIT_SECONDS:
            self.retransmits += 1
            if self.retransmits > TCP_MAX_RETRANSMITS:
                self.reset()
                return
            self.last_send = now
            if self.snd_una == self.iss:
                self.emit(self.iss, SYN | ACK, options=struct.pack("!BBH", 2, 4, TCP_MSS))
            elif self.unacked:
                self.emit(self.snd_una, ACK | PSH, bytes(self.unacked[:TCP_MSS]))
            elif self.fin_to_board_seq is not None:
                self.emit(self.fin_to_board_seq, FIN | ACK)

    def reset(self):
        self.emit(self.snd_nxt, RST | ACK)
        self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.registered:
            self.bridge.selector.unregister(self.sock)
        self.sock.close()
        self.bridge.tcp_flows.pop(self.key, None)


class UdpFlow:
    def __init__(self, bridge, key):
        self.bridge = bridge
        self.key = key
        self.sport, self.dst, self.dport, self.upstream = key
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        bridge.selector.register(self.sock, selectors.EVENT_READ, self)
        self.last_activity = time.monotonic()

    def on_socket(self, _events):
        self.last_activity = time.monotonic()
        try:
            data, (host, port) = self.sock.recvfrom(4096)
        except OSError:
            return
        # 回包的源地址用板子发出时的目的地址（DNS 时是 10.77.0.1）。
        self.bridge.send_packet(udp_packet(self.dst, self.dport, BOARD_IP, self.sport, data))

    def send(self, data):
        self.last_activity = time.monotonic()
        try:
            self.sock.sendto(data, self.upstream)
        except OSError as error:
            log.debug("UDP 发送失败: %s", error)

    def close(self):
        self.bridge.selector.unregister(self.sock)
        self.sock.close()
        self.bridge.udp_flows.pop(self.key, None)


class Bridge:
    """IP 包转发核心。和串口无关，方便在没有板子时测试。"""

    def __init__(self, send_frame, allow_private=False, dns_upstreams=DNS_UPSTREAMS):
        self.send_frame = send_frame
        self.allow_private = allow_private
        self.dns_upstreams = dns_upstreams
        self.selector = selectors.DefaultSelector()
        self.tcp_flows = {}
        self.udp_flows = {}
        self.stats = dict(from_board=0, to_board=0, dropped=0)

    def send_packet(self, packet):
        self.stats["to_board"] += 1
        self.send_frame(0x5A, packet)

    def allowed(self, address):
        # 板子只需要访问公网。不让它碰这台电脑所在的局域网。
        return self.allow_private or ipaddress.ip_address(address).is_global

    def handle_packet(self, packet):
        self.stats["from_board"] += 1
        if len(packet) < 20 or packet[0] >> 4 != 4:
            self.stats["dropped"] += 1
            return
        header_length = (packet[0] & 15) * 4
        protocol = packet[9]
        dst = socket.inet_ntoa(packet[16:20])
        payload = packet[header_length:struct.unpack("!H", packet[2:4])[0]]
        if protocol == 17 and len(payload) >= 8:
            self.handle_udp(dst, payload)
        elif protocol == 6 and len(payload) >= 20:
            self.handle_tcp(dst, payload)
        else:
            self.stats["dropped"] += 1

    def handle_udp(self, dst, payload):
        sport, dport = struct.unpack("!HH", payload[:4])
        upstream = None
        if dst == BRIDGE_IP and dport == 53:
            upstream = (self.dns_upstreams[0], 53)
        elif dst != BRIDGE_IP and self.allowed(dst):
            upstream = (dst, dport)
        if not upstream:
            self.stats["dropped"] += 1
            return
        key = (sport, dst, dport, upstream)
        flow = self.udp_flows.get(key)
        if not flow:
            if len(self.udp_flows) >= MAX_FLOWS:
                self.stats["dropped"] += 1
                return
            flow = self.udp_flows[key] = UdpFlow(self, key)
        flow.send(payload[8:])

    def handle_tcp(self, dst, payload):
        sport, dport, seq, ack, offset, flags, window = struct.unpack("!HHIIBBH", payload[:16])
        data = payload[(offset >> 4) * 4:]
        key = (sport, dst, dport)
        flow = self.tcp_flows.get(key)
        if flow:
            flow.on_packet(seq, ack, flags, window, data)
        elif flags & SYN and not flags & ACK:
            if not self.allowed(dst) or len(self.tcp_flows) >= MAX_FLOWS:
                self.send_packet(tcp_packet(dst, dport, BOARD_IP, sport, 0, seq + 1, RST | ACK))
                return
            self.tcp_flows[key] = TcpFlow(self, key, seq, window)
        elif not flags & RST:
            # 不认识的连接（比如桥接程序重启过）：告诉板子断开，它会重连。
            self.send_packet(tcp_packet(dst, dport, BOARD_IP, sport, ack, seq + len(data), RST | ACK))

    def poll(self, timeout=0.05):
        for key, events in self.selector.select(timeout):
            if hasattr(key.data, "on_socket"):
                key.data.on_socket(events)
        now = time.monotonic()
        for flow in list(self.tcp_flows.values()):
            flow.tick(now)
        for flow in list(self.udp_flows.values()):
            if now - flow.last_activity > UDP_IDLE_SECONDS:
                flow.close()

    def close(self):
        for flow in list(self.tcp_flows.values()):
            flow.close()
        for flow in list(self.udp_flows.values()):
            flow.close()


class FrameParser:
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data):
        self.buffer += data
        frames = []
        while len(self.buffer) >= 4:
            if self.buffer[0] != 0xA5 or self.buffer[1] not in (0x5A, 0x5C):
                del self.buffer[0]
                continue
            length = self.buffer[2] << 8 | self.buffer[3]
            if len(self.buffer) < 4 + length:
                break
            frames.append((self.buffer[1], bytes(self.buffer[4:4 + length])))
            del self.buffer[:4 + length]
        return frames


def encode_frame(kind, payload):
    return bytes((0xA5, kind)) + struct.pack("!H", len(payload)) + payload


def detect_system():
    """告诉 App 这个桥接跑在什么系统上。"""
    name = platform.system()
    if name == "Windows":
        return "windows"
    if name == "Darwin":
        return "macos"
    if os.path.exists("/etc/synoinfo.conf") or os.path.exists("/etc.defaults/VERSION"):
        return "synology"
    try:
        with open("/etc/os-release", encoding="utf-8") as source:
            if "fnos" in source.read().lower():
                return "fnos"
    except OSError:
        pass
    if os.path.isdir("/usr/trim"):
        return "fnos"
    return "linux"


# ------------------------------------------------------------------ 串口
class PosixSerial:
    def __init__(self, path):
        import termios
        import tty
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        tty.setraw(self.fd)
        attrs = termios.tcgetattr(self.fd)
        attrs[4] = attrs[5] = termios.B115200
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)

    def read(self, timeout):
        import select
        if select.select([self.fd], [], [], timeout)[0]:
            data = os.read(self.fd, 65536)
            if not data:
                raise OSError("串口已断开")
            return data
        return b""

    def write(self, data):
        import select
        sent = 0
        deadline = time.monotonic() + 2
        while sent < len(data):
            try:
                sent += os.write(self.fd, data[sent:])
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise OSError("串口写超时")
                select.select([], [self.fd], [], 0.02)

    def close(self):
        os.close(self.fd)


class WindowsSerial:
    """用系统 API 打开 COM 口，这样不需要安装 pyserial。"""

    def __init__(self, path):
        import ctypes
        from ctypes import wintypes
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.ctypes = ctypes
        self.kernel.CreateFileW.restype = wintypes.HANDLE
        self.handle = self.kernel.CreateFileW("\\\\.\\" + path, 0xC0000000, 0, None, 3, 0, None)
        if self.handle in (None, wintypes.HANDLE(-1).value):
            raise OSError("打不开 %s" % path)
        # COMMTIMEOUTS：读取最多等 50 毫秒，写入最多等 2 秒
        timeouts = (wintypes.DWORD * 5)(0xFFFFFFFF, 0xFFFFFFFF, 50, 0, 2000)
        self.kernel.SetCommTimeouts(wintypes.HANDLE(self.handle), ctypes.byref(timeouts))
        self.kernel.EscapeCommFunction(wintypes.HANDLE(self.handle), 5)  # SETDTR
        self.wintypes = wintypes

    def read(self, _timeout):
        buffer = self.ctypes.create_string_buffer(65536)
        count = self.wintypes.DWORD()
        ok = self.kernel.ReadFile(self.wintypes.HANDLE(self.handle), buffer, 65536, self.ctypes.byref(count), None)
        if not ok:
            raise OSError("串口读取失败")
        return buffer.raw[:count.value]

    def write(self, data):
        count = self.wintypes.DWORD()
        ok = self.kernel.WriteFile(self.wintypes.HANDLE(self.handle), data, len(data), self.ctypes.byref(count), None)
        if not ok or count.value != len(data):
            raise OSError("串口写入失败")

    def close(self):
        self.kernel.CloseHandle(self.wintypes.HANDLE(self.handle))


def list_ports():
    if platform.system() == "Windows":
        return ["COM%d" % number for number in range(1, 65)]
    patterns = ("/dev/cu.usbmodem*", "/dev/cu.usbserial*", "/dev/cu.wchusbserial*", "/dev/cu.SLAB*",
                "/dev/ttyACM*", "/dev/ttyUSB*")
    return sorted((path for pattern in patterns for path in glob.glob(pattern)), reverse=True)


def open_serial(path):
    return WindowsSerial(path) if platform.system() == "Windows" else PosixSerial(path)


def find_board(wanted=None):
    """逐个串口问一遍，只有运行了桥接模块的板子才会回答。"""
    hello = encode_frame(0x5C, json.dumps({"t": "hello", "os": detect_system(), "v": VERSION}).encode())
    for path in ([wanted] if wanted else list_ports()):
        try:
            port = open_serial(path)
        except Exception as error:  # 打不开、不是串口：换下一个
            log.debug("跳过 %s: %s", path, error)
            continue
        try:
            port.write(hello)
            parser = FrameParser()
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                for kind, payload in parser.feed(port.read(0.1)):
                    if kind == 0x5C and b'"ready"' in payload:
                        log.info("板子在 %s", path)
                        return port, path
        except OSError:
            pass
        port.close()
    return None, None


STATUS_FILE = None


def write_status(state, port=None):
    """把状态写到文件，给菜单栏和托盘程序显示。没有指定文件时什么也不做。"""
    if not STATUS_FILE:
        return
    try:
        temporary = STATUS_FILE + ".tmp"
        with open(temporary, "w", encoding="utf-8") as output:
            json.dump(dict(state=state, port=port, system=detect_system(), version=VERSION, at=time.time()), output)
        os.replace(temporary, STATUS_FILE)
    except OSError as error:
        log.debug("状态文件写入失败: %s", error)


def run_session(port):
    """一次连接的主循环。串口断开时抛 OSError，外层会重新找板子。"""
    incoming = queue.Queue()
    wake_read, wake_write = socket.socketpair()
    wake_read.setblocking(False)
    stop = threading.Event()
    failure = []

    def reader():
        try:
            while not stop.is_set():
                data = port.read(0.2)
                if data:
                    incoming.put(data)
                    wake_write.send(b"x")
        except OSError as error:
            failure.append(error)
            try:
                wake_write.send(b"x")
            except OSError:
                pass

    write_lock = threading.Lock()

    def send_frame(kind, payload):
        with write_lock:
            port.write(encode_frame(kind, payload))

    bridge = Bridge(send_frame)
    bridge.selector.register(wake_read, selectors.EVENT_READ, None)
    parser = FrameParser()
    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    hello = json.dumps({"t": "hello", "os": detect_system(), "v": VERSION}).encode()
    last_hello = 0.0
    try:
        while not failure:
            now = time.monotonic()
            if now - last_hello >= HELLO_SECONDS:
                send_frame(0x5C, hello)
                last_hello = now
                write_status("connected", getattr(port, "name", None))
            bridge.poll(0.05)
            try:
                while wake_read.recv(4096):
                    pass
            except BlockingIOError:
                pass
            while not incoming.empty():
                for kind, payload in parser.feed(incoming.get()):
                    if kind == 0x5A:
                        bridge.handle_packet(payload)
        raise failure[0]
    finally:
        stop.set()
        bridge.close()
        bridge.selector.unregister(wake_read)
        wake_read.close()
        wake_write.close()


def main():
    # login / sync / logout：登录后同步升级脚本和烧录包（见 simvoice_sync.py）；不登录只能桥接。
    if len(sys.argv) > 1 and sys.argv[1] in ("login", "sync", "logout"):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import simvoice_sync
        sys.exit(simvoice_sync.main(sys.argv[1:]))
    parser = argparse.ArgumentParser(description="让 USB 连接的板子用这台设备的网络；login / sync / logout 子命令见 simvoice_sync.py")
    parser.add_argument("--port", help="指定串口，默认自动查找")
    parser.add_argument("--status-file", help="把运行状态写到这个文件")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    global STATUS_FILE
    STATUS_FILE = args.status_file
    log.info("SimVoice 桥接 %s，系统 %s", VERSION, detect_system())
    while True:
        port, path = find_board(args.port)
        if not port:
            write_status("searching")
            time.sleep(3)
            continue
        write_status("connected", path)
        try:
            run_session(port)
        except OSError as error:
            log.warning("和板子的连接断开: %s", error)
        finally:
            try:
                port.close()
            except OSError:
                pass
        time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)

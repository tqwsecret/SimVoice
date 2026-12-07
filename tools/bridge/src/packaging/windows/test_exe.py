#!/usr/bin/env python3
"""Windows exe 的自动测试：exe 跑在 Parallels 虚拟机里，这里用 TCP 扮演板子的串口，连 Mac 上的真实 socket。

用法：python3 test_exe.py <虚拟机里能访问到这台 Mac 的 IP>
"""
import csv
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import simvoice_bridge as xb  # 复用报文工具

PRL = "/Applications/Parallels Desktop.app/Contents/MacOS/prlctl"
VM = "Windows 11"
EXE = r"C:\simvoice-build\SimVoiceBridge-Windows.exe"
HOST = sys.argv.pop(1)


def vm(*args, timeout=25):
    # prlctl exec 偶尔报 Invalid argument，命令其实没运行，要重试。
    for _ in range(5):
        result = subprocess.run([PRL, "exec", VM, *args], capture_output=True, timeout=timeout)
        if b"PrlJob" not in result.stdout + result.stderr:
            break
        time.sleep(2)
    return result


def udp_server():
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind((HOST, 0))
    server.settimeout(4)
    return server, server.getsockname()[1]


def parse_tcp(packet):
    assert xb.checksum(packet[:20]) == 0, "IP 校验和错误"
    if packet[9] != 6:
        return None
    src, dst, payload = packet[12:16], packet[16:20], packet[20:]
    pseudo = src + dst + struct.pack("!BBH", 0, 6, len(payload))
    assert xb.checksum(pseudo + payload) == 0, "TCP 校验和错误"
    sport, dport, seq, ack, offset, flags, window = struct.unpack("!HHIIBBH", payload[:16])
    return dict(seq=seq, ack=ack, flags=flags, sport=sport, dport=dport, data=payload[(offset >> 4) * 4:])


class FakeBoard:
    """exe 通过 TCP 连过来，把它当成串口。"""

    def __init__(self, allow_private=True, dns_port=None, extra=()):
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((HOST, 0))
        listener.listen()
        listener.settimeout(15)
        args = [EXE, "--cli", "--tcp-link", "%s:%d" % (HOST, listener.getsockname()[1])]
        if allow_private:
            args.append("--allow-private")
        if dns_port:
            args += ["--dns-port", str(dns_port)]
        args += list(extra)
        # exe 一直运行到收到停止信号，prlctl exec 也会一直等它，所以不能等返回。
        # prlctl exec 偶尔没真正运行命令，等不到连接就再启动一次。
        listener.settimeout(8)
        for attempt in range(4):
            self.runner = subprocess.Popen([PRL, "exec", VM, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                self.conn, _ = listener.accept()
                break
            except socket.timeout:
                self.runner.kill()
                self.runner.wait()
                if attempt == 3:
                    raise
        listener.close()
        self.conn.settimeout(0.05)
        self.conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.parser = xb.FrameParser()
        self.frames = []
        self.controls = []
        self.answered = False
        self.ready = b'{"t":"ready"}'

    def pump(self):
        try:
            data = self.conn.recv(65536)
        except socket.timeout:
            return
        if not data:
            return
        for kind, payload in self.parser.feed(data):
            if kind == 0x5C:
                self.controls.append(payload)
                if b'"hello"' in payload:
                    self.answered = True
                    self.conn.sendall(xb.encode_frame(0x5C, self.ready))
            else:
                self.frames.append(payload)

    def wait_ready(self):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not self.answered:
            self.pump()
        assert self.answered, "exe 没有发问候"
        # 握手和正式会话是同一条连接：等第二次问候，确认已进入会话。
        time.sleep(0.2)

    def send(self, packet):
        self.conn.sendall(xb.encode_frame(0x5A, packet))

    def take(self, want, seconds=6.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for index, packet in enumerate(self.frames):
                result = want(packet)
                if result:
                    del self.frames[index]
                    return result
            self.pump()
        raise AssertionError("等待超时")

    def close(self):
        vm(EXE, "--signal-stop")
        vm("taskkill", "/F", "/IM", "SimVoiceBridge-Windows.exe")
        self.conn.close()
        self.runner.kill()
        self.runner.wait()


def flagged(flag):
    return lambda p: (lambda t: t if t and t["flags"] & flag else None)(parse_tcp(p))


def has_data(p):
    t = parse_tcp(p)
    return t if t and t["data"] else None


class ExeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.board = FakeBoard()
        cls.board.wait_ready()
        cls.next_port = 41000

    @classmethod
    def tearDownClass(cls):
        cls.board.close()

    def tcp(self, port, sport, seq, ack, flags, data=b"", window=8192):
        self.board.send(xb.tcp_packet(xb.BOARD_IP, sport, HOST, port, seq, ack, flags, data, window))

    def handshake(self, port):
        ExeTests.next_port += 1
        sport = ExeTests.next_port
        self.tcp(port, sport, 1000, 0, xb.SYN)
        reply = self.board.take(flagged(xb.SYN))
        self.assertEqual(reply["ack"], 1001)
        self.tcp(port, sport, 1001, reply["seq"] + 1, xb.ACK)
        return sport, 1001, reply["seq"] + 1

    def listener(self):
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((HOST, 0))
        server.listen()
        server.settimeout(5)
        self.addCleanup(server.close)
        return server, server.getsockname()[1]

    def test_udp_round_trip(self):
        server, port = udp_server()
        self.board.send(xb.udp_packet(xb.BOARD_IP, 5070, HOST, port, b"ping"))
        data, address = server.recvfrom(100)
        self.assertEqual(data, b"ping")
        server.sendto(b"pong", address)
        packet = self.board.take(lambda p: p if p[9] == 17 and p[28:] == b"pong" else None)
        self.assertEqual(struct.unpack("!HH", packet[20:24]), (port, 5070))
        pseudo = packet[12:16] + packet[16:20] + struct.pack("!BBH", 0, 17, len(packet) - 20)
        self.assertEqual(xb.checksum(pseudo + packet[20:]), 0)
        server.close()

    def test_call_rate_udp(self):
        server, port = udp_server()
        server.settimeout(0.5)
        stop = threading.Event()

        def echo():
            while not stop.is_set():
                try:
                    data, address = server.recvfrom(2000)
                    server.sendto(data, address)
                except socket.timeout:
                    pass
        threading.Thread(target=echo, daemon=True).start()
        total = 150
        got = 0
        start = time.monotonic()
        for index in range(total):
            self.board.send(xb.udp_packet(xb.BOARD_IP, 5071, HOST, port, b"x" * 172))
            target = start + (index + 1) * 0.02
            while time.monotonic() < target:
                self.board.pump()
                got += len([p for p in self.board.frames if p[9] == 17])
                self.board.frames.clear()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and got < total:
            self.board.pump()
            got += len([p for p in self.board.frames if p[9] == 17])
            self.board.frames.clear()
        stop.set()
        self.assertEqual(got, total)
        server.close()

    def test_tcp_data_both_ways_and_close(self):
        server, port = self.listener()
        sport, seq, ack = self.handshake(port)
        conn, _ = server.accept()
        conn.settimeout(4)
        self.tcp(port, sport, seq, ack, xb.ACK | xb.PSH, b"hello")
        self.assertEqual(conn.recv(100), b"hello")
        conn.sendall(b"world")
        reply = self.board.take(has_data)
        self.assertEqual((reply["data"], reply["seq"]), (b"world", ack))
        ack += 5
        self.tcp(port, sport, seq + 5, ack, xb.ACK)
        conn.close()
        # 这块假板被多个测试共用，要按连接区分，别收到上一个测试的 FIN。
        finish = self.board.take(lambda p: (lambda t: t if t and t["flags"] & xb.FIN and t["dport"] == sport else None)(parse_tcp(p)))
        self.assertEqual(finish["seq"], ack)

    def test_large_download(self):
        server, port = self.listener()
        sport, seq, ack = self.handshake(port)
        conn, _ = server.accept()
        blob = bytes(i % 251 for i in range(50000))
        threading.Thread(target=conn.sendall, args=(blob,), daemon=True).start()
        received = bytearray()
        next_seq = ack
        deadline = time.monotonic() + 20
        while len(received) < len(blob) and time.monotonic() < deadline:
            item = self.board.take(lambda p: (lambda t: t if t and t["data"] and t["seq"] == next_seq else None)(parse_tcp(p)))
            self.assertLessEqual(len(item["data"]), 1200)
            received += item["data"]
            next_seq += len(item["data"])
            self.tcp(port, sport, seq, next_seq, xb.ACK)
        self.assertEqual(bytes(received), blob)
        conn.close()

    def test_retransmit(self):
        server, port = self.listener()
        self.handshake(port)
        conn, _ = server.accept()
        conn.sendall(b"lost")
        first = self.board.take(has_data)
        again = self.board.take(has_data)
        self.assertEqual((again["seq"], again["data"]), (first["seq"], b"lost"))
        conn.close()

    def test_unknown_connection_gets_reset(self):
        self.tcp(9, 49000, 5, 7, xb.ACK | xb.PSH, b"stale")
        self.assertTrue(self.board.take(flagged(xb.RST)))


class StopTests(unittest.TestCase):
    def test_stop_tells_board_to_leave(self):
        board = FakeBoard()
        try:
            board.wait_ready()
            vm(EXE, "--signal-stop")
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline and not any(b'"bye"' in c for c in board.controls):
                board.pump()
            self.assertTrue(any(b'"bye"' in c for c in board.controls), "退出时没有通知板子")
        finally:
            board.close()

    def test_lan_blocked_by_default(self):
        board = FakeBoard(allow_private=False)
        try:
            board.wait_ready()
            server, port = udp_server()
            server.settimeout(1)
            board.send(xb.udp_packet(xb.BOARD_IP, 5070, HOST, port, b"x"))
            with self.assertRaises(socket.timeout):
                server.recvfrom(10)
            server.close()
            board.send(xb.tcp_packet(xb.BOARD_IP, 40000, "192.168.1.1", 80, 1, 0, xb.SYN))
            self.assertTrue(board.take(flagged(xb.RST)))
        finally:
            board.close()


class RecordTests(unittest.TestCase):
    """记录文件放在 Mac 的共享目录，虚拟机里的 exe 写，这里读。"""
    MAC_DIR = os.path.expanduser("~/Downloads/simvoice-rec-test")
    VM_DIR = r"\\\\Mac\\Home\\Downloads\\simvoice-rec-test".replace("\\\\", "\\")

    def setUp(self):
        shutil.rmtree(self.MAC_DIR, ignore_errors=True)
        os.makedirs(self.MAC_DIR)
        self.addCleanup(shutil.rmtree, self.MAC_DIR, True)

    def log(self, board, **item):
        item["t"] = "log"
        board.conn.sendall(xb.encode_frame(0x5C, json.dumps(item, ensure_ascii=False).encode()))

    def rows(self, name, deadline=6.0):
        path = os.path.join(self.MAC_DIR, name)
        end = time.monotonic() + deadline
        while time.monotonic() < end and not os.path.exists(path):
            time.sleep(0.2)
        time.sleep(0.5)
        with open(path, encoding="utf-8-sig", newline="") as f:
            return list(csv.reader(f))

    def test_records_written_only_when_enabled(self):
        board = FakeBoard(extra=["--record-dir", self.VM_DIR])
        try:
            board.wait_ready()
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and not any(b'"log":1' in c for c in board.controls):
                board.pump()
            self.assertTrue(any(b'"log":1' in c for c in board.controls), "问候里没有请求记录")
            self.log(board, k="sms", dir="in", num="+8613300000000", body='验证码 123, 含"引号"\n第二行')
            self.log(board, k="sms", dir="out", num="10086", body="=1+1", ok=False)
            self.log(board, k="call", dir="in", num="+19295550105", ans=True, age=70, dur=65)
            self.log(board, k="call", dir="out", num="10000", ans=False, age=8, dur=0)
            sms = self.rows("sms.csv")
            self.assertEqual(sms[1][1:], ["收到", "+8613300000000", '验证码 123, 含"引号"\n第二行'])
            self.assertEqual(sms[2][1:], ["发出（未确认）", "10086", "'=1+1"])
            calls = self.rows("calls.csv")
            self.assertEqual(calls[1][1:], ["呼入", "+19295550105", "65", "已接通"])
            self.assertEqual(calls[2][1:], ["呼出", "10000", "0", "未接通"])
        finally:
            board.close()

    def test_nothing_recorded_when_disabled(self):
        board = FakeBoard()
        try:
            board.wait_ready()
            self.log(board, k="sms", dir="in", num="1", body="secret")
            time.sleep(2.5)
            board.pump()
            self.assertFalse(any(b'"log"' in c for c in board.controls), "没开记录却请求了")
            self.assertEqual(os.listdir(self.MAC_DIR), [])
        finally:
            board.close()

    def test_board_log_shown_and_requested(self):
        board = FakeBoard(extra=["--log", self.VM_DIR + "\\\\dbg.log"])
        try:
            board.wait_ready()
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and not any(b'"dbg":1' in c for c in board.controls):
                board.pump()
            self.assertTrue(any(b'"dbg":1' in c for c in board.controls), "问候里没有请求日志")
            board.conn.sendall(xb.encode_frame(0x5C, json.dumps({"t": "dbg", "m": "I sip 中文日志"}, ensure_ascii=False).encode()))
            path = os.path.join(self.MAC_DIR, "dbg.log")
            deadline = time.monotonic() + 6
            seen = ""
            while time.monotonic() < deadline and "DBG I sip 中文日志" not in seen:
                board.pump()
                try:
                    with open(path, encoding="utf-8", errors="replace") as f:
                        seen = f.read()
                except OSError:
                    seen = ""
            self.assertIn("DBG I sip 中文日志", seen)
        finally:
            board.close()

    def test_board_fallback_is_reported(self):
        log_path = "rec.log"
        board = FakeBoard(extra=["--log", self.VM_DIR + "\\" + log_path])
        try:
            board.ready = b'{"t":"ready","fallback":true}'
            board.wait_ready()
            path = os.path.join(self.MAC_DIR, log_path)
            deadline = time.monotonic() + 8
            seen = ""
            while time.monotonic() < deadline and "FALLBACK True" not in seen:
                board.pump()
                try:
                    seen = open(path, encoding="utf-8", errors="replace").read()
                except OSError:
                    seen = ""
            self.assertIn("FALLBACK True", seen)
        finally:
            board.close()


    def test_board_info_and_wifi_setup(self):
        # 新脚本的 ready 带板子信息；配 Wi‑Fi 命令装在控制帧里来回。
        log_path = "setup.log"
        board = FakeBoard(extra=["--log", self.VM_DIR + "\\" + log_path, "--setup-scan"])
        try:
            board.ready = b'{"t":"ready","ver":"2.1.1","model":"Air8000W_A17","net":"usb","wifi":true,"bridge":true}'
            board.wait_ready()
            path = os.path.join(self.MAC_DIR, log_path)
            deadline = time.monotonic() + 10
            seen, replied = "", False
            while time.monotonic() < deadline and "SETUP" not in seen:
                board.pump()
                if not replied and any(b'"setup"' in c and b'"scan"' in c for c in board.controls):
                    board.conn.sendall(xb.encode_frame(0x5C, json.dumps(
                        {"t": "setup", "r": {"t": "scan", "list": [{"ssid": "家里", "rssi": -40, "ch": 6}]}}, ensure_ascii=False).encode()))
                    replied = True
                try:
                    seen = open(path, encoding="utf-8", errors="replace").read()
                except OSError:
                    seen = ""
            self.assertIn("BOARD Air8000W_A17 2.1.1 usb True", seen)
            self.assertTrue(replied, "exe 没有发配网扫描命令")
            self.assertIn("SETUP", seen)
            self.assertIn("家里", seen)
        finally:
            board.close()


if __name__ == "__main__":
    unittest.main(verbosity=1)

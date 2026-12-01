#!/usr/bin/env python3
"""原生 App 桥接核心的测试：用虚拟串口扮演板子，连本机的真实 socket。不需要板子。

用法：python3 test_app.py <SimVoiceBridge 可执行文件>
"""
import csv
import json
import os
import pty
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tty
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import simvoice_bridge as xb  # 复用报文工具

BINARY = sys.argv.pop(1) if len(sys.argv) > 1 else None


def udp_server():
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    server.settimeout(3)
    return server, server.getsockname()[1]


class FakeBoard:
    """通过虚拟串口和 App 对话的假板子。"""

    def __init__(self, allow_private=True, dns_port=None, extra=(), stdout=subprocess.DEVNULL):
        self.master, slave = pty.openpty()
        tty.setraw(self.master)
        args = [BINARY, "--cli", "--port", os.ttyname(slave)]
        if allow_private:
            args.append("--allow-private")
        if dns_port:
            args += ["--dns-port", str(dns_port)]
        args += list(extra)
        self.process = subprocess.Popen(args, stdout=stdout)
        os.close(slave)
        self.parser = xb.FrameParser()
        self.frames = []
        self.controls = []
        self.answered = False

    def pump(self, seconds=0.05):
        if select.select([self.master], [], [], seconds)[0]:
            for kind, payload in self.parser.feed(os.read(self.master, 65536)):
                if kind == 0x5C:
                    self.controls.append(payload)
                    if b'"hello"' in payload:
                        os.write(self.master, xb.encode_frame(0x5C, b'{"t":"ready"}'))
                        self.answered = True
                else:
                    self.frames.append(payload)

    def wait_ready(self):
        deadline = time.monotonic() + 5
        while not self.answered and time.monotonic() < deadline:
            self.pump()
        assert self.answered, "App 没有发问候"

    def send(self, packet):
        os.write(self.master, xb.encode_frame(0x5A, packet))

    def take(self, want, seconds=4.0):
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
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        os.close(self.master)


def parse_tcp(packet):
    assert xb.checksum(packet[:20]) == 0, "IP 校验和错误"
    if packet[9] != 6:
        return None
    src, dst, payload = packet[12:16], packet[16:20], packet[20:]
    pseudo = src + dst + struct.pack("!BBH", 0, 6, len(payload))
    assert xb.checksum(pseudo + payload) == 0, "TCP 校验和错误"
    sport, dport, seq, ack, offset, flags, window = struct.unpack("!HHIIBBH", payload[:16])
    return dict(seq=seq, ack=ack, flags=flags, data=payload[(offset >> 4) * 4:])


class AppTests(unittest.TestCase):
    def setUp(self):
        self.board = FakeBoard()
        self.board.wait_ready()

    def tearDown(self):
        self.board.close()

    def tcp(self, port, seq, ack, flags, data=b"", window=8192):
        self.board.send(xb.tcp_packet(xb.BOARD_IP, 40000, "127.0.0.1", port, seq, ack, flags, data, window))

    def handshake(self, port):
        self.tcp(port, 1000, 0, xb.SYN)
        reply = self.board.take(lambda p: (lambda t: t if t and t["flags"] & xb.SYN else None)(parse_tcp(p)))
        self.assertEqual(reply["ack"], 1001)
        self.tcp(port, 1001, reply["seq"] + 1, xb.ACK)
        return 1001, reply["seq"] + 1

    def listener(self):
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(3)
        self.addCleanup(server.close)
        return server, server.getsockname()[1]

    def test_udp_round_trip(self):
        server, port = udp_server()
        self.board.send(xb.udp_packet(xb.BOARD_IP, 5070, "127.0.0.1", port, b"ping"))
        data, address = server.recvfrom(100)
        self.assertEqual(data, b"ping")
        server.sendto(b"pong", address)
        packet = self.board.take(lambda p: p if p[9] == 17 else None)
        self.assertEqual(xb.checksum(packet[:20]), 0)
        self.assertEqual(struct.unpack("!HH", packet[20:24]), (port, 5070))
        self.assertEqual(packet[28:], b"pong")
        pseudo = packet[12:16] + packet[16:20] + struct.pack("!BBH", 0, 17, len(packet) - 20)
        self.assertEqual(xb.checksum(pseudo + packet[20:]), 0)
        server.close()

    def test_call_rate_udp(self):
        server, port = udp_server()
        server.settimeout(0.5)
        echo_stop = threading.Event()
        def echo():
            while not echo_stop.is_set():
                try:
                    data, address = server.recvfrom(2000)
                    server.sendto(data, address)
                except socket.timeout:
                    pass
        threading.Thread(target=echo, daemon=True).start()
        total = 150
        payload = b"x" * 172
        got = 0
        start = time.monotonic()
        for index in range(total):
            self.board.send(xb.udp_packet(xb.BOARD_IP, 5070, "127.0.0.1", port, payload))
            target = start + (index + 1) * 0.02
            while time.monotonic() < target:
                self.board.pump(0.002)
                got += len(self.board.frames)
                self.board.frames.clear()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and got < total:
            self.board.pump(0.05)
            got += len(self.board.frames)
            self.board.frames.clear()
        echo_stop.set()
        self.assertEqual(got, total)
        server.close()

    def test_tcp_data_both_ways_and_close(self):
        server, port = self.listener()
        seq, ack = self.handshake(port)
        conn, _ = server.accept()
        conn.settimeout(3)
        self.tcp(port, seq, ack, xb.ACK | xb.PSH, b"hello")
        self.assertEqual(conn.recv(100), b"hello")
        conn.sendall(b"world")
        reply = self.board.take(lambda p: (lambda t: t if t and t["data"] else None)(parse_tcp(p)))
        self.assertEqual((reply["data"], reply["seq"]), (b"world", ack))
        ack += 5
        self.tcp(port, seq + 5, ack, xb.ACK)
        conn.close()
        finish = self.board.take(lambda p: (lambda t: t if t and t["flags"] & xb.FIN else None)(parse_tcp(p)))
        self.assertEqual(finish["seq"], ack)

    def test_large_download(self):
        server, port = self.listener()
        seq, ack = self.handshake(port)
        conn, _ = server.accept()
        blob = bytes(i % 251 for i in range(50000))
        threading.Thread(target=conn.sendall, args=(blob,), daemon=True).start()
        received = bytearray()
        next_seq = ack
        deadline = time.monotonic() + 10
        while len(received) < len(blob) and time.monotonic() < deadline:
            item = self.board.take(lambda p: (lambda t: t if t and t["data"] and t["seq"] == next_seq else None)(parse_tcp(p)))
            self.assertLessEqual(len(item["data"]), 1200)
            received += item["data"]
            next_seq += len(item["data"])
            self.tcp(port, seq, next_seq, xb.ACK)
        self.assertEqual(bytes(received), blob)
        conn.close()

    def test_retransmit(self):
        server, port = self.listener()
        self.handshake(port)
        conn, _ = server.accept()
        conn.sendall(b"lost")
        first = self.board.take(lambda p: (lambda t: t if t and t["data"] else None)(parse_tcp(p)))
        again = self.board.take(lambda p: (lambda t: t if t and t["data"] else None)(parse_tcp(p)))
        self.assertEqual((again["seq"], again["data"]), (first["seq"], b"lost"))
        conn.close()

    def test_refused_and_unknown_get_reset(self):
        server, port = self.listener()
        server.close()
        self.tcp(port, 1, 0, xb.SYN)
        self.assertTrue(self.board.take(lambda p: (lambda t: t if t and t["flags"] & xb.RST else None)(parse_tcp(p))))
        self.tcp(port + 1 if port < 65000 else port - 1, 5, 7, xb.ACK | xb.PSH, b"stale")
        self.assertTrue(self.board.take(lambda p: (lambda t: t if t and t["flags"] & xb.RST else None)(parse_tcp(p))))

    def test_quit_tells_board_to_leave(self):
        self.board.process.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and not any(b'"bye"' in c for c in self.board.controls):
            self.board.pump()
        self.assertTrue(any(b'"bye"' in c for c in self.board.controls), "退出时没有通知板子")
        self.assertEqual(self.board.process.wait(timeout=4), 0)


class PortSelectionTests(unittest.TestCase):
    def test_missing_selected_port_keeps_running(self):
        process = subprocess.Popen([BINARY, "--cli", "--port", "/dev/does-not-exist"], stdout=subprocess.PIPE, text=True)
        try:
            self.assertIn("selectedUnavailable", process.stdout.readline())
            self.assertIsNone(process.poll())
        finally:
            process.kill()
            process.wait()
            process.stdout.close()

    def test_port_that_never_answers_is_reported(self):
        master, slave = pty.openpty()
        process = subprocess.Popen([BINARY, "--cli", "--port", os.ttyname(slave)], stdout=subprocess.PIPE, text=True)
        try:
            self.assertIn("selectedNoAnswer", process.stdout.readline())
        finally:
            process.kill()
            process.wait()
            process.stdout.close()
            os.close(slave)
            os.close(master)

    def test_list_ports_runs(self):
        output = subprocess.run([BINARY, "--cli", "--list-ports"], capture_output=True, text=True, timeout=10)
        self.assertEqual(output.returncode, 0)
        self.assertNotIn("Bluetooth", output.stdout)


class PrivateAddressTests(unittest.TestCase):
    def test_lan_blocked_by_default(self):
        board = FakeBoard(allow_private=False)
        try:
            board.wait_ready()
            server, port = udp_server()
            server.settimeout(0.5)
            board.send(xb.udp_packet(xb.BOARD_IP, 5070, "127.0.0.1", port, b"x"))
            with self.assertRaises(socket.timeout):
                server.recvfrom(10)
            server.close()
            board.send(xb.tcp_packet(xb.BOARD_IP, 40000, "192.168.1.1", 80, 1, 0, xb.SYN))
            self.assertTrue(board.take(lambda p: (lambda t: t if t and t["flags"] & xb.RST else None)(parse_tcp(p))))
        finally:
            board.close()


class DnsTests(unittest.TestCase):
    def test_dns_relayed_and_reply_from_bridge_ip(self):
        server, port = udp_server()
        board = FakeBoard(dns_port=port)
        try:
            board.wait_ready()
            board.send(xb.udp_packet(xb.BOARD_IP, 5000, xb.BRIDGE_IP, 53, b"query"))
            data, address = server.recvfrom(100)
            self.assertEqual(data, b"query")
            server.sendto(b"answer", address)
            packet = board.take(lambda p: p if p[9] == 17 else None)
            self.assertEqual(socket.inet_ntoa(packet[12:16]), xb.BRIDGE_IP)
            self.assertEqual(struct.unpack("!H", packet[20:22])[0], 53)
            self.assertEqual(packet[28:], b"answer")
        finally:
            board.close()
            server.close()


class RecordTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)

    def log(self, board, **item):
        item["t"] = "log"
        os.write(board.master, xb.encode_frame(0x5C, json.dumps(item, ensure_ascii=False).encode()))

    def rows(self, name):
        path = os.path.join(self.folder, name)
        end = time.monotonic() + 4
        while time.monotonic() < end and not os.path.exists(path):
            time.sleep(0.05)
        time.sleep(0.3)
        with open(path, encoding="utf-8-sig", newline="") as f:
            return list(csv.reader(f))

    def test_records_written_only_when_enabled(self):
        board = FakeBoard(extra=["--record-dir", self.folder])
        try:
            board.wait_ready()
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
            self.assertEqual(os.stat(os.path.join(self.folder, "sms.csv")).st_mode & 0o777, 0o600)
        finally:
            board.close()

    def test_board_log_shown_and_requested(self):
        path = os.path.join(self.folder, "out.txt")
        with open(path, "wb") as out:
            board = FakeBoard(stdout=out)
        try:
            board.wait_ready()
            self.assertTrue(any(b'"dbg":1' in c for c in board.controls), "问候里没有请求日志")
            os.write(board.master, xb.encode_frame(0x5C, json.dumps({"t": "dbg", "m": "I sip 中文日志"}, ensure_ascii=False).encode()))
            end = time.monotonic() + 3
            seen = ""
            while time.monotonic() < end and "DBG I sip 中文日志" not in seen:
                board.pump()
                seen = open(path, encoding="utf-8", errors="replace").read()
            self.assertIn("DBG I sip 中文日志", seen)
        finally:
            board.close()

    def test_nothing_recorded_when_disabled(self):
        board = FakeBoard()
        try:
            board.wait_ready()
            self.log(board, k="sms", dir="in", num="1", body="secret")
            time.sleep(0.5)
            board.pump()
            self.assertFalse(any(b'"log"' in c for c in board.controls))
            self.assertEqual(os.listdir(self.folder), [])
        finally:
            board.close()


if __name__ == "__main__":
    unittest.main(verbosity=1)

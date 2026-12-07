"""桥接核心测试：用脚本扮演板子的 lwIP，连本机的真实 socket。不需要板子。"""
import socket
import struct
import threading
import time
import unittest

import simvoice_bridge as xb


def parse_ip(packet):
    self_check = xb.checksum(packet[:20])
    assert self_check == 0, "IP 校验和错误"
    return socket.inet_ntoa(packet[12:16]), socket.inet_ntoa(packet[16:20]), packet[9], packet[20:]


class FakeBoard:
    """扮演板子：发包，收 Bridge 回的包。"""

    def __init__(self):
        self.packets = []
        self.bridge = xb.Bridge(lambda kind, payload: self.packets.append(payload), allow_private=True,
                                dns_upstreams=("127.0.0.1",))

    def pump(self, until, seconds=2.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.bridge.poll(0.01)
            result = until()
            if result:
                return result
        raise AssertionError("等待超时")

    def take_tcp(self, seconds=2.0, want=None):
        def check():
            for index, packet in enumerate(self.packets):
                src, dst, protocol, payload = parse_ip(packet)
                if protocol != 6:
                    continue
                pseudo = socket.inet_aton(src) + socket.inet_aton(dst) + struct.pack("!BBH", 0, 6, len(payload))
                assert xb.checksum(pseudo + payload) == 0, "TCP 校验和错误"
                sport, dport, seq, ack, offset, flags, window = struct.unpack("!HHIIBBH", payload[:16])
                item = dict(seq=seq, ack=ack, flags=flags, data=payload[(offset >> 4) * 4:], sport=sport, dport=dport)
                if want is None or want(item):
                    del self.packets[index]
                    return item
            return None
        return self.pump(check, seconds)

    def send_tcp(self, dport, seq, ack, flags, data=b"", window=8192):
        self.bridge.handle_packet(xb.tcp_packet(xb.BOARD_IP, 40000, "127.0.0.1", dport, seq, ack, flags, data, window))


class TcpServer:
    def __init__(self):
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        self.received = bytearray()
        self.conn = None
        self.accepted = threading.Event()
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        self.conn, _ = self.listener.accept()
        self.accepted.set()

    def close(self):
        if self.conn:
            self.conn.close()
        self.listener.close()


def handshake(board, port, seq=1000):
    board.send_tcp(port, seq, 0, xb.SYN)
    reply = board.take_tcp(want=lambda p: p["flags"] & xb.SYN)
    assert reply["ack"] == seq + 1
    board.send_tcp(port, seq + 1, reply["seq"] + 1, xb.ACK)
    return seq + 1, reply["seq"] + 1


class UdpTests(unittest.TestCase):
    def test_udp_round_trip(self):
        board = FakeBoard()
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        board.bridge.handle_packet(xb.udp_packet(xb.BOARD_IP, 5070, "127.0.0.1", port, b"ping"))
        data, address = server.recvfrom(100)
        self.assertEqual(data, b"ping")
        server.sendto(b"pong", address)
        board.pump(lambda: board.packets)
        src, dst, protocol, payload = parse_ip(board.packets[0])
        self.assertEqual((src, dst, protocol), ("127.0.0.1", xb.BOARD_IP, 17))
        self.assertEqual(struct.unpack("!HH", payload[:4]), (port, 5070))
        self.assertEqual(payload[8:], b"pong")
        pseudo = socket.inet_aton(src) + socket.inet_aton(dst) + struct.pack("!BBH", 0, 17, len(payload))
        self.assertEqual(xb.checksum(pseudo + payload), 0)
        board.bridge.close(); server.close()

    def test_dns_goes_to_upstream_and_reply_comes_from_bridge_ip(self):
        board = FakeBoard()
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            server.bind(("127.0.0.1", 53))
        except OSError:
            self.skipTest("53 端口不可用")
        board.bridge.handle_packet(xb.udp_packet(xb.BOARD_IP, 5000, xb.BRIDGE_IP, 53, b"q"))
        data, address = server.recvfrom(100)
        server.sendto(b"a", address)
        board.pump(lambda: board.packets)
        self.assertEqual(parse_ip(board.packets[0])[0], xb.BRIDGE_IP)
        board.bridge.close(); server.close()

    def test_private_address_blocked_by_default(self):
        sent = []
        bridge = xb.Bridge(lambda kind, payload: sent.append(payload))
        for address in ("192.168.1.1", "10.0.0.1", "127.0.0.1", "169.254.169.254"):
            bridge.handle_packet(xb.udp_packet(xb.BOARD_IP, 5000, address, 80, b"x"))
            bridge.handle_packet(xb.tcp_packet(xb.BOARD_IP, 5000, address, 80, 1, 0, xb.SYN))
        self.assertEqual(bridge.udp_flows, {})
        self.assertEqual(bridge.tcp_flows, {})
        self.assertEqual(bridge.stats["dropped"], 4)
        self.assertTrue(all(parse_ip(p)[2] == 6 for p in sent))   # TCP 回 RST，板子不用等超时


class TcpTests(unittest.TestCase):
    def setUp(self):
        self.board = FakeBoard()
        self.server = TcpServer()

    def tearDown(self):
        self.board.bridge.close()
        self.server.close()

    def test_handshake_and_data_both_ways(self):
        seq, ack = handshake(self.board, self.server.port)
        self.assertTrue(self.server.accepted.wait(2))
        self.board.send_tcp(self.server.port, seq, ack, xb.ACK | xb.PSH, b"hello")
        reply = self.board.take_tcp(want=lambda p: p["ack"] == seq + 5)
        self.assertEqual(reply["data"], b"")
        self.server.conn.settimeout(2)
        self.assertEqual(self.server.conn.recv(100), b"hello")
        self.server.conn.sendall(b"world")
        reply = self.board.take_tcp(want=lambda p: p["data"])
        self.assertEqual((reply["data"], reply["seq"]), (b"world", ack))

    def test_large_download_respects_inflight_limit_and_acks(self):
        seq, ack = handshake(self.board, self.server.port)
        self.server.accepted.wait(2)
        blob = bytes(i % 251 for i in range(50000))
        threading.Thread(target=self.server.conn.sendall, args=(blob,), daemon=True).start()
        received = bytearray()
        next_seq = ack
        deadline = time.monotonic() + 8
        while len(received) < len(blob) and time.monotonic() < deadline:
            item = self.board.take_tcp(want=lambda p: p["data"] and p["seq"] == next_seq)
            self.assertLessEqual(len(item["data"]), xb.TCP_MSS)
            received += item["data"]
            next_seq += len(item["data"])
            flow = next(iter(self.board.bridge.tcp_flows.values()))
            self.assertLessEqual(len(flow.unacked), xb.TCP_MAX_INFLIGHT + xb.TCP_MSS * 4)
            self.board.send_tcp(self.server.port, seq, next_seq, xb.ACK)
        self.assertEqual(bytes(received), blob)

    def test_retransmit_when_board_does_not_ack(self):
        seq, ack = handshake(self.board, self.server.port)
        self.server.accepted.wait(2)
        self.server.conn.sendall(b"lost")
        first = self.board.take_tcp(want=lambda p: p["data"])
        again = self.board.take_tcp(seconds=3, want=lambda p: p["data"])
        self.assertEqual((again["seq"], again["data"]), (first["seq"], b"lost"))

    def test_out_of_order_data_not_forwarded(self):
        seq, ack = handshake(self.board, self.server.port)
        self.server.accepted.wait(2)
        self.board.send_tcp(self.server.port, seq + 100, ack, xb.ACK, b"later")
        reply = self.board.take_tcp()
        self.assertEqual(reply["ack"], seq)    # 仍在等前面的数据
        self.board.send_tcp(self.server.port, seq, ack, xb.ACK, b"first")
        self.board.pump(lambda: True, 0.1)
        self.server.conn.settimeout(1)
        self.assertEqual(self.server.conn.recv(100), b"first")

    def test_remote_close_and_board_close(self):
        seq, ack = handshake(self.board, self.server.port)
        self.server.accepted.wait(2)
        self.server.conn.close()
        fin = self.board.take_tcp(want=lambda p: p["flags"] & xb.FIN)
        self.board.send_tcp(self.server.port, seq, fin["seq"] + 1, xb.ACK | xb.FIN)
        self.board.pump(lambda: not self.board.bridge.tcp_flows)
        self.server.conn = None

    def test_board_close_reaches_remote(self):
        seq, ack = handshake(self.board, self.server.port)
        self.server.accepted.wait(2)
        self.board.send_tcp(self.server.port, seq, ack, xb.ACK | xb.FIN)
        self.board.take_tcp(want=lambda p: p["ack"] == seq + 1)
        self.server.conn.settimeout(2)
        self.assertEqual(self.server.conn.recv(10), b"")

    def test_board_reset_closes_flow(self):
        seq, ack = handshake(self.board, self.server.port)
        self.board.send_tcp(self.server.port, seq, ack, xb.RST)
        self.assertEqual(self.board.bridge.tcp_flows, {})

    def test_connection_refused_sends_reset(self):
        port = self.server.port
        self.server.listener.close()
        time.sleep(0.05)
        self.board.send_tcp(port, 1, 0, xb.SYN)
        reply = self.board.take_tcp(want=lambda p: p["flags"] & xb.RST)
        self.assertTrue(reply)
        self.assertEqual(self.board.bridge.tcp_flows, {})

    def test_unknown_connection_gets_reset(self):
        self.board.send_tcp(self.server.port, 5, 7, xb.ACK | xb.PSH, b"stale")
        self.assertTrue(self.board.take_tcp(want=lambda p: p["flags"] & xb.RST))


class FrameTests(unittest.TestCase):
    def test_parser_handles_split_and_noise(self):
        parser = xb.FrameParser()
        raw = b"\x00\x01" + xb.encode_frame(0x5A, b"abc") + xb.encode_frame(0x5C, b"{}")
        frames = []
        for index in range(len(raw)):
            frames += parser.feed(raw[index:index + 1])
        self.assertEqual(frames, [(0x5A, b"abc"), (0x5C, b"{}")])

    def test_system_name_is_known(self):
        self.assertIn(xb.detect_system(), ("windows", "macos", "linux", "synology", "fnos"))


class SyncManifestTest(unittest.TestCase):
    def test_manifest_skips_comments_and_escapes(self):
        import simvoice_sync
        text = "# v 1\n# mirror https://x\n" + "a" * 64 + "  ok/file.soc\n" + "b" * 64 + "  ../evil\n" + "c" * 64 + "  /abs\n"
        self.assertEqual(simvoice_sync.parse_manifest(text), [("a" * 64, "ok/file.soc")])

    def test_server_forced_https(self):
        import simvoice_sync
        self.assertEqual(simvoice_sync.normalize_server("http://a.example.test/"), "https://a.example.test")


if __name__ == "__main__":
    unittest.main()

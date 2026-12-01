""" 定时静音 / 定时关机（2026-11-30）。"""
import io
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import quiet
import server
import voice_storage

SH = ZoneInfo("Asia/Shanghai")


def at(text, tz=SH):
    """'2026-12-01 23:30' 在某时区的时间戳。"""
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=tz).timestamp()


class QuietModuleTests(unittest.TestCase):
    def cfg(self, **values):
        return {**quiet.DEFAULTS, "quiet_mode": "mute", **values}

    def test_overnight_window(self):
        cfg = self.cfg(quiet_start="23:00", quiet_end="07:00")
        self.assertEqual(quiet.active(cfg, at("2026-12-01 22:59"))[0], None)
        mode, until = quiet.active(cfg, at("2026-12-01 23:00"))
        self.assertEqual((mode, until), ("mute", at("2026-12-02 07:00")))
        self.assertEqual(quiet.active(cfg, at("2026-12-02 06:59"))[0], "mute")   # 跨午夜那半段
        self.assertEqual(quiet.active(cfg, at("2026-12-02 07:00"))[0], None)

    def test_daytime_window_and_weekdays(self):
        # 只在周一（0）13:00-14:00。2026-11-30 是周一。
        cfg = self.cfg(quiet_start="13:00", quiet_end="14:00", quiet_days=[0])
        self.assertEqual(quiet.active(cfg, at("2026-11-30 13:30"))[0], "mute")
        self.assertEqual(quiet.active(cfg, at("2026-12-01 13:30"))[0], None)
        # 跨午夜的时段按「开始那天」算星期：周一 23:00 开始的到周二 07:00 都算。
        cfg = self.cfg(quiet_days=[0])
        self.assertEqual(quiet.active(cfg, at("2026-12-01 06:00"))[0], "mute")
        self.assertEqual(quiet.active(cfg, at("2026-12-01 23:30"))[0], None)

    def test_timezone(self):
        cfg = self.cfg(quiet_tz="America/Toronto")
        toronto = ZoneInfo("America/Toronto")
        self.assertEqual(quiet.active(cfg, at("2026-12-01 23:30", toronto))[0], "mute")
        # 同一时刻在北京是下午，按北京时间就不在时段里。
        self.assertEqual(quiet.active(self.cfg(), at("2026-12-01 23:30", toronto))[0], None)

    def test_off_and_skip(self):
        self.assertEqual(quiet.active({**quiet.DEFAULTS}, at("2026-12-01 23:30"))[0], None)
        cfg = self.cfg(quiet_skip_until=at("2026-12-02 07:00"))
        self.assertEqual(quiet.active(cfg, at("2026-12-01 23:30"))[0], None)
        self.assertEqual(quiet.current_window(cfg, at("2026-12-01 23:30")),
                         (int(at("2026-12-01 23:00")), int(at("2026-12-02 07:00"))))
        self.assertEqual(quiet.active(cfg, at("2026-12-02 23:30"))[0], "mute")   # 下一段照常

    def test_board_windows(self):
        self.assertEqual(quiet.board_windows(self.cfg(), at("2026-12-01 12:00")), [])   # 静音不关机
        wins = quiet.board_windows(self.cfg(quiet_mode="poweroff"), at("2026-12-01 12:00"))
        self.assertEqual(wins[0], [int(at("2026-12-01 23:00")), int(at("2026-12-02 07:00"))])
        self.assertGreaterEqual(len(wins), 8)
        self.assertTrue(all(b[0] > a[1] for a, b in zip(wins, wins[1:])))

    def test_validate(self):
        self.assertEqual(quiet.validate({"quiet_mode": "poweroff", "answer_mode": "x", "quiet_days": [3, 1, 1]}),
                         {"quiet_mode": "poweroff", "quiet_days": [1, 3]})
        for bad in ({"quiet_mode": "sleep"}, {"quiet_start": "24:00"}, {"quiet_end": "7:00"},
                    {"quiet_days": []}, {"quiet_days": [7]}, {"quiet_tz": "Mars/Base"},
                    {"quiet_tz": "../etc/passwd"}, {"quiet_answer": 1},
                    {"quiet_start": "08:00", "quiet_end": "08:00"}):
            with self.assertRaises(ValueError, msg=bad):
                quiet.validate(bad)
        # quiet_skip_until 只能由服务器写
        self.assertEqual(quiet.validate({"quiet_skip_until": 9e9}), {})

    def test_bad_stored_values_fall_back(self):
        cfg = quiet.config({"quiet_mode": "x", "quiet_start": "nope", "quiet_tz": "Bad/Zone", "quiet_days": "1"})
        self.assertEqual((cfg["quiet_mode"], cfg["quiet_start"], cfg["quiet_tz"], cfg["quiet_days"]),
                         ("off", "23:00", "Asia/Shanghai", list(range(7))))


class QuietApiTests(unittest.TestCase):
    def setUp(self):
        server._claim_failures.clear()
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name) / "voice"
        self.root.mkdir()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        server.register_legacy_device(self.path, "d" * 32)
        voice_storage.init(str(self.root), server.DEFAULTS)
        self.api = server.handler(self.path, "a" * 32, "d" * 32, None, str(self.root))
        self.pushes = []
        self._push = server.notify_push
        server.notify_push = lambda *args, **kw: self.pushes.append(args[3:5])

    def tearDown(self):
        server.notify_push = self._push
        self.folder.cleanup()

    def call(self, route, body=None, token="a" * 32):
        payload = json.dumps(body).encode() if body is not None else b""
        raw = (f"{'POST' if body is not None else 'GET'} /v1/{route} HTTP/1.0\r\n"
               f"Authorization: Bearer {token}\r\nContent-Length: {len(payload)}\r\n\r\n").encode() + payload

        class Connection:
            output = bytearray()

            def makefile(self, *_):
                return io.BytesIO(raw)

            def sendall(self, data):
                self.output.extend(data)

        connection = Connection()
        self.api(connection, ("127.0.0.1", 1), None)
        headers, response = bytes(connection.output).split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(response)

    def set_board(self, version="2.4.7", net="wifi"):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET version=?, net=? WHERE id=1", (version, net))
        db.commit(); db.close()

    def test_poweroff_only_on_wifi_or_bridge(self):
        self.set_board(net="cellular")
        code, data = self.call("devices/1/quiet", {"quiet_mode": "poweroff"})
        self.assertEqual((code, data.get("code")), (400, "poweroff_not_allowed"))
        self.assertIn("4G", data["error"])
        status = self.call("devices/1/quiet")[1]
        self.assertFalse(status["poweroff_allowed"])
        self.assertEqual(self.call("devices/1/quiet", {"quiet_mode": "mute"})[0], 200)   # 静音可以
        self.set_board(version="2.4.6", net="wifi")
        code, data = self.call("devices/1/quiet", {"quiet_mode": "poweroff"})
        self.assertEqual(code, 400)
        self.assertIn("太旧", data["error"])
        for net in ("wifi", "usb"):
            self.set_board(net=net)
            self.assertEqual(self.call("devices/1/quiet", {"quiet_mode": "poweroff"})[0], 200)
            self.assertTrue(self.call("devices/1/quiet")[1]["poweroff_allowed"])

    def always(self, mode="mute", **extra):
        """设一段「整天都在」的时段：00:00 → 23:59，每天。"""
        body = {"quiet_mode": mode, "quiet_start": "00:00", "quiet_end": "23:59", **extra}
        code, data = self.call("devices/1/quiet", body)
        self.assertEqual(code, 200, data)
        return data

    def test_get_set_and_keep_with_answer_settings(self):
        code, data = self.call("devices/1/quiet")
        self.assertEqual(code, 200)
        self.assertEqual(data["config"]["quiet_mode"], "off")
        self.assertIsNone(data["active"])
        data = self.always(quiet_tz="Asia/Shanghai", quiet_answer=True)
        self.assertEqual(data["active"], "mute")
        # 改接听设置（整份覆盖）不能把静音设置冲掉
        self.assertEqual(self.call("devices/1/settings", {"answer_delay": 10})[0], 200)
        self.assertEqual(self.call("devices/1/quiet")[1]["config"]["quiet_answer"], True)
        self.assertEqual(self.call("devices/1/settings", {})[0], 200)
        self.assertEqual(self.call("devices/1/quiet")[1]["config"]["quiet_mode"], "mute")
        # 只改时区：其余不动
        self.assertEqual(self.call("devices/1/quiet", {"quiet_tz": "Europe/London"})[1]["config"]["quiet_start"], "00:00")
        self.assertEqual(self.call("devices/1/quiet", {"quiet_tz": "Nowhere/City"})[0], 400)
        self.assertEqual(self.call("devices/999/quiet")[0], 404)
        self.assertEqual(self.call("devices/999/quiet", {"quiet_mode": "mute"})[0], 404)

    def test_skip_current(self):
        self.always()
        data = self.call("devices/1/quiet", {"skip_current": True})[1]
        self.assertIsNone(data["active"])
        self.assertTrue(data["skipped"])
        # 再改时段：跳过作废
        self.assertEqual(self.always()["active"], "mute")

    def test_sms_and_call_in_mute_are_marked_not_pushed(self):
        self.always()
        device = lambda route, body: self.call("device/" + route, body, token="d" * 32)
        self.assertEqual(device("incoming", {"id": "s1", "number": "+8613800000000", "body": "hi"})[0], 200)
        self.assertEqual(device("call", {"id": "c1", "number": "+8613800000000",
                                         "direction": "incoming", "state": "ringing"})[0], 200)
        self.assertEqual(device("call", {"id": "c1", "number": "+8613800000000",
                                         "direction": "incoming", "state": "missed"})[0], 200)
        self.assertEqual(self.pushes, [])
        db = sqlite3.connect(self.path)
        self.assertEqual(db.execute("SELECT quiet FROM messages").fetchone()[0], "mute")
        self.assertEqual(db.execute("SELECT quiet FROM calls").fetchone()[0], "mute")
        db.close()
        calls = self.call("calls?after=0")[1]["items"]
        self.assertEqual({c["quiet"] for c in calls}, {"mute"})
        self.assertEqual(self.call("messages")[1][0]["quiet"], "mute")
        # 关掉静音后照常推送、不打标
        self.assertEqual(self.call("devices/1/quiet", {"quiet_mode": "off"})[0], 200)
        device("incoming", {"id": "s2", "number": "+8613800000000", "body": "hi2"})
        self.assertEqual(len(self.pushes), 1)
        db = sqlite3.connect(self.path)
        self.assertIsNone(db.execute("SELECT quiet FROM messages WHERE id LIKE '%s2'").fetchone()[0])
        db.close()

    def test_poll_windows_fly_and_sms_hold(self):
        poll = lambda **extra: self.call("device/poll", {"ready": True, **extra}, token="d" * 32)[1]
        self.assertEqual(poll()["quiet"]["off"], [])
        self.always("mute")
        self.assertEqual(poll()["quiet"]["off"], [])          # 静音不关机
        self.set_board()
        self.always("poweroff")
        windows = poll()["quiet"]["off"]
        self.assertTrue(windows and windows[0][0] <= poll()["quiet"]["now"] < windows[0][1])
        # 排一条要发的短信：板子关着手机网络时不领，开了再领
        db = sqlite3.connect(self.path)
        db.execute("INSERT INTO messages(id,number,body,direction,status,created_at,device_id,owner_id) "
                   "VALUES('q1','+8613800000000','x','outbound','queued',?,1,NULL)",
                   (datetime.now(SH).isoformat(),))
        db.commit(); db.close()
        self.assertIsNone(poll(quiet_fly=1)["command"])
        status = self.call("devices/1/quiet")[1]
        self.assertTrue(status["fly"])
        item = next(x for x in self.call("devices")[1]["items"] if x["id"] == 1)
        self.assertTrue(item["quiet_fly"])
        self.assertEqual(poll(quiet_fly=0)["command"]["id"], "q1")
        self.assertFalse(self.call("devices/1/quiet")[1]["fly"])

    def test_summary_when_window_ends(self):
        self.always(quiet_answer=True)
        device = lambda route, body: self.call("device/" + route, body, token="d" * 32)
        server.quiet_watch(self.path, str(self.root))          # 进入时段：记下
        device("incoming", {"id": "s1", "number": "+8613800000000", "body": "hi"})
        device("call", {"id": "c1", "number": "+861", "direction": "incoming", "state": "ringing"})
        device("call", {"id": "c1", "number": "+861", "direction": "incoming", "state": "answered"})
        device("call", {"id": "c2", "number": "+862", "direction": "incoming", "state": "missed"})
        self.assertEqual(self.pushes, [])
        self.call("devices/1/quiet", {"quiet_mode": "off"})
        server.quiet_watch(self.path, str(self.root))          # 结束：发一条汇总
        self.assertEqual(len(self.pushes), 1)
        title, text = self.pushes[0]
        self.assertIn("静音结束", title)
        self.assertIn("2 个来电（1 个已自动接听留言）", text)
        self.assertIn("1 条短信", text)
        server.quiet_watch(self.path, str(self.root))          # 只发一次
        self.assertEqual(len(self.pushes), 1)

    def test_poweroff_summary(self):
        self.set_board()
        self.always("poweroff")
        server.quiet_watch(self.path, str(self.root))
        self.call("devices/1/quiet", {"skip_current": True})
        server.quiet_watch(self.path, str(self.root))
        self.assertEqual(len(self.pushes), 1)
        self.assertIn("已开机", self.pushes[0][0])

    def test_quiet_read_failure_does_not_turn_board_on(self):
        # 语音库读不到时：poll 不带走 quiet（板子保持飞行模式），状态接口明确报 config_error。
        self.set_board()
        self.always("poweroff")
        old = server.voice_storage.settings_for
        server.voice_storage.settings_for = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("x"))
        try:
            poll = self.call("device/poll", {"ready": True}, token="d" * 32)[1]
            status = self.call("devices/1/quiet")[1]
        finally:
            server.voice_storage.settings_for = old
        self.assertNotIn("quiet", poll)
        self.assertTrue(status["config_error"])

    def test_poweroff_keeps_queued_sms_until_after_boot(self):
        self.set_board()
        self.always("poweroff")
        # 关机前 5 分钟排的短信：进入关机时段时由 quiet_watch 延长，不能 10 分钟就过期。
        old = (datetime.now(SH) - timedelta(minutes=5)).isoformat()
        db = sqlite3.connect(self.path)
        db.execute("INSERT INTO messages(id,number,body,direction,status,created_at,device_id,owner_id) "
                   "VALUES('q_hold','+8613800000000','x','outbound','queued',?,1,NULL)", (old,))
        db.commit(); db.close()
        server.quiet_watch(self.path, str(self.root))
        with server.connect(self.path) as db:
            row = db.execute("SELECT expires_at FROM messages WHERE id='q_hold'").fetchone()
            self.assertGreater(row["expires_at"], time.time() + 600)
            server.expire(db)
            db.commit()
            self.assertEqual(db.execute("SELECT status FROM messages WHERE id='q_hold'").fetchone()["status"],
                             "queued")
        # 板子报告关机期间不领；开机后能领到。
        self.assertIsNone(self.call("device/poll", {"ready": True, "quiet_fly": 1},
                                    token="d" * 32)[1]["command"])
        self.assertEqual(self.call("device/poll", {"ready": True, "quiet_fly": 0},
                                   token="d" * 32)[1]["command"]["id"], "q_hold")


class QuietAgiTests(unittest.TestCase):
    def test_agi_sets_quiet_variables(self):
        import voice_agi
        folder = tempfile.TemporaryDirectory()
        root = str(Path(folder.name))
        voice_storage.init(root, server.DEFAULTS)
        voice_storage.save_device_settings(root, 1, {"quiet_mode": "mute", "quiet_start": "00:00",
                                                     "quiet_end": "23:59", "quiet_answer": True})
        seen = {}
        old = (voice_agi.ROOT, voice_agi.variable, voice_agi.get, voice_agi.current_device)
        voice_agi.ROOT = root
        voice_agi.variable = lambda name, value: seen.__setitem__(name, str(value))
        voice_agi.get = lambda name: ""
        voice_agi.current_device = lambda env: 1
        import sys
        argv, stdin = sys.argv, sys.stdin
        try:
            sys.argv = ["voice_agi.py", "policy"]
            sys.stdin = io.StringIO("agi_channel: PJSIP/1001-0001\n\n")
            voice_agi.main()
        finally:
            sys.argv, sys.stdin = argv, stdin
            voice_agi.ROOT, voice_agi.variable, voice_agi.get, voice_agi.current_device = old
            folder.cleanup()
        self.assertEqual((seen["XD_QUIET"], seen["XD_QUIET_ANSWER"]), ("mute", "1"))


if __name__ == "__main__":
    unittest.main()

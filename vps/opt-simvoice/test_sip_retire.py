"""【安全 2026-11-02 E3】静态 App 端点（1201~1220）退役：服务端接管渲染 simvoice-app.conf。

- 空闲端点一次性轮换：secrets 文件写入新密码、渲染后的 conf 不再含旧密码、sip_retired 留痕；
- 在用的静态端点（user_sip 里还有账号）密码原样保留，注册不受影响；
- 管理员 1003 永不轮换（Groundwire/管理员手机不动）；
- secrets 读不出/写不进时跳过本文件，其它配置照常渲染（不因为放权缺失拖垮 write_asterisk）。

【安全 2026-11-02 RCV1】轮换副本缺失的故障恢复：退役端点的密码只认轮换副本，
副本整丢/单端点缺失/空值/不可读时重新生成安全密码并持久化，绝不把安装底稿里的
旧密码写回配置；在用端点与管理员 1003 不受影响。
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import server

POOL = [str(n) for n in range(1201, 1221)]


def secrets_text():
    lines = ["SIP1003=old-1003"] + ["SIP%s=old-%s" % (ep, ep) for ep in POOL]
    lines.append("SIP1001=gw-1001")   # 网关段密码必须原样保留、绝不进轮换
    return "\n".join(lines) + "\n"


class StaticRetireTest(unittest.TestCase):

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = self.folder.name + "/test.sqlite3"
        self.out = Path(self.folder.name) / "asterisk"
        self.out.mkdir()
        self.secrets = Path(self.folder.name) / "secrets"
        self.secrets.write_text(secrets_text())
        os.environ["SIMVOICE_ASTERISK_DIR"] = str(self.out)
        self.addCleanup(os.environ.pop, "SIMVOICE_ASTERISK_DIR", None)
        patcher = mock.patch.object(server, "SIP_SECRETS_FILE", str(self.secrets))
        patcher.start()
        self.addCleanup(patcher.stop)
        server.init(self.path)

    def read_secrets(self, path=None):
        values = {}
        for line in (path or self.secrets).read_text().splitlines():
            key, _, password = line.partition("=")
            values[key] = password
        return values

    def rotated(self):
        # 服务端轮换副本（渲染目录下）：轮换后的新密码在这里，/etc 安装底稿一个字都不动。
        return self.read_secrets(self.out / ".simvoice-sip-secrets")

    def write(self):
        with mock.patch("server.subprocess.run") as reload_run:
            reload_run.return_value = mock.Mock(returncode=0)   # core reload 成功
            server.write_asterisk(self.path)
        return reload_run

    def app_conf(self):
        return (self.out / "simvoice-app.conf").read_text()

    def retired(self):
        with server.connect(self.path) as db:
            return {row[0] for row in db.execute("SELECT endpoint FROM sip_retired")}

    def test_unused_rotated_in_use_and_admin_kept(self):
        with server.connect(self.path) as db:
            db.execute("INSERT INTO user_sip(owner_id,endpoint,password,created_at) "
                       "VALUES(2,'1201','old-1201','now')")
            db.commit()
        reload_run = self.write()
        self.assertEqual(reload_run.call_count, 1)   # 首次渲染（含轮换）→ 重载一次
        conf = self.app_conf()
        # 1003 与在用端点原样保留
        self.assertIn("[simvoice-app-auth]\ntype=auth\nauth_type=userpass\nusername=1003\n"
                      "password=old-1003", conf)
        self.assertIn("username=1201\npassword=old-1201", conf)
        # 空闲端点旧密码全部消失
        for ep in POOL[1:]:
            self.assertNotIn("old-%s" % ep, conf)
            self.assertIn("[simvoice-app-auth-%s]" % ep, conf)   # 段还在（端点本身保留）
        secrets = self.rotated()
        for ep in POOL[1:]:
            self.assertNotEqual(secrets["SIP" + ep], "old-%s" % ep)
            self.assertEqual(len(secrets["SIP" + ep]), 32)
        # 安装底稿原样不动（1003/在用端点/网关密码都还在老地方）
        base = self.read_secrets()
        self.assertEqual(base["SIP1003"], "old-1003")
        self.assertEqual(base["SIP1201"], "old-1201")
        self.assertEqual(base["SIP1001"], "gw-1001")
        # 退役留痕：只记轮换过的空闲端点
        self.assertEqual(self.retired(), set(POOL[1:]))

    def test_rotation_idempotent(self):
        self.write()
        first_conf = self.app_conf()
        first_rotated = (self.out / ".simvoice-sip-secrets").read_text()
        reload_run = self.write()
        self.assertEqual(reload_run.call_count, 0)   # 第二轮无任何变化 → 不写盘不重载
        self.assertEqual(self.app_conf(), first_conf)
        self.assertEqual((self.out / ".simvoice-sip-secrets").read_text(), first_rotated)

    def test_freed_endpoint_rotated_on_next_render(self):
        # 账号迁走（改密/注销删掉 user_sip 行）后，腾空的静态端点下一轮渲染即退役。
        with server.connect(self.path) as db:
            db.execute("INSERT INTO user_sip(owner_id,endpoint,password,created_at) "
                       "VALUES(2,'1205','old-1205','now')")
            db.commit()
        self.write()
        self.assertIn("password=old-1205", self.app_conf())
        self.assertNotIn("1205", self.retired())
        with server.connect(self.path) as db:
            db.execute("DELETE FROM user_sip WHERE owner_id=2")
            db.commit()
        self.write()
        self.assertNotIn("old-1205", self.app_conf())
        self.assertNotEqual(self.rotated()["SIP1205"], "old-1205")
        self.assertIn("1205", self.retired())

    def test_unreadable_secrets_skips_only_app_conf(self):
        self.secrets.unlink()
        for key in list(os.environ):   # 防止环境变量兜底出 1003
            if key.startswith("SIMVOICE_SIP_"):
                os.environ.pop(key)
        with server.connect(self.path) as db:
            db.execute("INSERT INTO user_sip(owner_id,endpoint,password,created_at) "
                       "VALUES(2,'1221','dyn-secret','now')")
            db.commit()
        self.write()
        self.assertFalse((self.out / "simvoice-app.conf").exists())
        self.assertIn("password=dyn-secret", (self.out / "simvoice-apps.conf").read_text())

    def test_unwritable_secrets_keeps_old_conf_and_marks_nothing(self):
        # 部署忘了放权（轮换写不进 secrets）→ simvoice-app.conf 整体不写、sip_retired 不留痕、
        # 不抛错、其它配置照常渲染。（POSIX 下替换文件看目录权限，单靠文件 444 模拟不出写失败，
        # 所以直接让 rotate_secrets 抛 OSError，走的就是线上不可写时的同一条错误路径。）
        with mock.patch("server.rotate_secrets", side_effect=OSError("read-only file system")):
            self.write()
        self.assertFalse((self.out / "simvoice-app.conf").exists())
        with server.connect(self.path) as db:
            count = db.execute("SELECT COUNT(*) FROM sip_retired").fetchone()[0]
        self.assertEqual(count, 0)
        self.assertEqual(self.read_secrets()["SIP1202"], "old-1202")

    def test_lost_overlay_rerotates_never_restores_old_passwords(self):
        # 【RCV1 确定性复现】首次轮换后仅删除轮换副本（备份漏恢复），再渲染：
        # 旧实现会把底稿里的 old-12xx 写回配置；现在必须重新轮换，旧密码绝不回归。
        with server.connect(self.path) as db:
            db.execute("INSERT INTO user_sip(owner_id,endpoint,password,created_at) "
                       "VALUES(2,'1201','old-1201','now')")
            db.commit()
        self.write()
        first = self.rotated()
        (self.out / ".simvoice-sip-secrets").unlink()   # 轮换副本整文件丢失
        self.write()
        conf = self.app_conf()
        rotated = self.rotated()
        for ep in POOL[1:]:
            self.assertNotIn("old-%s" % ep, conf)                     # 旧密码没有写回
            self.assertIn("password=" + rotated["SIP" + ep], conf)    # 用的是副本里的新值
            self.assertNotEqual(rotated["SIP" + ep], first["SIP" + ep])   # 重新生成的安全密码
            self.assertEqual(len(rotated["SIP" + ep]), 32)
        # 在用静态端点与管理员 1003 正常保留
        self.assertIn("username=1201\npassword=old-1201", conf)
        self.assertIn("password=old-1003", conf)
        self.assertEqual(self.retired(), set(POOL[1:]))   # 退役留痕不变，不重复记
        # 再渲染幂等：新副本已生效，不重复轮换、不重载
        stable = (self.out / ".simvoice-sip-secrets").read_text()
        reload_run = self.write()
        self.assertEqual(reload_run.call_count, 0)
        self.assertEqual((self.out / ".simvoice-sip-secrets").read_text(), stable)

    def test_single_endpoint_missing_in_overlay_rerotated(self):
        # 副本还在但少了某个退役端点（部分恢复/手工误删一行）：只补轮换这一个，其它不动。
        self.write()
        overlay = self.out / ".simvoice-sip-secrets"
        lines = [line for line in overlay.read_text().splitlines() if not line.startswith("SIP1203=")]
        overlay.write_text("\n".join(lines) + "\n")
        before = self.rotated()
        self.write()
        after = self.rotated()
        self.assertNotEqual(after["SIP1203"], "old-1203")
        self.assertEqual(len(after["SIP1203"]), 32)
        for ep in POOL:
            if ep != "1203":
                self.assertEqual(after["SIP" + ep], before["SIP" + ep])
        self.assertNotIn("old-1203", self.app_conf())

    def test_empty_value_in_overlay_rerotated(self):
        # 副本里该端点是空值（损坏写入）：视同缺失，重新轮换，不写回旧密码。
        self.write()
        overlay = self.out / ".simvoice-sip-secrets"
        lines = ["SIP1204=" if line.startswith("SIP1204=") else line
                 for line in overlay.read_text().splitlines()]
        self.assertIn("SIP1204=", lines)
        overlay.write_text("\n".join(lines) + "\n")
        self.write()
        rotated = self.rotated()
        self.assertTrue(rotated["SIP1204"])
        self.assertEqual(len(rotated["SIP1204"]), 32)
        self.assertNotIn("old-1204", self.app_conf())

    def test_unreadable_overlay_rerotates(self):
        # 副本权限不可读：视同缺失全部重轮换；新副本落地后配置不含任何旧密码。
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root 不受文件权限位约束")
        self.write()
        overlay = self.out / ".simvoice-sip-secrets"
        os.chmod(overlay, 0)
        try:
            self.write()
        finally:
            os.chmod(overlay, 0o600)
        conf = self.app_conf()
        rotated = self.rotated()
        for ep in POOL:
            self.assertNotIn("old-%s" % ep, conf)
            self.assertIn("password=" + rotated["SIP" + ep], conf)

    def test_sip_password_prefers_secrets_over_env(self):
        # 轮换后 env 里残留的旧值绝不能赢（老安装的 SIMVOICE_SIP_12xx 只是兼容兜底）。
        os.environ["SIMVOICE_SIP_1202"] = "stale-env"
        self.addCleanup(os.environ.pop, "SIMVOICE_SIP_1202", None)
        self.assertEqual(server.sip_password("1202"), "old-1202")   # 轮换前：底稿赢
        self.write()
        self.assertEqual(server.sip_password("1202"), self.rotated()["SIP1202"])   # 轮换后：副本赢


if __name__ == "__main__":
    unittest.main()


class LegacyGatewayRenderTest(StaticRetireTest):
    """2026-12-07：1101~1107 由服务端渲染。移除设备轮换的网关密码必须进 simvoice-gateways.conf，
    否则板子拿到新密码而 Asterisk 还认旧的（9002/1102 真机复现）；pjsip.conf 里的静态 1001 不轮换。"""

    def gateways(self):
        return (self.out / "simvoice-gateways.conf").read_text()

    def test_legacy_slot_password_filled_rendered_and_rotated(self):
        self.secrets.write_text(secrets_text() + "SIP1102=old-1102\n")
        with server.connect(self.path) as db:
            db.execute("INSERT INTO device(id,sip_endpoint,claimed,seen) VALUES(9002,'1102',1,0)")
            db.commit()
        server.init(self.path)   # 启动迁移：库里没密码的老槽位从 secrets 补上
        with server.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT sip_password FROM device WHERE id=9002").fetchone()[0], "old-1102")
        self.write()
        self.assertIn("[auth-1102]\ntype=auth\nauth_type=userpass\nusername=1102\npassword=old-1102", self.gateways())
        with server.connect(self.path) as db:
            self.assertEqual(server.rotate_gateway_secret(db, 9002), "1102")
            new = db.execute("SELECT sip_password FROM device WHERE id=9002").fetchone()[0]
            db.commit()
        self.write()
        self.assertNotEqual(new, "old-1102")
        self.assertIn("password=%s\n" % new, self.gateways())
        self.assertNotIn("old-1102", self.gateways())

    def test_static_1001_not_rotated(self):
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET sip_endpoint='1001' WHERE id=1")
            self.assertIsNone(server.rotate_gateway_secret(db, 1))
            self.assertIsNone(db.execute("SELECT sip_password FROM device WHERE id=1").fetchone()[0])
        self.write()
        self.assertNotIn("[1001]", self.gateways())

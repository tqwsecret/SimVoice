""" 设备管理（README.md 第 7 节）：管理员只读后台、移除（只移除绑定 / 连数据进回收站）、
回收站恢复与永久删除、转让、删除同步、录音按账户归属。
"""
import time
import unittest
import uuid
from datetime import datetime, timezone

import server
import test_isolation
import voice_storage
from test_isolation import LEGACY


def now_iso(offset=0):
    return datetime.fromtimestamp(time.time() + offset, timezone.utc).isoformat()


class DeviceAdminTest(unittest.TestCase):
    setUp = test_isolation.IsolationTest.setUp
    tearDown = test_isolation.IsolationTest.tearDown
    call = test_isolation.IsolationTest.call

    # ---- 辅助 ----
    def user2_id(self):
        with server.connect(self.path) as db:
            return db.execute("SELECT id FROM users WHERE email='user2@example.com'").fetchone()[0]

    def admin_email(self):
        with server.connect(self.path) as db:
            return db.execute("SELECT email FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]

    def add_message(self, status="received", owner=None, device=None):
        ident = str(uuid.uuid4())
        with server.connect(self.path) as db:
            db.execute("INSERT INTO messages(id,number,body,direction,status,created_at,device_id,owner_id) "
                       "VALUES(?,?,?,?,?,?,?,?)",
                       (ident, "+15551230000", "hello", "inbound", status, now_iso(),
                        device or self.device2_id, owner or self.user2_id()))
            db.commit()
        return ident

    def add_call(self, state="ended"):
        ident = str(uuid.uuid4())
        with server.connect(self.path) as db:
            db.execute("INSERT INTO calls(id,number,direction,state,source_time,created_at,device_id,owner_id) "
                       "VALUES(?,?,?,?,?,?,?,?)",
                       (ident, "+15551230000", "inbound", state, None, now_iso(), self.device2_id, self.user2_id()))
            db.commit()
        return ident

    def my_message_ids(self, token):
        return {m["id"] for m in self.call("messages", token=token)[1]}

    # ---- 管理员后台 ----
    def test_admin_sees_all_devices_without_secrets_and_users_get_403(self):
        self.add_message()
        code, data = self.call("admin/devices")
        self.assertEqual(code, 200)
        row = [d for d in data["items"] if d["id"] == self.device2_id][0]
        self.assertEqual(row["owner_email"], "user2@example.com")
        self.assertTrue(row["claimed"])
        text = str(data)
        for secret in ("token", "device_key", "sip_password", "wifi_password", "sip_endpoint", self.device2_token):
            self.assertNotIn(secret, text)
        self.assertEqual(self.call("admin/devices", token=self.user2)[0], 403)
        self.assertEqual(self.call("admin/trash", token=self.user2)[0], 403)
        self.assertEqual(self.call("admin/devices/%d/messages" % self.device2_id, token=self.user2)[0], 403)
        # 管理员能看内容（只读），并留痕
        code, data = self.call("admin/devices/%d/messages" % self.device2_id)
        self.assertEqual(code, 200)
        self.assertEqual(data["items"][0]["body"], "hello")
        self.assertEqual(data["items"][0]["owner_email"], "user2@example.com")
        with server.connect(self.path) as db:
            self.assertTrue(db.execute("SELECT 1 FROM security_events WHERE event LIKE 'admin_view_messages:%'").fetchone())

    def test_admin_can_send_with_someone_elses_device(self):
        # 2026-12-02 起管理员可以用任何一张卡发短信；短信记在机主名下（设备领取时要求归属一致）
        ident = str(uuid.uuid4())
        code, _ = self.call("messages", {"id": ident, "number": "+15551239999", "body": "x",
                                         "device_id": self.device2_id})
        self.assertEqual(code, 201)
        with server.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT owner_id FROM messages WHERE id=?", (ident,)).fetchone()[0],
                             self.user2_id())

    # ---- 移除 ----
    def test_unbind_keeps_history_with_owner_and_fails_queued(self):
        kept = self.add_message()
        queued = self.add_message(status="queued")
        code, data = self.call("devices/%d/remove" % self.device2_id, {"mode": "unbind"}, token=self.user2)
        self.assertEqual(code, 200)
        self.assertFalse(data["trashed"])
        self.assertNotIn(self.device2_id, [d["id"] for d in self.call("devices", token=self.user2)[1]["items"]])
        self.assertIn(kept, self.my_message_ids(self.user2))
        with server.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT status FROM messages WHERE id=?", (queued,)).fetchone()[0], "failed")
            row = db.execute("SELECT claimed, owner_id FROM device WHERE id=?", (self.device2_id,)).fetchone()
        self.assertEqual((row[0], row[1]), (0, None))
        # 管理员仍然能在后台看到这台（无主）
        row = [d for d in self.call("admin/devices")[1]["items"] if d["id"] == self.device2_id][0]
        self.assertFalse(row["claimed"])

    def test_remove_validation_and_permissions(self):
        self.assertEqual(self.call("devices/%d/remove" % self.device2_id, {"mode": "x"}, token=self.user2)[0], 400)
        # 别人（非管理员）不能移除：先给管理员一台设备，user2 去移除它 → 404
        with server.connect(self.path) as db:
            other = db.execute("SELECT id FROM device WHERE id<>? ORDER BY id LIMIT 1", (self.device2_id,)).fetchone()[0]
        self.assertEqual(self.call("devices/%d/remove" % other, {"mode": "unbind"}, token=self.user2)[0], 404)
        # 管理员可以移除别人的设备（收回），记成管理员操作
        self.assertEqual(self.call("devices/%d/remove" % self.device2_id, {"mode": "unbind"})[0], 200)
        with server.connect(self.path) as db:
            self.assertTrue(db.execute("SELECT 1 FROM security_events WHERE event=?",
                                       ("device_unbind:%d:admin" % self.device2_id,)).fetchone())

    def test_busy_device_cannot_be_removed(self):
        ident = self.add_message(status="dispatching")
        self.assertEqual(self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)[0], 409)
        with server.connect(self.path) as db:
            db.execute("UPDATE messages SET status='sent' WHERE id=?", (ident,))
            db.commit()
        self.add_call(state="answered")
        self.assertEqual(self.call("devices/%d/remove" % self.device2_id, {"mode": "unbind"}, token=self.user2)[0], 409)

    # ---- 回收站 ----
    def test_wipe_moves_to_trash_then_admin_restores(self):
        message = self.add_message()
        call = self.add_call()
        unknown = self.add_message(status="unknown")
        cursor = self.call("sync?after=0", token=self.user2)[1]["cursor"]
        code, data = self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        self.assertEqual(code, 200)
        self.assertTrue(data["trashed"])
        ids = self.my_message_ids(self.user2)
        self.assertNotIn(message, ids)
        self.assertIn(unknown, ids)          # 结果未知的不搬，等结果
        with server.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM calls WHERE id=?", (call,)).fetchone())
        # 删除同步：原机主拉到 device_data
        dels = self.call("deletions?after=0", token=self.user2)[1]
        self.assertEqual(dels["items"], [{"kind": "device_data", "ref": str(self.device2_id)}])
        self.assertFalse(dels["reset"])
        self.assertEqual(self.call("deletions?after=0")[1]["items"], [])   # 别的账户看不到
        # 回收站：只有管理员能看、能恢复
        self.assertEqual(self.call("admin/trash", token=self.user2)[0], 403)
        items = self.call("admin/trash")[1]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]["messages"], items[0]["calls"]), (1, 1))
        self.assertEqual(items[0]["reason"], "owner_wipe")
        trash_id = items[0]["id"]
        self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {}, token=self.user2)[0], 403)
        self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 200)
        self.assertIn(message, self.my_message_ids(self.user2))
        # 恢复的短信重新出现在同步里（触发器写 changes）
        synced = {m["id"] for m in self.call("sync?after=%d" % cursor, token=self.user2)[1]["items"]}
        self.assertIn(message, synced)
        calls = self.call("calls?after=0", token=self.user2)[1]["items"]
        self.assertIn(call, [c["id"] for c in calls])
        self.assertEqual(self.call("admin/trash")[1]["items"], [])

    def test_purge_and_expiry(self):
        self.add_message()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        self.assertEqual(self.call("admin/trash/%s/purge" % trash_id, {})[0], 200)
        with server.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM trash_rows WHERE trash_id=?", (trash_id,)).fetchone())
        # 过期自动清
        code, device = self.call("devices", {"name": "SIM-U2b", "capabilities": ["sms"]}, token=self.user2)
        self.add_message(device=device["id"])
        self.call("devices/%d/remove" % device["id"], {"mode": "wipe"}, token=self.user2)
        self.assertEqual(server.purge_device_trash(self.path, str(self.root), now=time.time() + 31 * 86400), 1)
        self.assertEqual(self.call("admin/trash")[1]["items"], [])

    def test_restore_refused_when_owner_disabled(self):
        self.add_message()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        with server.connect(self.path) as db:
            db.execute("UPDATE users SET disabled=1 WHERE email='user2@example.com'")
            db.commit()
        self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 409)

    # ---- 转让 ----
    def test_transfer_flow_keeps_history_with_old_owner(self):
        old = self.add_message()
        queued = self.add_message(status="queued")
        admin = self.admin_email()
        self.assertEqual(self.call("devices/%d/transfer" % self.device2_id, {"email": "nobody@example.com"},
                                   token=self.user2)[0], 404)
        self.assertEqual(self.call("devices/%d/transfer" % self.device2_id, {"email": "user2@example.com"},
                                   token=self.user2)[0], 400)
        code, data = self.call("devices/%d/transfer" % self.device2_id, {"email": admin}, token=self.user2)
        self.assertEqual(code, 200)
        ident = data["id"]
        mine = self.call("transfers", token=self.user2)[1]
        self.assertEqual(len(mine["outgoing"]), 1)
        incoming = self.call("transfers")[1]["incoming"]
        self.assertEqual(incoming[0]["from_email"], "user2@example.com")
        # 发起方不能替对方接收
        self.assertEqual(self.call("transfers/%s/accept" % ident, {}, token=self.user2)[0], 404)
        self.assertEqual(self.call("transfers/%s/accept" % ident, {})[0], 200)
        self.assertIn(self.device2_id, [d["id"] for d in self.call("devices")[1]["items"]])
        self.assertNotIn(self.device2_id, [d["id"] for d in self.call("devices", token=self.user2)[1]["items"]])
        self.assertIn(old, self.my_message_ids(self.user2))     # 历史留给原机主
        with server.connect(self.path) as db:   # 归属仍是原机主（管理员能看到所有短信，所以按库里的 owner_id 核对）
            self.assertEqual(db.execute("SELECT owner_id FROM messages WHERE id=?", (old,)).fetchone()[0], self.user2_id())
        with server.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT status FROM messages WHERE id=?", (queued,)).fetchone()[0], "failed")
        self.assertEqual(self.call("transfers/%s/accept" % ident, {})[0], 404)   # 只能接收一次

    def test_transfer_rotates_sip_and_clears_quiet_state(self):
        with server.connect(self.path) as db:
            old = db.execute("SELECT sip_password FROM device WHERE id=?", (self.device2_id,)).fetchone()[0]
            self.assertTrue(old)
            db.execute("UPDATE device SET quiet_state='{\"mode\":\"mute\"}', quiet_fly=1, ota_state='installing' "
                       "WHERE id=?", (self.device2_id,))
            db.commit()
        ident = self.call("devices/%d/transfer" % self.device2_id, {"email": self.admin_email()},
                          token=self.user2)[1]["id"]
        self.assertEqual(self.call("transfers/%s/accept" % ident, {})[0], 200)
        with server.connect(self.path) as db:
            row = db.execute("SELECT owner_id,sip_password,quiet_state,quiet_fly,ota_state FROM device WHERE id=?",
                             (self.device2_id,)).fetchone()
        self.assertNotEqual(row["sip_password"], old)   # 旧机主手里的密码作废
        self.assertIsNone(row["quiet_state"])          # 前任的静音汇总不会发给新机主
        self.assertEqual(row["quiet_fly"], 0)
        self.assertIsNone(row["ota_state"])

    def test_voice_nodes_for_logged_in_user(self):
        code, data = self.call("voice/nodes", token=self.user2)
        self.assertEqual(code, 200)
        self.assertEqual([n["main"] for n in data["items"] if n["route"] == "us1"], [True])
        for node in data["items"]:
            self.assertEqual(set(node), {"route", "name", "host", "main"})
        self.assertEqual(self.call("voice/nodes", token="bad")[0], 401)

    def test_admin_delete_device_removes_row_keeps_owner_history(self):
        message_id = self.add_message()
        self.assertEqual(self.call("admin/devices/%d/delete" % self.device2_id, {}, token=self.user2)[0], 403)
        self.assertEqual(self.call("admin/devices/%d/delete" % self.device2_id, {})[0], 200)
        with server.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM device WHERE id=?", (self.device2_id,)).fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM messages WHERE id=?", (message_id,)).fetchone())
        self.assertNotIn(self.device2_id, [d["id"] for d in self.call("admin/devices")[1]["items"]])
        self.assertEqual(self.call("admin/devices/%d/delete" % self.device2_id, {})[0], 404)

    def test_admin_delete_device_one_stays_deleted(self):
        # 设备 1 是主控每次启动补建的占位：管理员删掉后，重启、共享密钥新板子上来都不能把它建回来。
        self.assertEqual(self.call("admin/devices/1/delete", {})[0], 200)
        server.init(self.path)
        server.register_legacy_device(self.path, "legacy-shared-token-for-test-0000000000")
        with server.connect(self.path) as db:
            new_id = server.adopt_new_imei(db, "864000000000009")
            db.commit()
            self.assertNotEqual(new_id, 1)
            self.assertIsNone(db.execute("SELECT 1 FROM device WHERE id=1").fetchone())
        self.assertNotIn(1, [d["id"] for d in self.call("admin/devices")[1]["items"]])

    def test_reclaim_by_new_owner_rotates_gateway_secret(self):
        # 移除后重新被另一个账号认领：认领这一步轮换密码（不移除时轮换，避免板子 401 被 fail2ban）。
        with server.connect(self.path) as db:
            admin_id = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]
            old = db.execute("SELECT sip_password FROM device WHERE id=?", (self.device2_id,)).fetchone()[0]
            self.assertTrue(old)
            server.bind_device_to_owner(db, self.device2_id, admin_id)
            db.commit()
            row = db.execute("SELECT owner_id,sip_password FROM device WHERE id=?", (self.device2_id,)).fetchone()
        self.assertEqual(row["owner_id"], admin_id)
        self.assertNotEqual(row["sip_password"], old)

    def test_reclaim_after_release_rotates_gateway_secret(self):
        # 移除后 owner 变成 NULL：再认领时也必须轮换（不能因为“没有旧 owner”就跳过）。
        with server.connect(self.path) as db:
            old = db.execute("SELECT sip_password FROM device WHERE id=?", (self.device2_id,)).fetchone()[0]
            self.assertTrue(old)
        self.assertEqual(self.call("devices/%d/remove" % self.device2_id, {"mode": "unbind"},
                                   token=self.user2)[0], 200)
        with server.connect(self.path) as db:
            row = db.execute("SELECT claimed,owner_id,sip_password FROM device WHERE id=?",
                             (self.device2_id,)).fetchone()
            self.assertEqual((row["claimed"], row["owner_id"]), (0, None))
            self.assertEqual(row["sip_password"], old)   # 移除时不轮换
            admin_id = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]
            server.bind_device_to_owner(db, self.device2_id, admin_id)
            db.commit()
            again = db.execute("SELECT sip_password FROM device WHERE id=?", (self.device2_id,)).fetchone()[0]
        self.assertNotEqual(again, old)

    def test_transfer_decline_cancel_and_void_on_remove(self):
        admin = self.admin_email()
        ident = self.call("devices/%d/transfer" % self.device2_id, {"email": admin}, token=self.user2)[1]["id"]
        self.assertEqual(self.call("transfers/%s/decline" % ident, {})[0], 200)
        self.assertEqual(self.call("transfers")[1]["incoming"], [])
        ident = self.call("devices/%d/transfer" % self.device2_id, {"email": admin}, token=self.user2)[1]["id"]
        self.assertEqual(self.call("transfers/%s/cancel" % ident, {})[0], 404)    # 只有发起方能取消
        self.assertEqual(self.call("transfers/%s/cancel" % ident, {}, token=self.user2)[0], 200)
        ident = self.call("devices/%d/transfer" % self.device2_id, {"email": admin}, token=self.user2)[1]["id"]
        self.call("devices/%d/remove" % self.device2_id, {"mode": "unbind"}, token=self.user2)
        self.assertEqual(self.call("transfers/%s/accept" % ident, {})[0], 404)

    # ---- 录音归属 ----
    def test_recordings_follow_the_owner_at_recording_time(self):
        rec = voice_storage.start(self.root, "+15551230000", "inbound", "call", self.device2_id)
        voice_storage.path(self.root, rec).write_bytes(b"")
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE recordings SET status='ready' WHERE id=?", (rec,))
        self.assertEqual(voice_storage.recording_owner(self.root, rec)[0], self.user2_id())
        self.assertIn(rec, [r["id"] for r in self.call("recordings", token=self.user2)[1]])
        ident = self.call("devices/%d/transfer" % self.device2_id, {"email": self.admin_email()}, token=self.user2)[1]["id"]
        self.call("transfers/%s/accept" % ident, {})
        self.assertNotIn(rec, [r["id"] for r in self.call("recordings")[1]])          # 新机主看不到
        self.assertIn(rec, [r["id"] for r in self.call("recordings", token=self.user2)[1]])   # 原机主仍能看到

    def test_wipe_moves_recordings_and_restore_brings_them_back(self):
        rec = voice_storage.start(self.root, "+15551230000", "inbound", "call", self.device2_id)
        voice_storage.path(self.root, rec).write_bytes(b"RIFF")
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE recordings SET status='ready' WHERE id=?", (rec,))
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        self.assertNotIn(rec, [r["id"] for r in self.call("recordings", token=self.user2)[1]])
        self.assertTrue(voice_storage.trash_path(self.root, rec).exists())
        item = self.call("admin/trash")[1]["items"][0]
        self.assertEqual(item["recordings"], 1)
        self.call("admin/trash/%s/restore" % item["id"], {})
        self.assertIn(rec, [r["id"] for r in self.call("recordings", token=self.user2)[1]])
        self.assertTrue(voice_storage.path(self.root, rec).exists())

    def test_account_deletion_keeps_previous_owners_recordings(self):
        # A 转让给 B 后，B 注销不能删掉 A 的历史录音。
        rec = voice_storage.start(self.root, "+1", "inbound", "call", self.device2_id)
        ident = self.call("devices/%d/transfer" % self.device2_id, {"email": self.admin_email()}, token=self.user2)[1]["id"]
        self.call("transfers/%s/accept" % ident, {})
        mine = voice_storage.start(self.root, "+2", "inbound", "call", self.device2_id)
        self.assertNotEqual(voice_storage.recording_owner(self.root, mine)[0], self.user2_id())
        with server.connect(self.path) as db:
            admin_id = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]
            server.delete_user_account(db, admin_id, str(self.root))
            db.commit()
        self.assertEqual(voice_storage.recording_owner(self.root, rec)[0], self.user2_id())
        self.assertEqual(voice_storage.recording_owner(self.root, mine), (None, None))

    def test_late_node_upload_belongs_to_owner_at_recording_time(self):
        # 语音节点延迟上传：录音时设备是 user2 的，上传前已转让 → 仍归 user2。
        recorded_at = time.time() - 60
        ident = self.call("devices/%d/transfer" % self.device2_id, {"email": self.admin_email()}, token=self.user2)[1]["id"]
        self.call("transfers/%s/accept" % ident, {})
        self.assertEqual(voice_storage.owner_at(self.root, self.device2_id, recorded_at), self.user2_id())
        self.assertNotEqual(voice_storage.owner_at(self.root, self.device2_id, time.time() + 1), self.user2_id())

    def test_release_clears_device_settings(self):
        voice_storage.save_device_settings(self.root, self.device2_id, {"answer_mode": "auto"})
        self.call("devices/%d/remove" % self.device2_id, {"mode": "unbind"}, token=self.user2)
        self.assertEqual(voice_storage.device_settings(self.root, self.device2_id), {})

    def test_deletions_reset_for_old_client_without_cursor(self):
        self.add_message()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        with server.connect(self.path) as db:
            server.device_admin.prune(db, now=time.time() + 91 * 86400)
            db.commit()
        self.assertTrue(self.call("deletions?after=0", token=self.user2)[1]["reset"])

    def test_retention_follows_recording_owner_not_current_device_owner(self):
        # A 永久保留、B 30 天：A 的录音转给 B 之后也不能被 B 的设置删掉。
        rec = voice_storage.start(self.root, "+1", "inbound", "call", self.device2_id)
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE recordings SET status='ready', created_at=? WHERE id=?", (time.time() - 90 * 86400, rec))
        self.call("settings", {**server.DEFAULTS, "retention_days": 0}, token=self.user2)
        ident = self.call("devices/%d/transfer" % self.device2_id, {"email": self.admin_email()}, token=self.user2)[1]["id"]
        self.call("transfers/%s/accept" % ident, {})
        self.call("settings", {**server.DEFAULTS, "retention_days": 30})
        voice_storage.cleanup(self.root)
        self.assertEqual(voice_storage.recording_owner(self.root, rec)[0], self.user2_id())

    def test_owner_history_is_not_truncated(self):
        recorded_at = time.time() - 3600
        with server.connect(self.path) as db:
            for i in range(60):
                server.device_admin.log_owner(db, self.device2_id, self.user2_id() if i == 0 else 500 + i, 501 + i,
                                              at=time.time() - 1800 + i)
            db.commit()
        server.write_policy(self.path, str(self.root))
        self.assertEqual(voice_storage.owner_at(self.root, self.device2_id, recorded_at), self.user2_id())

    def test_node_reupload_of_trashed_recording_is_ignored(self):
        import io, node_ingest
        rec = voice_storage.start(self.root, "+1", "inbound", "call", self.device2_id)
        voice_storage.path(self.root, rec).write_bytes(b"RIFF")
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE recordings SET status='ready' WHERE id=?", (rec,))
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        node_ingest.ingest(str(self.root), [rec, str(self.device2_id), "inbound", "manual", str(int(time.time())), ""],
                           io.BytesIO(b"RIFF...."))
        self.assertEqual(voice_storage.recording_owner(self.root, rec), (None, None))
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        self.assertEqual(self.call("admin/trash/%s/purge" % trash_id, {})[0], 200)
        node_ingest.ingest(str(self.root), [rec, str(self.device2_id), "inbound", "manual", str(int(time.time())), ""],
                           io.BytesIO(b"RIFF...."))
        self.assertEqual(voice_storage.recording_owner(self.root, rec), (None, None))
        self.assertFalse(voice_storage.path(self.root, rec).exists())

    def test_expired_trash_cannot_be_restored_and_pending_voice_is_retried(self):
        rec = voice_storage.start(self.root, "+1", "inbound", "call", self.device2_id)
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE recordings SET status='ready' WHERE id=?", (rec,))
        self.add_message()
        original = voice_storage.trash_device
        voice_storage.trash_device = lambda *a, **k: (_ for _ in ()).throw(OSError("disk"))
        try:
            self.assertEqual(self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)[0], 200)
        finally:
            voice_storage.trash_device = original
        self.assertIn(rec, [r["id"] for r in self.call("recordings", token=self.user2)[1]])   # 还没搬
        server.purge_device_trash(self.path, str(self.root))                                   # 后台补做
        self.assertNotIn(rec, [r["id"] for r in self.call("recordings", token=self.user2)[1]])
        item = self.call("admin/trash")[1]["items"][0]
        self.assertEqual(item["recordings"], 1)
        with server.connect(self.path) as db:
            db.execute("UPDATE trash SET purge_after=?", (time.time() - 1,))
            db.commit()
        self.assertEqual(self.call("admin/trash/%s/restore" % item["id"], {})[0], 409)

    def test_hanging_old_calls_are_wiped_too(self):
        ident = self.add_call(state="answered")
        with server.connect(self.path) as db:
            db.execute("UPDATE calls SET created_at=? WHERE id=?", (now_iso(-3 * 3600), ident))
            db.commit()
        self.assertEqual(self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)[0], 200)
        with server.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM calls WHERE id=?", (ident,)).fetchone())

    def _ready_recording(self, created=None):
        rec = voice_storage.start(self.root, "+1", "inbound", "call", self.device2_id)
        voice_storage.path(self.root, rec).write_bytes(b"RIFF")
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE recordings SET status='ready', created_at=COALESCE(?, created_at) WHERE id=?", (created, rec))
        return rec

    def _wipe_with_voice_failure(self):
        original = voice_storage.trash_device
        voice_storage.trash_device = lambda *a, **k: (_ for _ in ()).throw(OSError("disk"))
        try:
            self.assertEqual(self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)[0], 200)
        finally:
            voice_storage.trash_device = original
        return self.call("admin/trash")[1]["items"][0]["id"]

    def test_purge_while_voice_pending_still_removes_recordings(self):
        rec = self._ready_recording(time.time() - 10)
        trash_id = self._wipe_with_voice_failure()
        self.assertEqual(self.call("admin/trash/%s/purge" % trash_id, {})[0], 200)
        self.assertEqual(voice_storage.recording_owner(self.root, rec), (None, None))
        self.assertFalse(voice_storage.path(self.root, rec).exists())
        self.assertFalse(voice_storage.trash_path(self.root, rec).exists())

    def test_retry_after_reclaim_does_not_take_new_recordings(self):
        old = self._ready_recording(time.time() - 10)
        self._wipe_with_voice_failure()
        # 原机主重新拿回这台（这里直接改库模拟认领），之后又录了一段新的
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET owner_id=?, claimed=1 WHERE id=?", (self.user2_id(), self.device2_id))
            db.commit()
        server.write_policy(self.path, str(self.root))
        new = self._ready_recording(time.time() + 5)
        server.purge_device_trash(self.path, str(self.root))
        ids = [r["id"] for r in self.call("recordings", token=self.user2)[1]]
        self.assertNotIn(old, ids)
        self.assertIn(new, ids)

    def test_restore_resumes_after_file_move_failure(self):
        rec = self._ready_recording()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        import os as _os
        original = _os.replace
        def broken(a, b):
            raise OSError("busy")
        voice_storage.os.replace = broken
        try:
            self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 500)
        finally:
            voice_storage.os.replace = original
        self.assertNotIn(rec, [r["id"] for r in self.call("recordings", token=self.user2)[1]])
        self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 200)
        self.assertIn(rec, [r["id"] for r in self.call("recordings", token=self.user2)[1]])
        self.assertTrue(voice_storage.path(self.root, rec).exists())

    def test_ingest_rechecks_tombstone_inside_write_lock(self):
        import io, node_ingest
        ident = "ab" * 16
        with voice_storage.connection(self.root) as db:
            db.execute("INSERT INTO recordings_gone(id,at) VALUES(?,?)", (ident, time.time()))
        original = node_ingest.storage.is_gone
        node_ingest.storage.is_gone = lambda *a: False     # 模拟：开头检查时还没删，上传途中被删
        try:
            node_ingest.ingest(str(self.root), [ident, str(self.device2_id), "inbound", "manual", str(int(time.time())), ""],
                               io.BytesIO(b"RIFF...."))
        finally:
            node_ingest.storage.is_gone = original
        self.assertEqual(voice_storage.recording_owner(self.root, ident), (None, None))
        self.assertFalse(voice_storage.path(self.root, ident).exists())

    def test_settings_clear_is_retried(self):
        voice_storage.save_device_settings(self.root, self.device2_id, {"answer_mode": "auto"})
        original = voice_storage.delete_device_settings
        voice_storage.delete_device_settings = lambda *a: (_ for _ in ()).throw(OSError("locked"))
        try:
            self.call("devices/%d/remove" % self.device2_id, {"mode": "unbind"}, token=self.user2)
        finally:
            voice_storage.delete_device_settings = original
        # 清理失败：旧覆盖还在库里，但换机主后已不生效
        with voice_storage.connection(self.root) as db:
            self.assertTrue(db.execute("SELECT 1 FROM device_settings WHERE device_id=?", (self.device2_id,)).fetchone())
        self.assertEqual(voice_storage.device_settings(self.root, self.device2_id), {})
        server.purge_device_trash(self.path, str(self.root))
        with voice_storage.connection(self.root) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM device_settings WHERE device_id=?", (self.device2_id,)).fetchone())

    def test_system_recordings_use_global_retention(self):
        rec = self._ready_recording(time.time() - 90 * 86400)
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE recordings SET owner_id=0 WHERE id=?", (rec,))
        self.call("settings", {**server.DEFAULTS, "retention_days": 0}, token=self.user2)   # 设备现机主永久保留
        voice_storage.cleanup(self.root)                                                     # 系统录音按全局 30 天
        self.assertEqual(voice_storage.recording_owner(self.root, rec), (None, None))

    def test_reupload_never_deletes_the_only_audio_copy(self):
        # 数据库行已搬进回收站、音频还没挪走时，节点重传不能删掉正式路径上的唯一一份音频。
        import io, node_ingest
        rec = self._ready_recording()
        with voice_storage.connection(self.root) as db:
            db.execute("INSERT INTO recordings_trash(id,number,direction,kind,created_at,status,duration,device_id,owner_id,trash_id) "
                       "SELECT id,number,direction,kind,created_at,status,duration,device_id,owner_id,'t' FROM recordings WHERE id=?", (rec,))
            db.execute("DELETE FROM recordings WHERE id=?", (rec,))
        original = node_ingest.storage.is_gone
        node_ingest.storage.is_gone = lambda *a: False
        try:
            node_ingest.ingest(str(self.root), [rec, str(self.device2_id), "inbound", "manual", str(int(time.time())), ""],
                               io.BytesIO(b"OTHER"))
        finally:
            node_ingest.storage.is_gone = original
        self.assertEqual(voice_storage.path(self.root, rec).read_bytes(), b"RIFF")

    def test_restore_and_purge_cannot_run_on_the_same_batch(self):
        self._ready_recording()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        with server.connect(self.path) as db:
            token = server.device_admin.claim_op(db, trash_id, "restore")
            self.assertTrue(token)
            # 同一方向同时只有一个执行者；方向定下后不能改做永久删除
            self.assertIsNone(server.device_admin.claim_op(db, trash_id, "restore"))
            self.assertIsNone(server.device_admin.claim_op(db, trash_id, "purge"))
        self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 409)
        self.assertEqual(self.call("admin/trash/%s/purge" % trash_id, {})[0], 409)
        with server.connect(self.path) as db:
            db.execute("UPDATE trash SET purge_after=?", (time.time() - 1,))   # 到期了，但恢复正在做
            db.commit()
        self.assertEqual(server.purge_device_trash(self.path, str(self.root)), 0)
        with server.connect(self.path) as db:
            server.device_admin.release_op(db, trash_id, token)           # 前一个恢复退出：方向也释放
            db.execute("UPDATE trash SET purge_after=?", (time.time() + 86400,))
            db.commit()
        self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 200)

    def test_crashed_executor_can_be_taken_over_by_any_operation(self):
        self._ready_recording()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        with server.connect(self.path) as db:
            crashed = server.device_admin.claim_op(db, trash_id, "restore")     # 进程崩溃，从不释放
            self.assertIsNone(server.device_admin.claim_op(db, trash_id, "purge"))
            db.execute("UPDATE trash SET op_at=op_at-601, purge_after=?", (time.time() - 1,))
            db.commit()
        self.assertEqual(server.purge_device_trash(self.path, str(self.root)), 1)    # 到期清理接手
        with server.connect(self.path) as db:
            self.assertFalse(server.device_admin.holds_op(db, trash_id, crashed))

    def test_partial_restore_then_purge_removes_restored_parts(self):
        first = self._ready_recording(time.time() - 20)
        second = self._ready_recording(time.time() - 10)
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        original = voice_storage.os.replace
        calls = {"n": 0}
        def flaky(a, b):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk")
            return original(a, b)
        voice_storage.os.replace = flaky
        try:
            self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 500)
        finally:
            voice_storage.os.replace = original
        self.assertEqual(self.call("admin/trash/%s/purge" % trash_id, {})[0], 200)
        for rec in (first, second):
            self.assertEqual(voice_storage.recording_owner(self.root, rec), (None, None))
            self.assertFalse(voice_storage.path(self.root, rec).exists())
            self.assertFalse(voice_storage.trash_path(self.root, rec).exists())

    def test_no_restore_after_purge_started(self):
        self._ready_recording()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        with server.connect(self.path) as db:
            token = server.device_admin.claim_op(db, trash_id, "purge")
            server.device_admin.mark_purge_started(db, trash_id, token)
            server.device_admin.release_op(db, trash_id, token)
        self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 409)
        self.assertEqual(self.call("admin/trash/%s/purge" % trash_id, {})[0], 200)

    def test_settings_migration_stamps_or_drops_null_rows(self):
        other = self.call("devices", {"name": "SIM-U2c", "capabilities": ["sms"]}, token=self.user2)[1]["id"]
        voice_storage.save_device_settings(self.root, self.device2_id, {"answer_mode": "immediate"})
        voice_storage.save_device_settings(self.root, other, {"answer_mode": "immediate"})
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE device_settings SET updated_at=NULL")
        with server.connect(self.path) as db:
            db.execute("INSERT INTO pending_settings_clear(device_id, at) VALUES(?,?)", (other, time.time()))
            db.commit()
        self.assertEqual(server.migrate_device_settings_stamp(self.path, str(self.root)), 2)
        self.assertEqual(voice_storage.device_settings(self.root, self.device2_id).get("answer_mode"), "immediate")
        with voice_storage.connection(self.root) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM device_settings WHERE device_id=?", (other,)).fetchone())
        self.assertEqual(server.migrate_device_settings_stamp(self.path, str(self.root)), 0)   # 可重入

    def test_stale_restore_cannot_write_after_takeover_and_purge(self):
        rec = self._ready_recording()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        old = server.claim_trash_op(self.path, str(self.root), trash_id, "restore")
        # 旧恢复「通过了主库续租」后卡住；新请求超时接手并永久删除
        with server.connect(self.path) as db:
            db.execute("UPDATE trash SET op_at=op_at-601")
            db.commit()
        self.assertEqual(self.call("admin/trash/%s/purge" % trash_id, {})[0], 200)
        # 旧请求继续执行：批次已删净，什么也写不进去
        voice_storage.restore_trash(self.root, trash_id, keep_going=lambda: True, token=old)
        self.assertEqual(voice_storage.recording_owner(self.root, rec), (None, None))

    def test_stale_restore_stops_when_taken_over(self):
        rec = self._ready_recording()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        old = server.claim_trash_op(self.path, str(self.root), trash_id, "restore")
        with server.connect(self.path) as db:
            db.execute("UPDATE trash SET op_at=op_at-601")
            db.commit()
        self.assertTrue(server.claim_trash_op(self.path, str(self.root), trash_id, "purge"))   # 新执行者接手
        with self.assertRaises(RuntimeError):                                                   # 旧的写不进来
            voice_storage.restore_trash(self.root, trash_id, keep_going=lambda: True, token=old)
        self.assertEqual(voice_storage.recording_owner(self.root, rec), (None, None))

    def test_transient_read_error_keeps_recording_restorable(self):
        import wave
        rec = voice_storage.start(self.root, "+1", "inbound", "call", self.device2_id)
        with wave.open(str(voice_storage.path(self.root, rec)), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\x00\x00" * 8000)
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        original = voice_storage.wave.open
        voice_storage.wave.open = lambda *a, **k: (_ for _ in ()).throw(OSError("EIO"))
        try:
            self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 500)
        finally:
            voice_storage.wave.open = original
        self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 200)
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT status FROM recordings WHERE id=?", (rec,)).fetchone()[0], "ready")

    def test_old_batches_get_manifest_on_init(self):
        rec = self._ready_recording()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        with voice_storage.connection(self.root) as db:
            db.execute("DELETE FROM trash_manifest")
        voice_storage.init(self.root, server.DEFAULTS)
        with voice_storage.connection(self.root) as db:
            self.assertTrue(db.execute("SELECT 1 FROM trash_manifest WHERE id=?", (rec,)).fetchone())

    def test_failed_restore_does_not_block_purge_forever(self):
        self._ready_recording()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        original = voice_storage.os.replace
        voice_storage.os.replace = lambda a, b: (_ for _ in ()).throw(OSError("busy"))
        try:
            self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 500)
        finally:
            voice_storage.os.replace = original
        self.assertEqual(self.call("admin/trash/%s/purge" % trash_id, {})[0], 200)       # 改成永久删除可以
        self.assertEqual(self.call("admin/trash")[1]["items"], [])

    def test_background_move_waits_for_restore(self):
        rec = self._ready_recording(time.time() - 10)
        trash_id = self._wipe_with_voice_failure()
        token = server.claim_trash_op(self.path, str(self.root), trash_id, "restore")
        self.assertFalse(server.move_trash_with_own_op(self.path, str(self.root), trash_id))   # 恢复在做：后台不碰
        server.move_trash_recordings(self.path, str(self.root), trash_id, token)
        voice_storage.restore_trash(self.root, trash_id, token=token)
        with server.connect(self.path) as db:
            ok, _ = server.device_admin.restore_trash(db, trash_id, 1)
            db.commit()
        self.assertTrue(ok)
        self.assertFalse(server.move_trash_with_own_op(self.path, str(self.root), trash_id))   # 已恢复：不再搬
        self.assertIn(rec, [r["id"] for r in self.call("recordings", token=self.user2)[1]])

    def test_restored_unfinished_recording_is_finished(self):
        import wave
        rec = voice_storage.start(self.root, "+1", "inbound", "call", self.device2_id)
        with wave.open(str(voice_storage.path(self.root, rec)), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\x00\x00" * 8000)
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 200)
        with voice_storage.connection(self.root) as db:
            row = db.execute("SELECT status, duration FROM recordings WHERE id=?", (rec,)).fetchone()
        self.assertEqual(row["status"], "ready")
        self.assertGreater(row["duration"], 0.9)

    def test_stale_executor_stops_after_takeover(self):
        self._ready_recording()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        with server.connect(self.path) as db:
            old = server.device_admin.claim_op(db, trash_id, "purge")
            new = server.device_admin.claim_op(db, trash_id, "purge", now=time.time() + 601)   # 旧的超时被接手
            self.assertTrue(new)
        with self.assertRaises(RuntimeError):
            server.purge_trash_everywhere(self.path, str(self.root), trash_id, old)
        self.assertEqual(len(self.call("admin/trash")[1]["items"]), 1)      # 旧执行者什么都没删

    def test_transfer_settings_failure_still_rewrites_policy_and_retries(self):
        voice_storage.save_device_settings(self.root, self.device2_id, {"answer_mode": "auto"})
        ident = self.call("devices/%d/transfer" % self.device2_id, {"email": self.admin_email()}, token=self.user2)[1]["id"]
        original = voice_storage.delete_device_settings
        voice_storage.delete_device_settings = lambda *a: (_ for _ in ()).throw(OSError("locked"))
        try:
            self.assertEqual(self.call("transfers/%s/accept" % ident, {})[0], 200)
        finally:
            voice_storage.delete_device_settings = original
        with server.connect(self.path) as db:
            admin_id = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]
        self.assertEqual(voice_storage.owner_for_device(self.root, self.device2_id), admin_id)   # 策略已按新机主重写
        server.purge_device_trash(self.path, str(self.root))
        self.assertEqual(voice_storage.device_settings(self.root, self.device2_id), {})

    def test_new_owner_settings_are_not_wiped_by_stale_cleanup(self):
        voice_storage.save_device_settings(self.root, self.device2_id, {"answer_mode": "auto"})
        original = voice_storage.delete_device_settings
        voice_storage.delete_device_settings = lambda *a: (_ for _ in ()).throw(OSError("locked"))
        try:
            ident = self.call("devices/%d/transfer" % self.device2_id, {"email": self.admin_email()}, token=self.user2)[1]["id"]
            self.call("transfers/%s/accept" % ident, {})
        finally:
            voice_storage.delete_device_settings = original
        with server.connect(self.path) as db:
            stale = server.device_admin.pending_settings_items(db)[0]
        # 新机主保存了自己的设置 → 待办作废；拿着旧版本的后台清理不能删掉新设置
        self.assertEqual(self.call("devices/%d/settings" % self.device2_id, {"answer_mode": "off", "recording": "all"})[0], 200)
        server.clear_device_settings(self.path, str(self.root), stale[0], stale[1])
        self.assertNotEqual(voice_storage.device_settings(self.root, self.device2_id), {})

    def test_old_owner_settings_never_apply_to_new_owner(self):
        # 设置在换机主之前保存 → 新机主读到的是默认；新机主之后保存的照常生效，且清理不会删它。
        voice_storage.save_device_settings(self.root, self.device2_id, {"answer_mode": "auto"})
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE device_settings SET updated_at=updated_at-10")
        original = voice_storage.delete_device_settings
        voice_storage.delete_device_settings = lambda *a, **k: (_ for _ in ()).throw(OSError("locked"))
        try:
            ident = self.call("devices/%d/transfer" % self.device2_id, {"email": self.admin_email()}, token=self.user2)[1]["id"]
            self.call("transfers/%s/accept" % ident, {})
        finally:
            voice_storage.delete_device_settings = original
        self.assertEqual(voice_storage.device_settings(self.root, self.device2_id), {})
        self.assertEqual(voice_storage.settings_for(self.root, self.device2_id)["answer_mode"], "off")
        time.sleep(0.01)
        self.assertEqual(self.call("devices/%d/settings" % self.device2_id, {"answer_mode": "immediate", "answer_delay": 5})[0], 200)
        self.assertEqual(voice_storage.device_settings(self.root, self.device2_id).get("answer_mode"), "immediate")
        with server.connect(self.path) as db:
            db.execute("INSERT OR REPLACE INTO pending_settings_clear(device_id, at) VALUES(?,?)", (self.device2_id, time.time() - 5))
            db.commit()
        server.purge_device_trash(self.path, str(self.root))      # 旧待办：只删早于它的，新设置保留
        self.assertEqual(voice_storage.device_settings(self.root, self.device2_id).get("answer_mode"), "immediate")

    def test_restore_with_missing_audio_marks_failed(self):
        rec = self._ready_recording()
        self.call("devices/%d/remove" % self.device2_id, {"mode": "wipe"}, token=self.user2)
        voice_storage.trash_path(self.root, rec).unlink()
        trash_id = self.call("admin/trash")[1]["items"][0]["id"]
        self.assertEqual(self.call("admin/trash/%s/restore" % trash_id, {})[0], 200)
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT status FROM recordings WHERE id=?", (rec,)).fetchone()[0], "failed")

    def test_backfill_assigns_unowned_device_recordings_to_system(self):
        rec = voice_storage.start(self.root, "+1", "inbound", "call", self.device2_id)
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE recordings SET owner_id=NULL")
            db.execute("DELETE FROM policy_state WHERE key='recording_owner_backfill'")
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET owner_id=NULL, claimed=0 WHERE id=?", (self.device2_id,))
            db.commit()
        self.assertTrue(server.backfill_recording_owners(self.path, str(self.root)))
        self.assertEqual(voice_storage.recording_owner(self.root, rec)[0], 0)
        self.assertFalse(server.backfill_recording_owners(self.path, str(self.root)))   # 只做一次


if __name__ == "__main__":
    unittest.main()

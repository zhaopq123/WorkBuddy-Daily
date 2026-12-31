# -*- coding: utf-8 -*-
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import doubao_core as dc


class BrowserSignAndFuseTests(unittest.TestCase):
    def test_1_no_activity_and_risk_fused_are_terminal(self):
        self.assertIn("no_activity", dc.TERMINAL_STATES)
        self.assertIn("risk_fused", dc.TERMINAL_STATES)
        self.assertNotIn("no_activity", dc.RETRYABLE_STATES)
        self.assertIn("read_failed", dc.RETRYABLE_STATES)

    def test_2_legacy_no_activity_blocks_manual_refresh_checked(self):
        cfg = {"accounts": [{"name": "测试号", "cookie": "sessionid=abc", "seed": "s1", "uid": "u1"}], "settings": {}}
        ledger = {"date": "2026-12-31", "accounts": {"测试号": {"status": "no_activity", "terminal": False, "attempts": 1, "history": []}}}
        args = SimpleNamespace(dry=False, refresh_checked=True, interval=0, account="测试号")
        with mock.patch.object(dc, "load_config", return_value=cfg), \
             mock.patch.object(dc, "load_ledger", return_value=ledger), \
             mock.patch.object(dc, "save_ledger", return_value=None), \
             mock.patch.object(dc, "append_event", return_value=None), \
             mock.patch.object(dc, "update_config", return_value=None), \
             mock.patch.object(dc, "prune_old_ledgers", return_value=None), \
             mock.patch.object(dc, "query_detail", return_value={"state": "ready", "continuous_days": 0, "total_amount": 0, "reward_amount": 200}), \
             mock.patch.object(dc, "post_checkin", return_value={"state": "claimed", "reward": 200}) as pc:
            rc = dc.cmd_run(args)
        self.assertEqual(0, rc)
        self.assertEqual(0, pc.call_count, "风控熔断账号即使手动 refresh_checked 也必须 0 次写请求")
        self.assertEqual("risk_fused", ledger["accounts"]["测试号"]["status"])
        self.assertEqual(1, ledger["accounts"]["测试号"]["attempts"], "拦截未写时不得虚增尝试次数")

    def test_3_fuse_blocks_auto_and_manual_writes(self):
        for refresh_checked in (False, True):
            for status in ("no_activity", "risk_fused"):
                with self.subTest(refresh_checked=refresh_checked, status=status):
                    cfg = {"accounts": [{"name": "A", "cookie": "sessionid=abc", "seed": "s"}], "settings": {}}
                    ledger = {"date": "2026-12-31", "accounts": {"A": {"status": status, "terminal": False, "attempts": 2}}}
                    args = SimpleNamespace(dry=False, refresh_checked=refresh_checked, interval=0, account="A")
                    with mock.patch.object(dc, "load_config", return_value=cfg), \
                         mock.patch.object(dc, "load_ledger", return_value=ledger), \
                         mock.patch.object(dc, "save_ledger", return_value=None), \
                         mock.patch.object(dc, "append_event", return_value=None), \
                         mock.patch.object(dc, "update_config", return_value=None), \
                         mock.patch.object(dc, "query_detail", return_value={"state": "ready", "reward_amount": 200}):
                        if not refresh_checked:
                            # non-refresh terminal path skips before query_detail too
                            pass
                        with mock.patch.object(dc, "post_checkin") as pc:
                            dc.cmd_run(args)
                            self.assertEqual(0, pc.call_count)

    def test_4_post_checkin_risk_fused_records_terminal_and_second_call_skips(self):
        cfg = {"accounts": [{"name": "新号", "cookie": "sessionid=abc", "seed": "s1", "uid": "u9"}], "settings": {}}
        saved = {}

        def fake_save(led):
            saved.update(json.loads(json.dumps(led)))

        ledger = {"date": "2026-12-31", "accounts": {}}
        args1 = SimpleNamespace(dry=False, refresh_checked=False, interval=0, account="新号")
        with mock.patch.object(dc, "load_config", return_value=cfg), \
             mock.patch.object(dc, "load_ledger", side_effect=lambda day: ledger), \
             mock.patch.object(dc, "save_ledger", side_effect=fake_save), \
             mock.patch.object(dc, "append_event", return_value=None), \
             mock.patch.object(dc, "update_config", return_value=None), \
             mock.patch.object(dc, "prune_old_ledgers", return_value=None), \
             mock.patch.object(dc, "query_detail", return_value={"state": "ready", "continuous_days": 0, "total_amount": 0, "reward_amount": 200}), \
             mock.patch.object(dc, "post_checkin", return_value={"state": "risk_fused", "code": 710010702, "msg": "系统错误"}) as pc1:
            dc.cmd_run(args1)
            self.assertEqual(1, pc1.call_count)
            self.assertEqual("risk_fused", ledger["accounts"]["新号"]["status"])
            self.assertTrue(ledger["accounts"]["新号"]["terminal"])

        args2 = SimpleNamespace(dry=False, refresh_checked=True, interval=0, account="新号")
        with mock.patch.object(dc, "load_config", return_value=cfg), \
             mock.patch.object(dc, "load_ledger", side_effect=lambda day: ledger), \
             mock.patch.object(dc, "save_ledger", side_effect=fake_save), \
             mock.patch.object(dc, "append_event", return_value=None), \
             mock.patch.object(dc, "update_config", return_value=None), \
             mock.patch.object(dc, "prune_old_ledgers", return_value=None), \
             mock.patch.object(dc, "query_detail", return_value={"state": "ready", "continuous_days": 0, "total_amount": 0, "reward_amount": 200}), \
             mock.patch.object(dc, "post_checkin", return_value={"state": "claimed", "reward": 200}) as pc2:
            dc.cmd_run(args2)
            self.assertEqual(0, pc2.call_count, "第一次 710010702 熔断后，第二次手动也不得再发写请求")

    def test_5_prewrite_abort_read_failed_does_not_fuse_day(self):
        cfg = {"accounts": [{"name": "B", "cookie": "sessionid=abc", "seed": "s"}], "settings": {}}
        ledger = {"date": "2026-12-31", "accounts": {}}
        args = SimpleNamespace(dry=False, refresh_checked=False, interval=0, account="B")
        with mock.patch.object(dc, "load_config", return_value=cfg), \
             mock.patch.object(dc, "load_ledger", return_value=ledger), \
             mock.patch.object(dc, "save_ledger", return_value=None), \
             mock.patch.object(dc, "append_event", return_value=None), \
             mock.patch.object(dc, "update_config", return_value=None), \
             mock.patch.object(dc, "prune_old_ledgers", return_value=None), \
             mock.patch.object(dc, "query_detail", return_value={"state": "ready", "reward_amount": 200}), \
             mock.patch.object(dc, "post_checkin", return_value={"state": "read_failed", "code": -1, "msg": "未获取到 msToken，未发写请求"}):
            dc.cmd_run(args)
        self.assertEqual("read_failed", ledger["accounts"]["B"]["status"])
        self.assertIn("read_failed", dc.RETRYABLE_STATES)

    def test_6_post_checkin_wraps_subprocess_result_and_cleans_temp_files(self):
        fake_tmp_dir = tempfile.mkdtemp(prefix="dbsign-test-")
        fake_script = os.path.join(fake_tmp_dir, "fake.mjs")
        with open(fake_script, "w", encoding="utf-8") as f:
            f.write("// fake")
        captured = {}

        class FakePopen:
            def __init__(self, args, **kw):
                captured["args"] = args
                self.stdout = None

            def communicate(self, timeout=None):
                return ('some noise\nSIGN_RESULT_JSON:{"state":"risk_fused","code":710010702}\n', '')

            def kill(self):
                pass

        with mock.patch.object(dc, "_proot_rootfs_tmp", return_value=fake_tmp_dir), \
             mock.patch.object(dc, "PROOT_DISTRO_BIN", "/bin/true"), \
             mock.patch.dict(os.environ, {"DOUBAO_SIGN_MJS": fake_script}), \
             mock.patch.object(dc.subprocess, "Popen", FakePopen):
            r = dc.post_checkin("sessionid=secretcookie; msToken=abc", "seed", 5, expected_uid="123")
            self.assertEqual("risk_fused", r["state"])
            self.assertEqual(710010702, r["code"])
            # cookie must never appear on command line
            joined = " ".join(captured["args"])
            self.assertNotIn("secretcookie", joined)
            # temp files cleaned up
            leftovers = [f for f in os.listdir(fake_tmp_dir) if f.startswith(".dbsign-")]
            self.assertEqual([], leftovers)

    def test_7_post_checkin_timeout_before_dispatch_is_not_fused(self):
        import subprocess
        with mock.patch.object(dc, "_run_browser_signer", return_value=(None, False)):
            r = dc.post_checkin("sessionid=x", "s")
        self.assertEqual("read_failed", r["state"])
        with mock.patch.object(dc, "_run_browser_signer", return_value=(None, True)):
            r2 = dc.post_checkin("sessionid=x", "s")
        self.assertEqual("write_unknown", r2["state"])


if __name__ == "__main__":
    unittest.main()

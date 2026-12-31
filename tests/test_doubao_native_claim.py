# -*- coding: utf-8 -*-
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import doubao_core as dc


class BrowserSignNoFuseTests(unittest.TestCase):
    """2026-12-31 用户指令「都放开，正常跑」：取消风控熔断，710010702 只记状态、不锁当天。"""

    def test_1_risk_states_are_retryable_not_terminal(self):
        self.assertNotIn("no_activity", dc.TERMINAL_STATES)
        self.assertNotIn("risk_fused", dc.TERMINAL_STATES)
        self.assertIn("no_activity", dc.RETRYABLE_STATES)
        self.assertIn("risk_fused", dc.RETRYABLE_STATES)
        self.assertIn("read_failed", dc.RETRYABLE_STATES)
        self.assertEqual(set(), dc.DAY_WRITE_FUSE_STATES)

    def test_2_legacy_no_activity_no_longer_blocks_manual(self):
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
        self.assertEqual(1, pc.call_count, "取消熔断后旧账本 no_activity 不再拦截写请求")
        self.assertEqual("claimed", ledger["accounts"]["测试号"]["status"])

    def test_3_retry_after_risk_state_sends_single_write(self):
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
                        with mock.patch.object(dc, "post_checkin", return_value={"state": "claimed", "reward": 200}) as pc:
                            dc.cmd_run(args)
                            self.assertEqual(1, pc.call_count)

    def test_4_risk_fused_records_state_without_terminal_and_next_call_retries(self):
        cfg = {"accounts": [{"name": "新号", "cookie": "sessionid=abc", "seed": "s1", "uid": "u9"}], "settings": {}}
        ledger = {"date": "2026-12-31", "accounts": {}}
        args1 = SimpleNamespace(dry=False, refresh_checked=False, interval=0, account="新号")
        with mock.patch.object(dc, "load_config", return_value=cfg), \
             mock.patch.object(dc, "load_ledger", side_effect=lambda day: ledger), \
             mock.patch.object(dc, "save_ledger", return_value=None), \
             mock.patch.object(dc, "append_event", return_value=None), \
             mock.patch.object(dc, "update_config", return_value=None), \
             mock.patch.object(dc, "prune_old_ledgers", return_value=None), \
             mock.patch.object(dc, "query_detail", return_value={"state": "ready", "continuous_days": 0, "total_amount": 0, "reward_amount": 200}), \
             mock.patch.object(dc, "post_checkin", return_value={"state": "risk_fused", "code": 710010702, "msg": "系统错误"}) as pc1:
            dc.cmd_run(args1)
            self.assertEqual(1, pc1.call_count)
            self.assertEqual("risk_fused", ledger["accounts"]["新号"]["status"])
            self.assertFalse(ledger["accounts"]["新号"]["terminal"])

        args2 = SimpleNamespace(dry=False, refresh_checked=True, interval=0, account="新号")
        with mock.patch.object(dc, "load_config", return_value=cfg), \
             mock.patch.object(dc, "load_ledger", side_effect=lambda day: ledger), \
             mock.patch.object(dc, "save_ledger", return_value=None), \
             mock.patch.object(dc, "append_event", return_value=None), \
             mock.patch.object(dc, "update_config", return_value=None), \
             mock.patch.object(dc, "prune_old_ledgers", return_value=None), \
             mock.patch.object(dc, "query_detail", return_value={"state": "ready", "continuous_days": 0, "total_amount": 0, "reward_amount": 200}), \
             mock.patch.object(dc, "post_checkin", return_value={"state": "claimed", "reward": 200}) as pc2:
            dc.cmd_run(args2)
            self.assertEqual(1, pc2.call_count, "取消熔断后第二次仍可正常再试一次")

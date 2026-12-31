# -*- coding: utf-8 -*-
import unittest
from types import SimpleNamespace
from unittest import mock

import doubao_core as dc


class NativeClaimTests(unittest.TestCase):
    def test_1_no_activity_not_terminal(self):
        self.assertNotIn("no_activity", dc.TERMINAL_STATES)
        self.assertIn("no_activity", dc.RETRYABLE_STATES)

    def test_2_stale_no_activity_ledger_does_not_block_claim(self):
        cfg = {"accounts": [{"name": "赵zzz", "cookie": "sessionid=abc", "seed": "s1"}], "settings": {}}
        ledger = {"date": "2026-12-31", "accounts": {"赵zzz": {"status": "no_activity", "terminal": True, "attempts": 1}}}
        args = SimpleNamespace(dry=False, refresh_checked=False, interval=0, account="赵zzz")
        with mock.patch.object(dc, "load_config", return_value=cfg), \
             mock.patch.object(dc, "load_ledger", return_value=ledger), \
             mock.patch.object(dc, "save_ledger", return_value=None), \
             mock.patch.object(dc, "append_event", return_value=None), \
             mock.patch.object(dc, "query_quota_balance", return_value={"available_total": 1234}), \
             mock.patch.object(dc, "update_config", return_value=None), \
             mock.patch.object(dc, "query_detail", return_value={"state": "ready", "continuous_days": 3, "total_amount": 1500, "reward_amount": 200}), \
             mock.patch.object(dc, "post_checkin", return_value={"state": "claimed", "reward": 200}) as pc:
            rc = dc.cmd_run(args)
        self.assertEqual(0, rc)
        self.assertEqual(1, pc.call_count)
        self.assertEqual("claimed", ledger["accounts"]["赵zzz"]["status"])

    def test_3_native_chain_order_and_scene(self):
        calls = []
        detail_state = {"checked": False}

        def fake_http(path, cookie, payload, seed, timeout, **kw):
            calls.append((path, payload, kw.get("desktop"), kw.get("use_ms_token")))
            if path == dc.LAUNCH_PATH:
                return 200, {"code": 0, "data": {"ug_campaign_info": {"campaign_group_code": "pc_incentive_task_mvp_v3"}}}
            if path == dc.LANDING_GET_PATH:
                return 200, {"code": 0, "data": {"cards": [{"card_id": "c-1", "buttons": [{"button_id": "b-2"}]}]}}
            if path == dc.LANDING_REPORT_PATH:
                return 200, {"code": 0, "data": {}}
            if path == dc.CHECKIN_PATH:
                detail_state["checked"] = True
                return 200, {"code": 0, "data": {"checked_in": True, "idempotent": False, "reward_amount": 200, "reward_status": 3}}
            if path == dc.DETAIL_PATH:
                chk = detail_state["checked"]
                return 200, {"code": 0, "data": {"tasks": [{"task_kind": "daily_signin", "daily_checkin": {"checked_in_today": chk, "reward": {"reward_amount": 200}}}]}}
            raise AssertionError(path)

        with mock.patch.object(dc, "_http_post", side_effect=fake_http):
            r = dc.post_checkin("sessionid=x; passport_csrf_token=tok", "seed1", 5, settings={"device_id": "1234567890123456"})
        self.assertEqual("claimed", r["state"])
        paths = [c[0] for c in calls]
        self.assertEqual(paths[0], dc.LAUNCH_PATH)
        self.assertIn(dc.LANDING_GET_PATH, paths)
        self.assertIn(dc.LANDING_REPORT_PATH, paths)
        ci = [i for i, c in enumerate(calls) if c[0] == dc.CHECKIN_PATH]
        self.assertEqual(1, len(ci))
        self.assertEqual({"scene": "pc_incentive_task_mvp_v3"}, calls[ci[0]][1])
        self.assertTrue(all(c[2] for c in calls), "all native chain requests should use desktop params")

    def test_4_710010702_single_write_no_inner_retry(self):
        hits = []

        def fake_http(path, cookie, payload, seed, timeout, **kw):
            hits.append(path)
            if path == dc.CHECKIN_PATH:
                return 200, {"code": 710010702, "msg": "系统错误"}
            if path == dc.DETAIL_PATH:
                return 200, {"code": 0, "data": {"tasks": [{"task_kind": "daily_signin", "daily_checkin": {"checked_in_today": False, "reward": {"reward_amount": 200}}}]}}
            return 200, {"code": 0, "data": {}}

        with mock.patch.object(dc, "_http_post", side_effect=fake_http):
            r = dc.post_checkin("sessionid=x", "seed1", 5)
        self.assertEqual("no_activity", r["state"])
        self.assertEqual(1, hits.count(dc.CHECKIN_PATH))


if __name__ == "__main__":
    unittest.main()

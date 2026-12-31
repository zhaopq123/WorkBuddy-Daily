# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import doubao_bridge as db


class PanelConsistencyTests(unittest.TestCase):
    def _make_fake_dc(self, tmp_home, cfg, ledger_map, panel):
        def load_ledger(day):
            return ledger_map.get(day, {"date": day, "accounts": {}})

        def save_config(c):
            (Path(tmp_home) / "config.json").write_text(json.dumps(c), encoding="utf-8")

        def save_ledger(led):
            ledger_map[led["date"]] = json.loads(json.dumps(led))

        def load_config():
            p = Path(tmp_home) / "config.json"
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
            return json.loads(json.dumps(cfg))

        return SimpleNamespace(
            STATE_LABELS={"risk_fused": "风控冷却·今日停写"},
            TERMINAL_STATES={"risk_fused", "already", "claimed"},
            home_dir=lambda: tmp_home,
            data_dir=lambda: str(Path(tmp_home) / "data"),
            today_key=lambda: "2026-12-31",
            load_config=load_config,
            save_config=save_config,
            load_ledger=load_ledger,
            save_ledger=save_ledger,
            seed_for=lambda a: "seed",
            query_reward_panel=lambda c, s, t=20: json.loads(json.dumps(panel)),
            pop_refreshed_cookie_exp=lambda: None,
            append_event=lambda ev: None,
            read_events=lambda **kw: [],
        )

    def test_1_overview_prefers_live_panel_values_over_stale_ledger(self):
        cfg = {"accounts": [{
            "name": "九州赵培强", "cookie": "c", "seed": "s",
            "live_panel": {"available_total": 500, "progress_total": 600, "continuous_days": 1, "total_days": 2, "today_reward": 200},
            "live_panel_at": "2026-12-31T13:00:00",
        }], "settings": {}}
        ledger_map = {"2026-12-31": {"date": "2026-12-31", "accounts": {
            "九州赵培强": {"status": "risk_fused", "available_total": 2131, "total_amount": 5200, "continuous_days": 0, "total_days": 18}
        }}}
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(db, "load_dc", return_value=self._make_fake_dc(tmp, cfg, ledger_map, {})):
            ov = db.build_overview()
            row = ov["accounts"][0]
            self.assertEqual(500, row["available_total"])
            self.assertEqual(600, row["total_amount"])
            self.assertEqual(1, row["continuous_days"])
            self.assertEqual(2, row["total_days"])

    def test_2_account_detail_local_only_makes_zero_live_queries(self):
        cfg = {"accounts": [{"name": "A", "cookie": "c", "seed": "s"}], "settings": {}}
        ledger_map = {"2026-12-31": {"date": "2026-12-31", "accounts": {"A": {"status": "ready"}}}}
        with tempfile.TemporaryDirectory() as tmp:
            fake = self._make_fake_dc(tmp, cfg, ledger_map, {})
            fake.query_reward_panel = mock.Mock(side_effect=AssertionError("local_only=True 不应发起实时网络查询"))
            with mock.patch.object(db, "load_dc", return_value=fake):
                code, res = db.account_detail({"name": "A", "local_only": True, "refresh": False})
        self.assertEqual(200, code)
        self.assertTrue(res["ok"])
        self.assertEqual("A", res["name"])
        self.assertEqual(0, fake.query_reward_panel.call_count)

    def test_3_face_value_reward_not_written_when_unchecked_and_manual_already_synced(self):
        cfg = {"accounts": [{"name": "A", "cookie": "c", "seed": "s"}], "settings": {}}
        # case A: not checked -> reward must stay None even though today_reward face value is 200
        ledger_map = {"2026-12-31": {"date": "2026-12-31", "accounts": {"A": {"status": "risk_fused", "reward": None, "attempts": 2}}}}
        panel_unchecked = {"ok": True, "detail_state": "ready", "checked_in_today": False, "today_reward": 200,
                           "continuous_days": 0, "progress_total": 0, "total_days": 0, "available_total": 0, "buckets": []}
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(db, "load_dc", return_value=self._make_fake_dc(tmp, cfg, ledger_map, panel_unchecked)):
            code, res = db.account_detail({"name": "A", "refresh": False, "local_only": False})
            self.assertEqual(200, code)
            saved_ent = ledger_map["2026-12-31"]["accounts"]["A"]
            self.assertIsNone(saved_ent.get("reward"), "未签时不得把可领面额 200 写入已领奖励 reward")
            self.assertEqual(2, saved_ent["attempts"])
            self.assertEqual(0, res["row"]["available_total"])

        # case B: checked on official panel (user signed manually in official client) -> sync status to already even if risk_fused
        ledger_map2 = {"2026-12-31": {"date": "2026-12-31", "accounts": {"A": {"status": "risk_fused", "reward": None, "attempts": 2}}}}
        panel_checked = dict(panel_unchecked, checked_in_today=True, detail_state="already", continuous_days=1, progress_total=200)
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(db, "load_dc", return_value=self._make_fake_dc(tmp, cfg, ledger_map2, panel_checked)):
            code, res = db.account_detail({"name": "A", "refresh": False, "local_only": False})
            self.assertEqual(200, code)
            saved_ent = ledger_map2["2026-12-31"]["accounts"]["A"]
            self.assertEqual("already", saved_ent["status"])
            self.assertEqual(200, saved_ent["reward"])
            self.assertEqual(2, saved_ent["attempts"], "只读核实不得虚增领取尝试次数")


if __name__ == "__main__":
    unittest.main()

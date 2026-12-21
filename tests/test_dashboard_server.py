import base64
import json
import os
import stat
import sys
import tempfile
import time
import types
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dashboard_server as ds

try:
    import workbuddy_login
except Exception:  # 精简环境未安装 requests 时用桩模块，测试只关心校验是否被调用
    workbuddy_login = types.ModuleType("workbuddy_login")
    workbuddy_login.validate_credentials = lambda at, rt: []
    sys.modules["workbuddy_login"] = workbuddy_login


def jwt_with(payload):
    """构造仅用于测试的假 JWT（不用于真实登录）。"""
    def enc(obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return enc({"alg": "HS256", "typ": "JWT"}) + "." + enc(payload) + ".c2lnbmF0dXJl"


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class FakeRequests:
    def __init__(self, post_payload=None, get_payload=None):
        self.post_payload = post_payload or {}
        self.get_payload = get_payload or {}
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return FakeResponse(self.post_payload)

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return FakeResponse(self.get_payload)


class SanitizeTests(unittest.TestCase):
    def test_masks_jwt_and_secrets_but_keeps_account_number(self):
        token = jwt_with({"sub": "u-1", "preferred_username": "13800000000"})
        text = "账号 13800000000 token=topsecretvalue Bearer abcdefgh12345 " + token
        out = ds.sanitize(text)
        # 账号按用户要求完整展示，不再隐藏手机号
        self.assertIn("13800000000", out)
        self.assertNotIn("topsecretvalue", out)
        self.assertNotIn("abcdefgh12345", out)
        self.assertIn("***JWT***", out)


class JwtClaimsTests(unittest.TestCase):
    def test_parses_payload_and_tolerates_garbage(self):
        tok = jwt_with({"sub": "u-1", "preferred_username": "13800000000"})
        self.assertEqual(ds._jwt_claims(tok)["sub"], "u-1")
        self.assertEqual(ds._jwt_claims("not-a-jwt"), {})
        self.assertEqual(ds._jwt_claims(""), {})


class ReadLogTailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_log_dir = ds.LOG_DIR
        ds.LOG_DIR = self.tmp.name

    def tearDown(self):
        ds.LOG_DIR = self.old_log_dir
        self.tmp.cleanup()

    def test_large_file_returns_actual_tail_not_head(self):
        path = os.path.join(self.tmp.name, "big.log")
        with open(path, "w", encoding="utf-8") as handle:
            for i in range(8000):
                handle.write("line-%05d %s\n" % (i, "x" * 40))
        self.assertGreater(os.path.getsize(path), 256 * 1024)
        result = ds.read_log_tail("big.log", 3)
        self.assertEqual([row[:10] for row in result["lines"]],
                         ["line-07997", "line-07998", "line-07999"])
        self.assertEqual(result["size"], os.path.getsize(path))

    def test_rejects_unknown_and_unsafe_names(self):
        self.assertIsNone(ds.read_log_tail("../secret.log", 10))
        self.assertIsNone(ds.read_log_tail("missing.log", 10))


class StateDirMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_paths = (ds.STATE_DIR, ds.STORE_FILE, ds.AT_FILE, ds.HISTORY_FILE, ds.ENV_FILE, ds.ACTION_LOG_FILE)
        ds.STATE_DIR = self.tmp.name
        ds.STORE_FILE = os.path.join(self.tmp.name, "wb_refresh_tokens.json")
        ds.AT_FILE = os.path.join(self.tmp.name, "WORKBUDDY_ACCESS_TOKEN.txt")
        ds.HISTORY_FILE = os.path.join(self.tmp.name, "dashboard_history.jsonl")
        ds.ENV_FILE = os.path.join(self.tmp.name, ".env")
        ds.ACTION_LOG_FILE = os.path.join(self.tmp.name, "action_last.log")

    def tearDown(self):
        (ds.STATE_DIR, ds.STORE_FILE, ds.AT_FILE, ds.HISTORY_FILE, ds.ENV_FILE, ds.ACTION_LOG_FILE) = self.old_paths
        self.tmp.cleanup()


class SaveAccountTokensTests(StateDirMixin, unittest.TestCase):
    def test_add_account_and_rebuild_token_file(self):
        at = jwt_with({"sub": "u-1", "preferred_username": "13800000000"})
        rt = jwt_with({"sub": "u-1", "typ": "Offline"})
        saved = ds.save_account_tokens("13800000000", at, rt)
        self.assertEqual(saved, {"key": "13800000000", "is_new": True})
        with open(ds.STORE_FILE, encoding="utf-8") as handle:
            store = json.load(handle)
        self.assertEqual(store["13800000000"]["access_token"], at)
        self.assertEqual(store["13800000000"]["refresh_token"], rt)
        with open(ds.AT_FILE, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), at)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(ds.STORE_FILE).st_mode), 0o600)

    def test_same_subject_reuses_existing_key(self):
        at = jwt_with({"sub": "u-1", "preferred_username": "13800000000"})
        rt = jwt_with({"sub": "u-1", "typ": "Offline"})
        ds.save_account_tokens("13800000000", at, rt)
        saved = ds.save_account_tokens("wechat-abcd", at, rt)
        self.assertEqual(saved, {"key": "13800000000", "is_new": False})

    def test_saves_nickname_from_token(self):
        at = jwt_with({"sub": "u-1", "preferred_username": "13800000000", "nickname": "赵"})
        rt = jwt_with({"sub": "u-1", "typ": "Offline"})
        ds.save_account_tokens("13800000000", at, rt)
        with open(ds.STORE_FILE, encoding="utf-8") as handle:
            store = json.load(handle)
        self.assertEqual(store["13800000000"]["nickname"], "赵")


class WechatLoginTests(StateDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.old_requests = ds._wb_requests
        self.old_validate = workbuddy_login.validate_credentials
        self.old_trigger = ds.trigger_background_query
        workbuddy_login.validate_credentials = lambda at, rt: []
        self.queried = []
        ds.trigger_background_query = lambda: self.queried.append(True) or True
        with ds._LOGIN_SESSIONS_LOCK:
            ds._LOGIN_SESSIONS.clear()

    def tearDown(self):
        ds._wb_requests = self.old_requests
        workbuddy_login.validate_credentials = self.old_validate
        ds.trigger_background_query = self.old_trigger
        with ds._LOGIN_SESSIONS_LOCK:
            ds._LOGIN_SESSIONS.clear()
        super().tearDown()

    def _session(self, state):
        with ds._LOGIN_SESSIONS_LOCK:
            ds._LOGIN_SESSIONS[state] = {"created": time.time()}

    def test_start_returns_state_and_auth_url(self):
        fake = FakeRequests(post_payload={"code": 0, "data": {
            "state": "st-1",
            "authUrl": "https://www.workbuddy.cn/login?platform=workbuddy&state=st-1",
        }})
        ds._wb_requests = lambda: fake
        code, result = ds.wechat_login_start()
        self.assertEqual(code, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "st-1")
        self.assertIn("workbuddy.cn", result["auth_url"])
        self.assertIn("st-1", ds._LOGIN_SESSIONS)

    def test_start_rejects_non_official_auth_url(self):
        fake = FakeRequests(post_payload={"code": 0, "data": {
            "state": "st-1", "authUrl": "https://evil.example/login",
        }})
        ds._wb_requests = lambda: fake
        code, result = ds.wechat_login_start()
        self.assertEqual(code, 502)
        self.assertFalse(result["ok"])
        self.assertIn("登录地址异常", result["error"])

    def test_poll_pending_and_unknown_state(self):
        self.assertEqual(ds.wechat_login_poll("nope")[0], 404)
        self._session("st-1")
        ds._wb_requests = lambda: FakeRequests(get_payload={"code": 11217, "msg": "login ing..."})
        code, result = ds.wechat_login_poll("st-1")
        self.assertEqual(code, 200)
        self.assertEqual(result, {"ok": True, "status": "pending"})

    def test_poll_success_saves_account_and_triggers_query(self):
        self._session("st-1")
        at = jwt_with({"sub": "wx-u", "preferred_username": "13800000000"})
        rt = jwt_with({"sub": "wx-u", "typ": "Offline"})
        ds._wb_requests = lambda: FakeRequests(get_payload={
            "code": 0, "data": {"accessToken": at, "refreshToken": rt}})
        code, result = ds.wechat_login_poll("st-1")
        self.assertEqual(code, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["is_new"])
        self.assertEqual(result["account"], "13800000000")
        with open(ds.STORE_FILE, encoding="utf-8") as handle:
            store = json.load(handle)
        self.assertIn("13800000000", store)
        self.assertEqual(self.queried, [True])
        # 会话只能用一次
        self.assertEqual(ds.wechat_login_poll("st-1")[0], 404)

    def test_poll_missing_token_is_rejected(self):
        self._session("st-1")
        ds._wb_requests = lambda: FakeRequests(get_payload={"code": 0, "data": {}})
        code, result = ds.wechat_login_poll("st-1")
        self.assertEqual(code, 400)
        self.assertIn("缺少 Token", result["error"])
        self.assertFalse(os.path.exists(ds.STORE_FILE))

    def test_poll_upstream_failure_is_retryable(self):
        self._session("st-1")

        class BoomRequests:
            def get(self, *args, **kwargs):
                raise RuntimeError("network down")

        ds._wb_requests = lambda: BoomRequests()
        code, result = ds.wechat_login_poll("st-1")
        self.assertEqual(code, 502)
        self.assertTrue(result.get("retryable"))
        # 会话保留，前端可以继续轮询重试
        self.assertIn("st-1", ds._LOGIN_SESSIONS)


class HistoryEnrichTests(StateDirMixin, unittest.TestCase):
    def test_masked_history_names_are_restored_from_store(self):
        with open(ds.STORE_FILE, "w", encoding="utf-8") as handle:
            json.dump({"13800000000": {}, "13800138000": {}}, handle)
        records = [{"accounts": [{"idx": 1, "name": "13*******00"}, {"idx": 2, "name": "13*******00"}]}]
        out = ds._enrich_history(records)
        self.assertEqual([a["name"] for a in out[0]["accounts"]], ["13800000000", "13800138000"])
        keep = ds._enrich_history([{"accounts": [{"idx": 9, "name": "未知"}]}])
        self.assertEqual(keep[0]["accounts"][0]["name"], "未知")

    def test_full_names_are_never_overwritten_by_idx(self):
        with open(ds.STORE_FILE, "w", encoding="utf-8") as handle:
            json.dump({"13800000000": {}}, handle)
        records = [{"accounts": [{"idx": 1, "name": "13800138000"}]}]
        out = ds._enrich_history(records)
        self.assertEqual(out[0]["accounts"][0]["name"], "13800138000")

    def test_history_accounts_get_nickname_from_store(self):
        at = jwt_with({"sub": "u-1", "nickname": "大帅哥"})
        with open(ds.STORE_FILE, "w", encoding="utf-8") as handle:
            json.dump({"13800000000": {"access_token": at}}, handle)
        records = [{"accounts": [{"idx": 1, "name": "13800000000"}]}]
        out = ds._enrich_history(records)
        self.assertEqual(out[0]["accounts"][0]["nickname"], "大帅哥")
        # 记录里已有昵称时不覆盖
        keep = ds._enrich_history([{"accounts": [{"idx": 1, "name": "13800000000", "nickname": "旧昵称"}]}])
        self.assertEqual(keep[0]["accounts"][0]["nickname"], "旧昵称")


class FakeProc:
    pid = 4242

    def wait(self):
        return 0


class ActionTests(StateDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        ds._ACTION_JOB = None

    def tearDown(self):
        ds._ACTION_JOB = None
        super().tearDown()

    def test_unknown_action_is_rejected(self):
        code, result = ds.start_action("hack")
        self.assertEqual(code, 400)
        self.assertFalse(result["ok"])

    def test_refresh_does_not_accept_account_idx(self):
        code, result = ds.start_action("refresh", 1)
        self.assertEqual(code, 400)

    def test_busy_returns_409(self):
        with mock.patch.object(ds, "_workbuddy_busy", return_value=True):
            code, result = ds.start_action("checkin")
        self.assertEqual(code, 409)
        self.assertFalse(result["ok"])

    def test_running_action_returns_409(self):
        ds._ACTION_JOB = {"id": "x", "status": "running"}
        with mock.patch.object(ds, "_workbuddy_busy", return_value=False):
            code, result = ds.start_action("checkin")
        self.assertEqual(code, 409)

    def _seed_keys(self, keys):
        with open(ds.STORE_FILE, "w", encoding="utf-8") as handle:
            json.dump({key: {} for key in keys}, handle)

    def test_unknown_account_idx_returns_404(self):
        self._seed_keys(["13800000000"])
        with mock.patch.object(ds, "_workbuddy_busy", return_value=False):
            code, result = ds.start_action("checkin", 5)
        self.assertEqual(code, 404)
        self.assertFalse(result["ok"])

    def test_start_checkin_then_status_reports_result(self):
        self._seed_keys(["13800000000", "13800138000"])

        def fake_spawn(args):
            return FakeProc()

        with mock.patch.object(ds, "_workbuddy_busy", return_value=False), \
             mock.patch.object(ds, "_spawn_action_process", side_effect=fake_spawn) as spawn:
            code, result = ds.start_action("checkin", 2)
        self.assertEqual(code, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(result["job"]["action"], "checkin")
        self.assertEqual(result["job"]["idx"], 2)
        self.assertEqual(spawn.call_args[0][0], ["--tasks", "checkin", "--only", "2"])
        for _ in range(30):
            status = ds.action_status()
            if status["job"] and status["job"]["status"] != "running":
                break
            time.sleep(0.02)
        self.assertEqual(status["job"]["status"], "success")
        self.assertEqual(status["job"]["rc"], 0)

    def test_spawn_failure_returns_500(self):
        with mock.patch.object(ds, "_workbuddy_busy", return_value=False), \
             mock.patch.object(ds, "_spawn_action_process", side_effect=OSError("boom")):
            code, result = ds.start_action("query")
        self.assertEqual(code, 500)
        self.assertFalse(result["ok"])

    def test_trigger_query_alias(self):
        with mock.patch.object(ds, "_workbuddy_busy", return_value=False), \
             mock.patch.object(ds, "_spawn_action_process", side_effect=lambda args: FakeProc()):
            code, result = ds.trigger_query()
        self.assertEqual(code, 200)
        self.assertEqual(result["job"]["action"], "query")

    def test_composite_action_args(self):
        self._seed_keys(["13800000000"])
        cases = {
            "daily": ["--tasks", "checkin,travel,lottery,blindbox,redeem,makeup,gift,badges"],
            "claims": ["--tasks", "redeem,gift,badges"],
            "full": [],
        }
        for action, expected in cases.items():
            ds._ACTION_JOB = None
            with mock.patch.object(ds, "_workbuddy_busy", return_value=False), \
                 mock.patch.object(ds, "_spawn_action_process", side_effect=lambda args: FakeProc()) as spawn:
                code, result = ds.start_action(action)
            self.assertEqual(code, 200, action)
            self.assertTrue(result["ok"], action)
            self.assertEqual(spawn.call_args[0][0], expected, action)
            for _ in range(50):
                if ds.action_status()["job"]["status"] != "running":
                    break
                time.sleep(0.01)


class TokenHealthTests(StateDirMixin, unittest.TestCase):
    def test_reports_ok_access_expired_and_expired(self):
        now = int(time.time())
        store = {
            "13800000000": {
                "access_token": jwt_with({"exp": now + 3600}),
                "refresh_token": jwt_with({"exp": now + 86400}),
            },
            "13800138000": {
                "access_token": jwt_with({"exp": now - 10}),
                "refresh_token": jwt_with({"exp": now + 86400}),
            },
            "wechat-dead": {
                "access_token": jwt_with({"exp": now + 3600}),
                "refresh_token": jwt_with({"exp": now - 10}),
            },
        }
        with open(ds.STORE_FILE, "w", encoding="utf-8") as handle:
            json.dump(store, handle)
        out = {item["name"]: item["state"] for item in ds.token_health()}
        self.assertEqual(out["13800000000"], "ok")
        self.assertEqual(out["13800138000"], "access_expired")
        self.assertEqual(out["wechat-dead"], "expired")

    def test_includes_nickname(self):
        now = int(time.time())
        store = {"13800000000": {
            "access_token": jwt_with({"exp": now + 3600, "nickname": "赵"}),
            "refresh_token": jwt_with({"exp": now + 86400}),
        }}
        with open(ds.STORE_FILE, "w", encoding="utf-8") as handle:
            json.dump(store, handle)
        item = ds.token_health()[0]
        self.assertEqual(item["nickname"], "赵")

    def test_reports_revoked_when_live_probe_gets_401(self):
        """JWT exp 未到但服务端已吊销（实测 2026-12-20/21）：探活 401 要显示 revoked。"""
        import hashlib
        now = int(time.time())
        at = jwt_with({"iss": "https://www.workbuddy.cn/auth/realms/copilot", "exp": now + 3600})
        store = {"13800000000": {
            "access_token": at,
            "refresh_token": jwt_with({"exp": now + 86400}),
            "updated": "2026-12-21 09:23",
        }}
        with open(ds.STORE_FILE, "w", encoding="utf-8") as handle:
            json.dump(store, handle)
        fp = hashlib.sha1(at.encode("utf-8")).hexdigest()
        ds._TOKEN_PROBE_CACHE[fp] = {"alive": False, "checked": now}
        try:
            item = ds.token_health()[0]
        finally:
            ds._TOKEN_PROBE_CACHE.pop(fp, None)
        self.assertEqual(item["state"], "revoked")
        self.assertIs(item["alive"], False)

    def test_schedules_live_probe_for_real_token_without_cache(self):
        now = int(time.time())
        at = jwt_with({"iss": "https://www.workbuddy.cn/auth/realms/copilot", "exp": now + 3600})
        store = {"13800000000": {
            "access_token": at,
            "refresh_token": jwt_with({"exp": now + 86400}),
            "updated": "2026-12-21 09:23",
        }}
        with open(ds.STORE_FILE, "w", encoding="utf-8") as handle:
            json.dump(store, handle)
        with mock.patch.object(ds, "_schedule_token_probe") as sched:
            item = ds.token_health()[0]
        self.assertEqual(item["state"], "ok")
        self.assertIsNone(item["alive"])
        self.assertEqual(sched.call_count, 1)


class DeleteAccountTests(StateDirMixin, unittest.TestCase):
    def _seed(self):
        now = int(time.time())
        at1 = jwt_with({"sub": "u1", "exp": now + 3600})
        rt1 = jwt_with({"sub": "u1", "typ": "Offline", "exp": now + 86400})
        at2 = jwt_with({"sub": "u2", "exp": now + 3600})
        rt2 = jwt_with({"sub": "u2", "typ": "Offline", "exp": now + 86400})
        store = {
            "13800000000": {"access_token": at1, "refresh_token": rt1, "updated": "2026-12-16 10:00"},
            "13800138000": {"access_token": at2, "refresh_token": rt2, "updated": "2026-12-16 10:01"},
        }
        with open(ds.STORE_FILE, "w", encoding="utf-8") as handle:
            json.dump(store, handle)
        with open(ds.AT_FILE, "w", encoding="utf-8") as handle:
            handle.write(at1 + "@" + at2)
        history = {"ts": "2026-12-16T12:20:00+08:00", "mode": "query",
                   "accounts": [{"idx": 1, "name": "13*******00"}, {"idx": 2, "name": "13*******00"}]}
        with open(ds.HISTORY_FILE, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(history, ensure_ascii=False) + "\n")
        with open(ds.ENV_FILE, "w", encoding="utf-8") as handle:
            handle.write("WORKBUDDY_REFRESH_TOKEN='13800000000::%s\n13800138000::%s'\n" % (rt1, rt2))
        return at1, at2, rt1, rt2

    def test_delete_removes_store_at_file_env_and_locks_history(self):
        at1, at2, rt1, rt2 = self._seed()
        with mock.patch.object(ds, "_workbuddy_busy", return_value=False):
            code, result = ds.delete_account(2)
        self.assertEqual(code, 200)
        self.assertEqual(result["removed"], "13800138000")
        self.assertEqual(result["remaining"], 1)
        self.assertTrue(result["env_removed"])
        with open(ds.STORE_FILE, encoding="utf-8") as handle:
            store = json.load(handle)
        self.assertEqual(list(store.keys()), ["13800000000"])
        with open(ds.AT_FILE, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), at1)
        with open(ds.ENV_FILE, encoding="utf-8") as handle:
            env_text = handle.read()
        self.assertIn("13800000000::" + rt1, env_text)
        self.assertNotIn("13800138000", env_text)
        # 历史里脱敏名称已被固化，删除后 idx 变化也不会把账号2错认成账号1
        records = ds._enrich_history(ds.load_history())
        self.assertEqual([a["name"] for a in records[0]["accounts"]], ["13800000000", "13800138000"])

    def test_delete_missing_account_returns_404(self):
        self._seed()
        with mock.patch.object(ds, "_workbuddy_busy", return_value=False):
            code, result = ds.delete_account(9)
        self.assertEqual(code, 404)

    def test_delete_refuses_while_busy(self):
        self._seed()
        with mock.patch.object(ds, "_workbuddy_busy", return_value=True):
            code, result = ds.delete_account(1)
        self.assertEqual(code, 409)


if __name__ == "__main__":
    unittest.main()

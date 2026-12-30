"""2026-12-30 全面审查修复的专项回归测试。

覆盖：CLI 参数边界与 --help 零副作用、env 新 RT 回退与防串号、并发防重状态锁与唯一 tmp、
api_retry 边界、看板 HTTP 层端到端 CSRF/访问令牌/请求体上限/安全头、防错位删号与操作、
手动操作超时看门狗、后台查询进程回收、扫码轮询并发占位锁、历史尾读等价性、调度合并与日志轮转、
workflow YAML 与 requirements 校验、登录结果 0600 去重保存。
"""
import ast
import contextlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS_DIR = ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import dashboard_server as ds
import scheduler
import workbuddy_login as wb_login
from test_workbuddy_core import load_functions

try:
    import yaml
except Exception:
    yaml = None


SOURCE_PATH = ROOT / "workbuddy_daily.py"


def make_jwt(payload):
    def enc(obj):
        raw = json.dumps(obj).encode("utf-8")
        import base64
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return enc({"alg": "HS256", "typ": "JWT"}) + "." + enc(payload) + ".sig"


def _seed_offline_store(state_dir, phone="13800000000"):
    """在临时 state 目录写一份不触发 auto_refresh 的令牌池（updated=now 且 AT exp 在 30 天后）。"""
    os.makedirs(state_dir, exist_ok=True)
    at = make_jwt({"sub": "u-" + phone, "preferred_username": phone, "exp": int(time.time()) + 30 * 86400})
    store = {phone: {
        "access_token": at,
        "refresh_token": make_jwt({"sub": "u-" + phone, "typ": "Offline", "exp": int(time.time()) + 60 * 86400}),
        "updated": time.strftime("%Y-%m-%d %H:%M"),
    }}
    with open(os.path.join(state_dir, "wb_refresh_tokens.json"), "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False)
    return store


class OnlyArgTests(unittest.TestCase):
    def test_parse_only_valid_and_absent(self):
        mod = load_functions("_parse_only_index")
        fn = mod["_parse_only_index"]
        self.assertIsNone(fn(["prog"], 4))
        self.assertEqual(0, fn(["prog", "--only", "1"], 4))
        self.assertEqual(1, fn(["prog", "--only", "2"], 4))
        self.assertEqual(3, fn(["prog", "--only", "4"], 4))

    def test_parse_only_invalid_values_exit_2(self):
        mod = load_functions("_parse_only_index")
        fn = mod["_parse_only_index"]
        for argv in (
            ["prog", "--only", "0"],
            ["prog", "--only", "-1"],
            ["prog", "--only", "5"],
            ["prog", "--only", "abc"],
            ["prog", "--only", ""],
            ["prog", "--only"],
        ):
            with self.subTest(argv=argv):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as cm:
                        fn(argv, 4)
                self.assertEqual(2, cm.exception.code)
                self.assertIn("--only 参数无效", stderr.getvalue())

    def test_help_cli_runs_offline_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = os.path.join(tmp, "state_not_created")
            env = {k: v for k, v in os.environ.items()
                   if k not in ("WORKBUDDY_REFRESH_TOKEN", "WORKBUDDY_SKIP_CAMPAIGN_APP")}
            env["WORKBUDDY_STATE_DIR"] = state_dir
            p = subprocess.run([sys.executable, str(SOURCE_PATH), "--help"],
                               cwd=tmp, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(0, p.returncode, p.stderr)
            self.assertIn("--only", p.stdout)
            self.assertIn("--help", p.stdout)
            # _state_dir() 在导入早期仅 mkdir 空目录属无副作用；关键是不得写任何凭据/历史/状态文件、不得发网络请求
            files_created = list(Path(state_dir).rglob("*")) if os.path.exists(state_dir) else []
            self.assertEqual([], [str(f) for f in files_created], "--help 不应生成任何凭据或状态文件")

    def test_invalid_only_and_missing_tasks_cli_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = os.path.join(tmp, "state")
            _seed_offline_store(state_dir)
            base_env = {k: v for k, v in os.environ.items()
                        if k not in ("WORKBUDDY_REFRESH_TOKEN", "WORKBUDDY_SKIP_CAMPAIGN_APP")}
            base_env["WORKBUDDY_STATE_DIR"] = state_dir
            for args in (["--only", "0"], ["--only", "99"], ["--tasks"], ["--skip-tasks"]):
                with self.subTest(args=args):
                    p = subprocess.run([sys.executable, str(SOURCE_PATH)] + args,
                                       cwd=tmp, env=base_env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(2, p.returncode, p.stderr)
                    self.assertIn("❌", p.stderr)
            self.assertFalse(os.path.exists(os.path.join(state_dir, "dashboard_history.jsonl")))


class RefreshFallbackEnvTests(unittest.TestCase):
    def _module(self, store_path, at_file, refresh_fn):
        return load_functions(
            "_refresh_account_once", "_rebuild_token_file", "jwt_user",
            os=os, json=json, time=time, REFRESH_STORE=str(store_path), TOKEN_FILE=str(at_file),
            refresh_one=refresh_fn,
        )

    def test_env_rt_fallback_matches_own_account_and_skips_other_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sp, ap = root / "tokens.json", root / "at.txt"
            store = {
                "13800000000": {"access_token": "old-at", "refresh_token": "old-rt", "extra": "keep"},
                "13800138000": {"access_token": "other-at", "refresh_token": "other-rt"},
            }
            sp.write_text(json.dumps(store), encoding="utf-8")
            calls = []

            def refresh(rt, at):
                calls.append(rt)
                if rt == "env-rt-0000":
                    return "new-at-0000", "new-rt-0000"
                return None, "invalid_grant: refresh token revoked"

            mod = self._module(sp, ap, refresh)
            env_val = "13800138000:other-e-at:other-env-rt\n13800000000:own-e-at:env-rt-0000"
            with mock.patch.dict(os.environ, {"WORKBUDDY_REFRESH_TOKEN": env_val}):
                acc = {"note": "13800000000", "access_token": "old-at", "refresh_token": "old-rt"}
                logs = []
                self.assertTrue(mod["_refresh_account_once"](acc, logs.append))
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual("new-rt-0000", saved["13800000000"]["refresh_token"])
            self.assertEqual("new-at-0000", saved["13800000000"]["access_token"])
            self.assertEqual("keep", saved["13800000000"]["extra"])
            self.assertEqual(store["13800138000"], saved["13800138000"])
            # 关键：没有拿其他手机号开头的 env RT 去刷本账号
            self.assertNotIn("other-env-rt", calls)
            self.assertIn("env-rt-0000", calls)
            self.assertEqual("new-rt-0000", acc["refresh_token"])

    def test_env_rt_fallback_never_uses_other_account_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sp, ap = root / "tokens.json", root / "at.txt"
            sp.write_text(json.dumps({"13800000000": {"access_token": "old-at", "refresh_token": "old-rt"}}), encoding="utf-8")
            calls = []

            def refresh(rt, at):
                calls.append(rt)
                return None, "invalid_grant: refresh token revoked"

            mod = self._module(sp, ap, refresh)
            with mock.patch.dict(os.environ, {"WORKBUDDY_REFRESH_TOKEN": "13800138000:at:other-env-rt"}):
                acc = {"note": "13800000000", "access_token": "old-at", "refresh_token": "old-rt"}
                self.assertFalse(mod["_refresh_account_once"](acc, lambda m: None))
            self.assertEqual(["old-rt"], calls)


class StateAndRetryEdgeTests(unittest.TestCase):
    def test_api_retry_retries_zero_or_negative_still_runs_once(self):
        mod = load_functions("api_retry", time=types.SimpleNamespace(sleep=lambda s: None))

        class S:
            def __init__(self):
                self.n = 0

            def post(self, url, **kw):
                self.n += 1
                return types.SimpleNamespace(status_code=200)

        for r in (0, -3, None):
            s = S()
            res = mod["api_retry"](s, "POST", "https://example.test", body={}, retries=r)
            self.assertEqual(200, res.status_code)
            self.assertEqual(1, s.n)

    def test_benefit_guard_concurrent_marks_keep_all_keys_without_tmp_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            bfile = os.path.join(tmp, "benefit.json")
            mod = load_functions(
                "_benefit_state_path", "_benefit_state_load", "_benefit_state_save",
                "_benefit_guard_key", "_benefit_guard_mark",
                os=os, json=json, time=time, hashlib=__import__("hashlib"),
                BENEFIT_STATE_FILE=bfile, _BENEFIT_STATE_LOCK=threading.Lock(),
            )
            def mark(i):
                mod["_benefit_guard_mark"]("gift", "uid-%d" % i, "2027-01-01", "ok", 10)

            threads = [threading.Thread(target=mark, args=(i,)) for i in range(24)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            data = json.loads(Path(bfile).read_text(encoding="utf-8"))
            self.assertEqual(24, len(data))
            leftovers = [f for f in os.listdir(tmp) if ".tmp" in f]
            self.assertEqual([], leftovers)


class FakeHandlerIO:
    """轻量模拟 Handler 用于 _read_json_body 纯逻辑测试（不启 socket）。"""


def _bare_handler(headers_dict, body_bytes=b""):
    h = ds.Handler.__new__(ds.Handler)
    h.headers = headers_dict
    h.rfile = io.BytesIO(body_bytes)
    h.close_connection = False
    return h


class DashboardHttpE2ETests(unittest.TestCase):
    """在 127.0.0.1:0 起真实 HTTP 服务做端到端验证（打桩业务函数，不起真实签到进程）。"""

    def setUp(self):
        self.srv = ds.DashboardHTTPServer(("127.0.0.1", 0), ds.Handler)
        self.port = self.srv.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.thread.join(timeout=5)
        self.srv.server_close()

    def req(self, method, path, headers=None, body=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                raw = resp.read()
                return resp.status, dict(resp.headers.items()), raw
        except urllib.error.HTTPError as e:
            try:
                raw = e.read()
                hdrs = dict(e.headers.items())
                return e.code, hdrs, raw
            finally:
                e.close()

    def test_csrf_token_and_body_limits_end_to_end(self):
        with mock.patch.object(ds, "DASH_TOKEN", ""), \
             mock.patch.object(ds, "start_action", return_value=(200, {"ok": True})) as sa, \
             mock.patch.object(ds, "delete_account", return_value=(200, {"ok": True})) as da, \
             mock.patch.object(ds, "build_overview", return_value={"meta": {"version": "mock-v"}}):
            # 1. 跨站 Origin 写请求 -> 403，业务函数不被调用
            code, _, raw = self.req("POST", "/api/actions",
                                    headers={"Origin": "http://evil.example", "Content-Type": "application/json"},
                                    body='{"action":"checkin"}')
            self.assertEqual(403, code)
            self.assertFalse(sa.called)

            code, _, _ = self.req("DELETE", "/api/accounts/1",
                                  headers={"Origin": "http://evil.example"}, body=b"")
            self.assertEqual(403, code)
            self.assertFalse(da.called)

            # 2. Sec-Fetch-Site: cross-site 也拦截
            code, _, _ = self.req("POST", "/api/query",
                                  headers={"Sec-Fetch-Site": "cross-site", "Origin": "http://evil.example"}, body="{}")
            self.assertEqual(403, code)

            # 3. 同源写请求正常执行并透传 name 参数
            code, hdrs, _ = self.req("POST", "/api/actions",
                                     headers={"Origin": self.base, "Content-Type": "application/json"},
                                     body='{"action":"checkin","idx":2,"name":"13800138000"}')
            self.assertEqual(200, code)
            self.assertEqual("SAMEORIGIN", hdrs.get("X-Frame-Options"))
            self.assertEqual("no-referrer", hdrs.get("Referrer-Policy"))
            self.assertEqual(("checkin", 2), sa.call_args[0][:2])
            self.assertEqual("13800138000", sa.call_args[1].get("expected_name"))

            code, _, _ = self.req("DELETE", "/api/accounts/2?name=13800138000",
                                  headers={"Origin": self.base}, body=b"")
            self.assertEqual(200, code)
            self.assertEqual("13800138000", da.call_args[1].get("expected_name"))

            # 4. 非法 JSON 返回 400，超长 body 返回 413（不再静默吞成 {} 触发操作）
            sa.reset_mock()
            code, _, _ = self.req("POST", "/api/actions",
                                  headers={"Origin": self.base, "Content-Type": "application/json"},
                                  body="{not json")
            self.assertEqual(400, code)
            self.assertFalse(sa.called)

            code, _, _ = self.req("POST", "/api/actions",
                                  headers={"Origin": self.base, "Content-Type": "application/json"},
                                  body="x" * 9000)
            self.assertEqual(413, code)
            self.assertFalse(sa.called)

            # 5. curl 不带 Origin 保持兼容可用
            code, _, _ = self.req("POST", "/api/query", headers={"Content-Type": "application/json"}, body="{}")
            self.assertEqual(200, code)

        # 6. 设置 DASH_TOKEN 后启用访问令牌校验
        with mock.patch.object(ds, "DASH_TOKEN", "tok-secret-123"), \
             mock.patch.object(ds, "start_action", return_value=(200, {"ok": True})), \
             mock.patch.object(ds, "build_overview", return_value={"meta": {"version": "mock-v"}}):
            self.assertEqual(401, self.req("GET", "/api/overview")[0])
            self.assertEqual(401, self.req("GET", "/api/overview", headers={"X-WBDash-Token": "bad"})[0])
            code, _, raw = self.req("GET", "/api/overview", headers={"X-WBDash-Token": "tok-secret-123"})
            self.assertEqual(200, code)
            self.assertEqual("mock-v", json.loads(raw.decode("utf-8"))["meta"]["version"])
            # /healthz 与静态页面保持开放供探活和登录设置页使用
            self.assertEqual(200, self.req("GET", "/healthz")[0])
            self.assertEqual(401, self.req("POST", "/api/query", body="{}")[0])
            self.assertEqual(200, self.req("POST", "/api/query",
                                           headers={"X-WBDash-Token": "tok-secret-123"}, body="{}")[0])

        # 7. handle_error 对超时与断连静默
        try:
            raise socket.timeout("timed out")
        except socket.timeout:
            self.srv.handle_error(None, None)  # 不应抛出或打印堆栈
        self.assertEqual(30, ds.Handler.timeout)

    def test_read_json_body_unit_cases(self):
        h = _bare_handler({"Content-Length": "8193"})
        self.assertEqual({}, h._read_json_body())
        self.assertEqual(413, h._body_error[0])

        h = _bare_handler({"Content-Length": "abc"})
        h._read_json_body()
        self.assertEqual(400, h._body_error[0])

        h = _bare_handler({"Content-Length": "5"}, b"{}")
        h._read_json_body()
        self.assertEqual(400, h._body_error[0])

        h = _bare_handler({"Content-Length": "4"}, b"[1]")
        h._read_json_body()
        self.assertEqual(400, h._body_error[0])


class AccountGuardAndActionWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_store, self.old_at, self.old_hist = ds.STORE_FILE, ds.AT_FILE, ds.HISTORY_FILE
        root = self.tmp.name
        ds.STORE_FILE = os.path.join(root, "wb_refresh_tokens.json")
        ds.AT_FILE = os.path.join(root, "tokens.txt")
        ds.HISTORY_FILE = os.path.join(root, "history.jsonl")
        ds.ENV_FILE = os.path.join(root, ".env")
        with open(ds.STORE_FILE, "w", encoding="utf-8") as fh:
            json.dump({"A111": {"access_token": "", "refresh_token": "r1"},
                       "B222": {"access_token": "", "refresh_token": "r2"}}, fh)
        self.old_job = ds._ACTION_JOB
        ds._ACTION_JOB = None

    def tearDown(self):
        ds.STORE_FILE, ds.AT_FILE, ds.HISTORY_FILE = self.old_store, self.old_at, self.old_hist
        ds._ACTION_JOB = self.old_job
        self.tmp.cleanup()

    def test_delete_and_action_expected_name_mismatch_returns_409(self):
        with mock.patch.object(ds, "_workbuddy_busy", return_value=False):
            code, res = ds.delete_account(2, expected_name="WRONG")
            self.assertEqual(409, code)
            self.assertFalse(res["ok"])
            # 文件未被改动
            saved = json.loads(Path(ds.STORE_FILE).read_text(encoding="utf-8"))
            self.assertEqual({"A111", "B222"}, set(saved.keys()))

            # start_action 陈旧 name 不匹配 -> 409 且不 spawn
            with mock.patch.object(ds, "_spawn_action_process") as sp:
                code, res = ds.start_action("checkin", 2, expected_name="A111")
                self.assertEqual(409, code)
                self.assertFalse(sp.called)

            # name 匹配 -> 正常删除与正常启动
            code, res = ds.delete_account(2, expected_name="B222")
            self.assertEqual(200, code)
            saved = json.loads(Path(ds.STORE_FILE).read_text(encoding="utf-8"))
            self.assertEqual({"A111"}, set(saved.keys()))

            class GoodProc:
                pid = 12345

                def wait(self, timeout=None):
                    return 0

            with mock.patch.object(ds, "_spawn_action_process", side_effect=lambda args: GoodProc()) as sp:
                code, res = ds.start_action("checkin", 1, expected_name="A111")
                self.assertEqual(200, code)
                self.assertEqual(["--tasks", "checkin", "--only", "1"], sp.call_args[0][0])

    def test_watchdog_timeout_kills_and_releases_lock(self):
        killed = []

        class TimeoutProc:
            pid = 987654

            def __init__(self):
                self.calls = 0

            def wait(self, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise subprocess.TimeoutExpired("fake", timeout or 1)
                return -9

            def kill(self):
                killed.append(self.pid)

        ds._ACTION_JOB = {"id": "job-t", "status": "running", "action": "full"}
        with mock.patch.object(ds, "_kill_action_tree", side_effect=lambda p: killed.append(p.pid)), \
             mock.patch.object(ds, "_read_action_output", return_value="partial output"):
            ds._watch_action("job-t", TimeoutProc(), timeout_sec=10)
        job = ds.action_status()["job"]
        self.assertEqual("failed", job["status"])
        self.assertEqual(-9, job["rc"])
        self.assertIn("时间上限", job["output"])
        self.assertEqual(1, len(killed))

        # 锁已释放：可以立即再次启动新操作
        class OkProc:
            pid = 123

            def wait(self, timeout=None):
                return 0

        with mock.patch.object(ds, "_workbuddy_busy", return_value=False), \
             mock.patch.object(ds, "_spawn_action_process", side_effect=lambda args: OkProc()):
            code, res = ds.start_action("checkin")
            self.assertEqual(200, code)

    def test_watchdog_compatible_with_legacy_wait_stub_without_timeout_kw(self):
        class LegacyProc:
            pid = 1

            def wait(self):
                return 0

        ds._ACTION_JOB = {"id": "job-leg", "status": "running"}
        with mock.patch.object(ds, "_read_action_output", return_value="ok"):
            ds._watch_action("job-leg", LegacyProc(), timeout_sec=10)
        self.assertEqual("success", ds.action_status()["job"]["status"])


class BackgroundQueryAndPollConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.old_sessions = dict(ds._LOGIN_SESSIONS)
        with ds._LOGIN_SESSIONS_LOCK:
            ds._LOGIN_SESSIONS.clear()
            ds._LOGIN_POLL_ACTIVE.clear()

    def tearDown(self):
        with ds._LOGIN_SESSIONS_LOCK:
            ds._LOGIN_SESSIONS.clear()
            ds._LOGIN_SESSIONS.update(self.old_sessions)
            ds._LOGIN_POLL_ACTIVE.clear()

    def test_trigger_background_query_reaps_child_and_avoids_busy(self):
        with mock.patch.object(ds, "_workbuddy_busy", return_value=True), \
             mock.patch.object(ds.subprocess, "Popen") as pop:
            self.assertFalse(ds.trigger_background_query())
            self.assertFalse(pop.called)

        fake_proc = mock.Mock()
        fake_proc.wait = mock.Mock(return_value=0)
        with mock.patch.object(ds, "_workbuddy_busy", return_value=False), \
             mock.patch.object(ds.os.path, "isfile", return_value=True), \
             mock.patch.object(ds, "LOG_DIR", tempfile.mkdtemp()), \
             mock.patch.object(ds.subprocess, "Popen", return_value=fake_proc):
            self.assertTrue(ds.trigger_background_query())
            for _ in range(50):
                if fake_proc.wait.called:
                    break
                time.sleep(0.01)
            self.assertTrue(fake_proc.wait.called, "后台查询子进程必须由线程 wait() 回收防僵尸")

    def test_wechat_poll_concurrent_same_state_blocks_duplicate_upstream_call(self):
        with ds._LOGIN_SESSIONS_LOCK:
            ds._LOGIN_SESSIONS["st-conc"] = {"created": time.time()}
        gate = threading.Event()
        entered = threading.Event()
        calls = []

        class SlowReqs:
            def get(self, url, **kw):
                calls.append(url)
                entered.set()
                gate.wait(timeout=5)
                return types.SimpleNamespace(json=lambda: {"code": 11217, "msg": "pending"})

        old_reqs = ds._wb_requests
        ds._wb_requests = lambda: SlowReqs()
        try:
            t1_out = []
            t1 = threading.Thread(target=lambda: t1_out.append(ds.wechat_login_poll("st-conc")))
            t1.start()
            self.assertTrue(entered.wait(timeout=3))
            # 第一个请求还在上游长轮询中时，第二个并发请求立即返回 pending 且不再打上游
            code, res = ds.wechat_login_poll("st-conc")
            self.assertEqual(200, code)
            self.assertEqual("pending", res["status"])
            self.assertEqual(1, len(calls))
            gate.set()
            t1.join(timeout=5)
            self.assertEqual([(200, {"ok": True, "status": "pending"})], t1_out)
            with ds._LOGIN_SESSIONS_LOCK:
                self.assertNotIn("st-conc", ds._LOGIN_POLL_ACTIVE)
            # 后续正常轮询可继续打上游（锁已释放）
            code, res = ds.wechat_login_poll("st-conc")
            self.assertEqual(200, code)
            self.assertEqual(2, len(calls))
        finally:
            ds._wb_requests = old_reqs


class HistoryLoadEquivalenceTests(unittest.TestCase):
    def test_load_history_exact_match_with_old_full_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            hf = os.path.join(tmp, "dashboard_history.jsonl")
            old_hf = ds.HISTORY_FILE
            ds.HISTORY_FILE = hf
            try:
                # 1) 不存在与空文件
                self.assertEqual([], ds.load_history())
                open(hf, "w").close()
                self.assertEqual([], ds.load_history())

                # 2) 构造 1200 行（含超长行、坏行、非 dict 行），其中部分行含多字节中文，强制跨窗口与窗口扩容
                expected_all = []
                lines = []
                for i in range(1200):
                    if i % 97 == 0:
                        lines.append("{broken json")
                        continue
                    if i % 89 == 0:
                        lines.append("123")
                        continue
                    rec = {"i": i, "ts": "2026-12-30T10:00:%02d+08:00" % (i % 60), "pad": "中文测试" * (10 + (i % 120))}
                    expected_all.append(rec)
                    lines.append(json.dumps(rec, ensure_ascii=False))
                with open(hf, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write("\n".join(lines) + "\n")

                expected = expected_all[-ds.HISTORY_LIMIT:]
                got = ds.load_history()
                self.assertEqual(expected, got)
                self.assertEqual(ds.HISTORY_LIMIT, len(got))

                # 3) 少于 HISTORY_LIMIT 条
                few = [{"i": i} for i in range(12)]
                with open(hf, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write("\n".join(json.dumps(r) for r in few) + "\n")
                self.assertEqual(few, ds.load_history())
            finally:
                ds.HISTORY_FILE = old_hf


class SchedulerAndLoginSaveTests(unittest.TestCase):
    def test_should_merge_into_full_truth_table(self):
        self.assertTrue(scheduler.should_merge_into_full("retry", True))
        self.assertTrue(scheduler.should_merge_into_full("buddy", True))
        self.assertFalse(scheduler.should_merge_into_full("full", True))
        self.assertFalse(scheduler.should_merge_into_full("retry", False))
        self.assertFalse(scheduler.should_merge_into_full("buddy", False))

    def test_rotate_logs_keeps_tail_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "cron.log")
            with open(p, "w", encoding="utf-8") as fh:
                for i in range(200):
                    fh.write("line-%03d\n" % i)
            with mock.patch.object(scheduler, "LOG_DIR", tmp), \
                 mock.patch.object(scheduler, "SCHED_LOG", os.path.join(tmp, "scheduler.log")), \
                 mock.patch.object(scheduler, "LOG_ROTATE_BYTES", 100), \
                 mock.patch.object(scheduler, "LOG_KEEP_LINES", 30):
                scheduler.rotate_logs()
            rows = Path(p).read_text(encoding="utf-8").splitlines()
            self.assertEqual(30, len(rows))
            self.assertEqual("line-170", rows[0])
            self.assertEqual("line-199", rows[-1])

    def test_save_login_result_atomic_0600_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            fp = os.path.join(tmp, "wb_login_result.json")
            wb_login.save_login_result({"phone": "13800000000", "access_token": "at-v1", "refresh_token": "rt-v1"}, fp)
            wb_login.save_login_result({"phone": "13800000000", "access_token": "at-v2", "refresh_token": "rt-v2"}, fp)
            data = json.loads(Path(fp).read_text(encoding="utf-8"))
            self.assertIsInstance(data, list)
            self.assertEqual(1, len(data))
            self.assertEqual("at-v2", data[0]["access_token"])
            for i in range(25):
                wb_login.save_login_result({"phone": "139%08d" % i, "access_token": "a", "refresh_token": "r"}, fp)
            data = json.loads(Path(fp).read_text(encoding="utf-8"))
            self.assertEqual(20, len(data))
            if os.name != "nt":
                mode = stat.S_IMODE(os.stat(fp).st_mode)
                self.assertEqual(0o600, mode)
            self.assertEqual([], [f for f in os.listdir(tmp) if ".tmp" in f])


class WorkflowAndRequirementsTests(unittest.TestCase):
    def test_workflow_yaml_and_requirements(self):
        wb_yml = (ROOT / ".github" / "workflows" / "workbuddy.yml").read_text(encoding="utf-8")
        test_yml = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
        self.assertIn("pip install -r requirements.txt", wb_yml)
        reqs = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        for pkg in ("requests", "websocket-client", "urllib3"):
            self.assertTrue(any(line.strip().startswith(pkg) for line in reqs.splitlines()), pkg)
        if yaml is not None:
            doc = yaml.safe_load(wb_yml)
            self.assertIsInstance(doc, dict)
            on_cfg = doc.get("on", doc.get(True))
            self.assertIsInstance(on_cfg, dict)
            self.assertNotIn("schedule", on_cfg, "云端定时 schedule 默认停用防与本地双跑")
            self.assertIn("workflow_dispatch", on_cfg)
            self.assertIsInstance(yaml.safe_load(test_yml), dict)

    def test_docs_no_longer_claim_unauthenticated_writes(self):
        for fn in ("README.md", "DASHBOARD.md"):
            txt = (ROOT / fn).read_text(encoding="utf-8")
            self.assertNotIn("**没有鉴权**", txt, fn)


if __name__ == "__main__":
    unittest.main()

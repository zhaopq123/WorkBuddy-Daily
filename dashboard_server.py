#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 签到看板 Web 服务（Termux / 纯标准库）

数据源：
  state/dashboard_history.jsonl   workbuddy_daily.py 每轮追加的脱敏摘要
  logs/*.log                      任务 / 调度器日志（读取时再脱敏一次）

接口：
  GET  /                       看板页面（dashboard.html）
  GET  /api/overview           最新摘要 + 历史 + 下次排程 + 调度器状态 + 默认日志尾
  GET  /api/logs?file=         指定日志尾部（只允许 logs/ 目录下 .log 文件）
  GET  /healthz                健康检查
  POST /api/login/wechat/start 创建官方 WorkBuddy 登录会话（与客户端相同的 auth/state 接口）
  POST /api/login/wechat/poll  轮询 auth/token；登录成功后保存账号并触发一次只读查询
  POST /api/query              手动触发一次只读查询（无任务在跑时）
  POST /api/actions            执行账号操作（手动签到 / 伙伴旅行 / 抽奖 / 续期等）
  GET  /api/action-status      查询当前或最近一次操作的执行状态与输出
  DELETE /api/accounts/<idx>   删除本地账号凭据

写接口仅用于「添加账号 / 查询 / 账号操作 / 删除账号」，仅监听局域网；任何响应与日志都不返回 token。
"""
import base64
import gzip
import hashlib
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.environ.get("WORKBUDDY_STATE_DIR", "").strip() or os.path.join(BASE_DIR, "state")
LOG_DIR = os.path.join(BASE_DIR, "logs")
HISTORY_FILE = os.path.join(STATE_DIR, "dashboard_history.jsonl")
STORE_FILE = os.path.join(STATE_DIR, "wb_refresh_tokens.json")
AT_FILE = os.path.join(STATE_DIR, "WORKBUDDY_ACCESS_TOKEN.txt")
HTML_FILE = os.path.join(BASE_DIR, "dashboard.html")
ENV_FILE = os.path.join(BASE_DIR, ".env")
ACTION_LOG_FILE = os.path.join(STATE_DIR, "action_last.log")
ASSET_DIR = os.path.join(BASE_DIR, "assets")
PID_FILE = os.path.join(STATE_DIR, "scheduler.pid")
TOKEN_PROBE_URL = "https://www.workbuddy.cn/v2/activity/growth/heatmap"
TOKEN_PROBE_TTL = 300          # 在线探活缓存秒数：JWT exp 未到也可能被服务端提前吊销
TOKEN_PROBE_RETRY_TTL = 30     # 探活结果未知（超时/网络异常）时缩短重试间隔
TOKEN_PROBE_TIMEOUT = 5
_TOKEN_PROBE_CACHE = {}        # at 指纹 -> {"alive": True/False/None, "checked": epoch}
_TOKEN_PROBE_INFLIGHT = set()
_TOKEN_PROBE_LOCK = threading.Lock()
STATIC_MIME = {
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".map": "application/json; charset=utf-8",
}
HOST = os.environ.get("WBDASH_HOST", "0.0.0.0")
PORT = int(os.environ.get("WBDASH_PORT", "8091"))
STARTED_AT = time.time()
HISTORY_LIMIT = 200
LOG_LINES_DEFAULT = 200
LOG_LINES_MAX = 2000
TZ = timezone(timedelta(hours=8))

LOGIN_BASE = "https://www.workbuddy.cn"
LOGIN_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/138.0.7204.251 Safari/537.36")
# 与 WorkBuddy 客户端「外部浏览器登录」完全一致的官方接口：
#   POST /v2/plugin/auth/state?platform=workbuddy  -> {state, authUrl}
#   GET  /v2/plugin/auth/token?state=...          -> code=11217 等待中；code=0 返回 accessToken/refreshToken
AUTH_STATE_URL = LOGIN_BASE + "/v2/plugin/auth/state"
AUTH_TOKEN_URL = LOGIN_BASE + "/v2/plugin/auth/token"
AUTH_PLATFORM = "workbuddy"
AUTH_PENDING_CODE = 11217
LOGIN_SESSION_TTL = 600
_LOGIN_SESSIONS = {}
_LOGIN_SESSIONS_LOCK = threading.Lock()

JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}")
BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}")
SECRET_RE = re.compile(r"(?i)((?:token|secret|password|passwd|authorization)\s*[:=]\s*)[^\s,;]+")


def sanitize(text):
    """日志里可能出现令牌，返回给前端前统一脱敏；账号（手机号）按用户要求原样展示。"""
    value = str(text or "")
    value = JWT_RE.sub("***JWT***", value)
    value = BEARER_RE.sub(r"\1***", value)
    value = SECRET_RE.sub(r"\1***", value)
    return value


def _atomic_write(path, text, mode=0o600):
    tmp = "%s.tmp-%d-%s" % (path, os.getpid(), secrets.token_hex(4))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _jwt_claims(tok):
    try:
        seg = str(tok or "").split(".")
        if len(seg) != 3:
            return {}
        s = seg[1] + "=" * (-len(seg[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(s).decode("utf-8", "replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _store_entries():
    """读取令牌池：[（账号, 条目）]；读不到或格式异常时返回空列表。"""
    try:
        with open(STORE_FILE, encoding="utf-8") as fh:
            store = json.load(fh)
        if isinstance(store, dict):
            return [(str(key), value if isinstance(value, dict) else {})
                    for key, value in store.items()]
    except (OSError, ValueError):
        pass
    return []


def _account_keys():
    """令牌池中的账号标识（顺序对应主脚本 ACCOUNTS 的 idx），用于还原历史里的完整账号。"""
    return [key for key, _ in _store_entries()]


def _nickname_from_entry(entry):
    """从令牌池条目的 nickname 字段或 JWT 的 nickname 声明里取昵称。"""
    nick = str((entry or {}).get("nickname") or "").strip()
    if nick:
        return nick
    claims = _jwt_claims((entry or {}).get("access_token") or (entry or {}).get("refresh_token") or "")
    return str(claims.get("nickname") or "").strip()


def _account_nicknames():
    """账号 → 昵称；没有昵称的账号不出现在结果里。"""
    result = {}
    for key, entry in _store_entries():
        nick = _nickname_from_entry(entry)
        if nick:
            result[key] = nick
    return result


def _account_list():
    """令牌池账号清单（含昵称），给看板做展示与昵称映射。"""
    rows = []
    for idx, (key, entry) in enumerate(_store_entries(), 1):
        rows.append({
            "idx": idx,
            "name": key,
            "nickname": _nickname_from_entry(entry),
            "updated": str(entry.get("updated") or ""),
        })
    return rows


def _enrich_history(records):
    """旧历史记录只存了脱敏手机号（含 *）或空名时，按 idx 回填令牌池中的完整账号名；
    同时按账号补上昵称（来自令牌 JWT 的 nickname 声明），供看板优先展示昵称。

    已经写明完整账号的记录不再按 idx 覆盖，避免删除账号后序号变化导致串号。
    """
    keys = _account_keys()
    nicks = _account_nicknames()
    if not keys and not nicks:
        return records
    for rec in records:
        for acct in (rec.get("accounts") or []):
            if not isinstance(acct, dict):
                continue
            name = str(acct.get("name") or "")
            if keys and (not name or "*" in name):
                idx = acct.get("idx")
                if isinstance(idx, int) and 1 <= idx <= len(keys):
                    acct["name"] = keys[idx - 1]
                    name = acct["name"]
            if not acct.get("nickname"):
                nick = nicks.get(name)
                if nick:
                    acct["nickname"] = nick
    return records


def _lock_history_names(keys):
    """删除账号前，把历史里按序号对应的脱敏名称固化成完整账号，防止删号后 idx 偏移对错账号。"""
    if not os.path.isfile(HISTORY_FILE):
        return False
    records = []
    try:
        with open(HISTORY_FILE, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        return False
    changed = False
    for rec in records:
        for acct in (rec.get("accounts") or []):
            if not isinstance(acct, dict):
                continue
            idx = acct.get("idx")
            name = str(acct.get("name") or "")
            if not (isinstance(idx, int) and 1 <= idx <= len(keys)):
                continue
            if name and "*" not in name:
                continue
            if acct.get("name") != keys[idx - 1]:
                acct["name"] = keys[idx - 1]
                changed = True
    if changed:
        text = "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n"
        try:
            _atomic_write(HISTORY_FILE, text, 0o600)
        except Exception:
            return False
    return changed


@contextmanager
def _refresh_store_lock():
    """与 workbuddy_daily.py 共用同一把令牌池文件锁，避免并发写坏 store。"""
    os.makedirs(STATE_DIR, exist_ok=True)
    fd = os.open(STORE_FILE + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        except ImportError:
            pass
        yield
    finally:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(fd)


def save_account_tokens(phone, at, rt):
    """把新登录账号写入令牌池并重建 AT 文件；返回 {"key", "is_new"}。"""
    sub = str(_jwt_claims(at).get("sub") or "")
    with _refresh_store_lock():
        store = {}
        if os.path.exists(STORE_FILE):
            try:
                with open(STORE_FILE, encoding="utf-8") as fh:
                    store = json.load(fh)
            except (OSError, ValueError) as exc:
                raise RuntimeError("令牌池文件读取失败：" + str(exc)[:80])
            if not isinstance(store, dict):
                raise RuntimeError("令牌池文件格式异常")
        key = phone if phone in store else ""
        if not key and sub:
            for existing_key, entry in store.items():
                if not isinstance(entry, dict):
                    continue
                existing_sub = str(_jwt_claims(entry.get("access_token", "")).get("sub") or "")
                if existing_sub and existing_sub == sub:
                    key = existing_key
                    break
        if not key:
            key = phone
        is_new = key not in store
        entry = store.get(key) if isinstance(store.get(key), dict) else {}
        entry.update({
            "refresh_token": rt,
            "access_token": at,
            "updated": time.strftime("%Y-%m-%d %H:%M"),
        })
        nick = str(_jwt_claims(at).get("nickname") or "").strip()
        if nick:
            entry["nickname"] = nick
        store[key] = entry
        _atomic_write(STORE_FILE, json.dumps(store, ensure_ascii=False, indent=1), 0o600)
        tokens = []
        for entry in store.values():
            tok = str((entry or {}).get("access_token") or "").strip()
            if tok and tok not in tokens:
                tokens.append(tok)
        if tokens:
            _atomic_write(AT_FILE, "@".join(tokens), 0o600)
    return {"key": key, "is_new": is_new}


def _login_headers():
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Origin": LOGIN_BASE,
        "Referer": LOGIN_BASE + "/",
        "User-Agent": LOGIN_UA,
    }


def _auth_headers():
    headers = _login_headers()
    headers.update({
        "X-No-Authorization": "true",
        "X-No-User-Id": "true",
        "X-No-Enterprise-Id": "true",
        "X-No-Department-Info": "true",
    })
    return headers


def _wb_requests():
    import requests
    try:
        from requests.packages.urllib3.exceptions import InsecureRequestWarning
        requests.packages.urllib3.disable_warnings(InsecureRequestWarning)
    except Exception:
        pass
    return requests


def wechat_login_start():
    """创建官方扫码登录会话：与 WorkBuddy 客户端相同的 auth/state 接口。"""
    try:
        resp = _wb_requests().post(
            AUTH_STATE_URL, params={"platform": AUTH_PLATFORM},
            headers=_auth_headers(), json={}, timeout=20, verify=False)
        payload = resp.json()
    except Exception as exc:
        return 502, {"ok": False, "error": "创建登录会话失败：" + str(exc)[:100]}
    if payload.get("code") != 0:
        msg = str(payload.get("msg") or payload.get("message") or payload.get("code") or "未知错误")
        return 502, {"ok": False, "error": "创建登录会话失败：" + msg[:120]}
    data = payload.get("data") or {}
    state = str(data.get("state") or "").strip()
    auth_url = str(data.get("authUrl") or data.get("auth_url") or "").strip()
    if not state or not auth_url:
        return 502, {"ok": False, "error": "登录接口未返回登录地址"}
    if not auth_url.startswith(("https://www.workbuddy.cn/", "https://staging.workbuddy.cn/")):
        return 502, {"ok": False, "error": "登录地址异常，已取消"}
    now = time.time()
    with _LOGIN_SESSIONS_LOCK:
        for key in [k for k, v in _LOGIN_SESSIONS.items()
                    if now - v.get("created", 0) > LOGIN_SESSION_TTL]:
            _LOGIN_SESSIONS.pop(key, None)
        _LOGIN_SESSIONS[state] = {"created": now}
    return 200, {"ok": True, "state": state, "auth_url": auth_url,
                 "expires_in": LOGIN_SESSION_TTL}


def wechat_login_poll(state):
    """轮询官方 auth/token；成功后写入令牌池并后台刷新看板数据。"""
    state = str(state or "").strip()
    if not state:
        return 400, {"ok": False, "error": "缺少登录会话标识"}
    now = time.time()
    with _LOGIN_SESSIONS_LOCK:
        session = _LOGIN_SESSIONS.get(state)
        if not session:
            return 404, {"ok": False, "error": "登录会话不存在或已失效，请重新发起扫码"}
        if now - session.get("created", 0) > LOGIN_SESSION_TTL:
            _LOGIN_SESSIONS.pop(state, None)
            return 400, {"ok": False, "error": "登录会话已过期，请重新发起扫码"}
    try:
        # 上游 auth/token 是长轮询接口（实测单次可挂 15–18 秒才返回 11217），
        # 读超时必须明显大于这个时长，否则会被误判成网络失败。
        resp = _wb_requests().get(
            AUTH_TOKEN_URL, params={"state": state},
            headers=_auth_headers(), timeout=30, verify=False)
        payload = resp.json()
    except Exception as exc:
        # 上游网络抖动/超时属于可重试错误，前端会继续轮询而不是直接结束登录会话
        return 502, {"ok": False, "retryable": True, "error": "查询登录状态失败：" + str(exc)[:100]}
    code = payload.get("code")
    if code == AUTH_PENDING_CODE:
        return 200, {"ok": True, "status": "pending"}
    if code != 0:
        msg = str(payload.get("msg") or payload.get("message") or "登录未完成")
        return 400, {"ok": False, "error": "登录失败：" + msg[:120]}
    data = payload.get("data") or {}
    at = str(data.get("accessToken") or data.get("access_token") or "").strip()
    rt = str(data.get("refreshToken") or data.get("refresh_token") or "").strip()
    if not at or not rt:
        return 400, {"ok": False, "error": "登录响应缺少 Token，未保存账号"}
    try:
        import workbuddy_login as wb_login
        problems = wb_login.validate_credentials(at, rt)
        if problems:
            return 400, {"ok": False, "error": "凭据校验未通过：" + "；".join(problems)[:160]}
    except Exception as exc:
        return 500, {"ok": False, "error": "凭据校验异常：" + str(exc)[:100]}
    claims = _jwt_claims(at)
    preferred = str(claims.get("preferred_username") or "").strip()
    nickname = str(claims.get("nickname") or "").strip()
    if preferred:
        account_hint = preferred
    else:
        account_hint = nickname or str(claims.get("sub") or "").strip() or ("wechat-%s" % state[:8])
    try:
        saved = save_account_tokens(account_hint, at, rt)
    except Exception as exc:
        return 500, {"ok": False, "error": "保存账号失败：" + str(exc)[:120]}
    with _LOGIN_SESSIONS_LOCK:
        _LOGIN_SESSIONS.pop(state, None)
    trigger_background_query()
    account = saved.get("key") or account_hint
    if saved.get("is_new"):
        message = "已添加账号 %s，正在后台拉取数据…" % account
    else:
        message = "已更新账号 %s 的登录凭据，正在刷新数据…" % account
    return 200, {"ok": True, "status": "success", "account": account,
                 "is_new": bool(saved.get("is_new")), "message": message}


def trigger_background_query():
    """登录成功后后台跑一次只读查询，尽快把新账号数据带入看板。"""
    try:
        run_sh = os.path.join(BASE_DIR, "run.sh")
        if not os.path.isfile(run_sh):
            return False
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "cron.log"), "a", encoding="utf-8") as out:
            subprocess.Popen(
                [run_sh, "--query"],
                cwd=BASE_DIR,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        return True
    except Exception:
        return False


def _workbuddy_busy():
    """是否已有 workbuddy_daily.py 任务在运行（调度器触发或上一次手动查询）。"""
    try:
        names = os.listdir("/proc")
    except OSError:
        return False
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join("/proc", name, "cmdline"), "rb") as fh:
                cmdline = fh.read().decode("utf-8", "ignore").replace("\0", " ")
        except OSError:
            continue
        if "workbuddy_daily.py" in cmdline:
            return True
    return False


ACTION_DEFS = {
    "query": {"label": "立即查询", "args": ["--query"]},
    "checkin": {"label": "手动签到", "args": ["--tasks", "checkin"]},
    "travel": {"label": "伙伴旅行领积分", "args": ["--tasks", "travel"]},
    "lottery": {"label": "抽奖", "args": ["--tasks", "lottery"]},
    "blindbox": {"label": "盲盒", "args": ["--tasks", "blindbox"]},
    "redeem": {"label": "连签兑换", "args": ["--tasks", "redeem"]},
    "makeup": {"label": "补签卡", "args": ["--tasks", "makeup"]},
    "gift": {"label": "礼包补偿", "args": ["--tasks", "gift"]},
    "badges": {"label": "徽章", "args": ["--tasks", "badges"]},
    "daily": {"label": "一键日常", "args": ["--tasks",
                                            "checkin,travel,lottery,blindbox,redeem,makeup,gift,badges"]},
    "claims": {"label": "一键领奖", "args": ["--tasks", "redeem,gift,badges"]},
    "full": {"label": "全流程", "args": []},
    "refresh": {"label": "刷新 Token 续期", "args": ["--refresh"]},
}
_ACTION_LOCK = threading.Lock()
_ACTION_JOB = None


def _read_action_output(limit=80):
    try:
        with open(ACTION_LOG_FILE, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ""
    return "\n".join(sanitize(line)[:400] for line in lines[-limit:])


def _spawn_action_process(args):
    run_sh = os.path.join(BASE_DIR, "run.sh")
    if not os.path.isfile(run_sh):
        raise OSError("未找到 run.sh")
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(ACTION_LOG_FILE, "w", encoding="utf-8") as out:
        return subprocess.Popen(
            [run_sh] + list(args), cwd=BASE_DIR, stdin=subprocess.DEVNULL,
            stdout=out, stderr=subprocess.STDOUT, start_new_session=True)


def _watch_action(job_id, proc):
    try:
        rc = proc.wait()
    except Exception:
        rc = -1
    output = _read_action_output()
    with _ACTION_LOCK:
        if _ACTION_JOB and _ACTION_JOB.get("id") == job_id:
            _ACTION_JOB.update({
                "status": "success" if rc == 0 else "failed",
                "rc": rc, "finished": time.time(), "output": output,
            })


def action_status():
    with _ACTION_LOCK:
        job = dict(_ACTION_JOB) if _ACTION_JOB else None
    if job and job.get("status") == "running":
        job.pop("output", None)
    elif job:
        job["output"] = job.get("output") or _read_action_output()
    return {"job": job, "busy": bool((job and job.get("status") == "running") or _workbuddy_busy())}


def start_action(action, idx=None):
    """后台执行看板操作（run.sh 指定参数），结果通过 /api/action-status 获取。"""
    action = str(action or "").strip().lower()
    spec = ACTION_DEFS.get(action)
    if not spec:
        return 400, {"ok": False, "error": "不支持的操作"}
    if idx is not None and idx != "":
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "账号序号无效"}
        if idx < 1:
            return 400, {"ok": False, "error": "账号序号无效"}
    else:
        idx = None
    if action == "refresh" and idx is not None:
        return 400, {"ok": False, "error": "刷新 Token 仅支持全部账号"}
    keys = _account_keys()
    if idx is not None and idx > len(keys):
        return 404, {"ok": False, "error": "账号不存在"}
    args = list(spec["args"])
    if idx is not None:
        args += ["--only", str(idx)]
    global _ACTION_JOB
    with _ACTION_LOCK:
        if _ACTION_JOB and _ACTION_JOB.get("status") == "running":
            return 409, {"ok": False, "error": "已有操作正在执行，请等待完成"}
        if _workbuddy_busy():
            return 409, {"ok": False, "error": "已有签到/查询任务在运行，请稍后再试"}
        try:
            proc = _spawn_action_process(args)
        except Exception as exc:
            return 500, {"ok": False, "error": "启动操作失败：" + str(exc)[:100]}
        _ACTION_JOB = {
            "id": secrets.token_hex(4), "action": action, "label": spec["label"],
            "idx": idx, "status": "running", "pid": proc.pid,
            "started": time.time(), "finished": None, "rc": None, "output": "",
        }
        job_id = _ACTION_JOB["id"]
    threading.Thread(target=_watch_action, args=(job_id, proc), daemon=True).start()
    target = ("账号 " + keys[idx - 1]) if (idx and 0 < idx <= len(keys)) else "全部账号"
    with _ACTION_LOCK:
        job = dict(_ACTION_JOB) if _ACTION_JOB else None
    if job and job.get("status") == "running":
        job.pop("output", None)
    return 200, {"ok": True, "message": "已开始「%s」（%s），完成后会自动显示结果" % (spec["label"], target), "job": job}


def trigger_query():
    """看板「立即查询」（保留旧接口）：等价于 query 操作。"""
    return start_action("query")


def _probe_token_alive(at):
    """只读探活：返回 True(200) / False(401 被吊销) / None(网络异常等未知)。"""
    if not at:
        return None
    try:
        req = urllib.request.Request(
            TOKEN_PROBE_URL,
            headers={"Authorization": "Bearer " + at, "Accept": "application/json",
                     "User-Agent": "WorkBuddy-Daily-Dashboard"},
        )
        ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(req, timeout=TOKEN_PROBE_TIMEOUT, context=ctx) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        return False if exc.code == 401 else None
    except Exception:
        return None


def _schedule_token_probe(key, at):
    """后台线程探活，不阻塞 /api/overview；结果写入缓存。"""
    with _TOKEN_PROBE_LOCK:
        if key in _TOKEN_PROBE_INFLIGHT:
            return
        _TOKEN_PROBE_INFLIGHT.add(key)

    def run():
        try:
            alive = _probe_token_alive(at)
            _TOKEN_PROBE_CACHE[key] = {"alive": alive, "checked": int(time.time())}
        finally:
            with _TOKEN_PROBE_LOCK:
                _TOKEN_PROBE_INFLIGHT.discard(key)

    threading.Thread(target=run, daemon=True).start()


def token_health():
    """各账号 Token 状态：ok / access_expired（仅 AT 过期，可自动续期）/ expired（RT 过期需重登）
    / revoked（JWT 未到期但服务端已吊销，需重新扫码）。

    JWT exp 只是本地声明：实测 2026-12-20/21 三个账号的令牌 exp 在 2027-01 中旬，
    却被服务端直接吊销（401）。所以对未过期的真实令牌再做一次只读探活（5 分钟缓存）。
    """
    try:
        with open(STORE_FILE, encoding="utf-8") as fh:
            store = json.load(fh)
    except (OSError, ValueError):
        return []
    if not isinstance(store, dict):
        return []
    now = int(time.time())
    result = []
    nicks = _account_nicknames()
    for idx, (key, entry) in enumerate(store.items(), 1):
        entry = entry if isinstance(entry, dict) else {}
        at = str(entry.get("access_token") or "")
        rt = str(entry.get("refresh_token") or "")
        at_claims = _jwt_claims(at)
        at_exp = at_claims.get("exp")
        rt_exp = _jwt_claims(rt).get("exp")
        at_exp = int(at_exp) if isinstance(at_exp, (int, float)) else None
        rt_exp = int(rt_exp) if isinstance(rt_exp, (int, float)) else None
        if not rt or (rt_exp is not None and now >= rt_exp):
            state = "expired"
        elif at_exp is not None and now >= at_exp:
            state = "access_expired"
        else:
            state = "ok"
        alive = None
        # 只探活 WorkBuddy 签发域的真实令牌；单测里的假 JWT 无 iss，不联网
        real_issuer = "workbuddy.cn" in str(at_claims.get("iss") or "")
        if at and real_issuer and state != "expired":
            fp = hashlib.sha1(at.encode("utf-8")).hexdigest()
            cached = _TOKEN_PROBE_CACHE.get(fp)
            ttl = TOKEN_PROBE_TTL if (cached and cached.get("alive") is not None) else TOKEN_PROBE_RETRY_TTL
            if cached is None or now - int(cached.get("checked") or 0) > ttl:
                _schedule_token_probe(fp, at)
            if cached is not None:
                alive = cached.get("alive")
            if alive is False:
                state = "revoked"
        result.append({"idx": idx, "name": str(key),
                       "nickname": nicks.get(str(key), ""),
                       "access_exp": at_exp,
                       "refresh_exp": rt_exp, "state": state, "alive": alive})
    return result


def _remove_env_account(key):
    """从 .env 的 WORKBUDDY_REFRESH_TOKEN 中移除指定账号，避免下次启动被回填。"""
    try:
        with open(ENV_FILE, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return False
    match = re.search(r"(WORKBUDDY_REFRESH_TOKEN\s*=\s*)(['\"])(.*?)(\2)", text, re.S)
    if not match:
        return False
    body = match.group(3)
    entries = body.replace("@", "\n").replace("&", "\n").splitlines()
    kept = []
    removed_any = False
    for line in entries:
        value = line.strip().strip("'\"")
        if not value:
            continue
        head = value.split(":", 1)[0].strip()
        if head == str(key):
            removed_any = True
            continue
        kept.append(value)
    if not removed_any:
        return False
    new_body = "\n".join(kept)
    new_text = text[:match.start(3)] + new_body + text[match.end(3):]
    try:
        _atomic_write(ENV_FILE, new_text, 0o600)
    except Exception:
        return False
    return True


def delete_account(idx):
    """删除本地账号：令牌池、AT 文件、.env 中的对应凭据；历史记录保留。"""
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return 400, {"ok": False, "error": "账号序号无效"}
    if _workbuddy_busy():
        return 409, {"ok": False, "error": "有任务正在运行，请稍后再试"}
    with _refresh_store_lock():
        store = {}
        if os.path.exists(STORE_FILE):
            try:
                with open(STORE_FILE, encoding="utf-8") as fh:
                    store = json.load(fh)
            except (OSError, ValueError) as exc:
                return 500, {"ok": False, "error": "令牌池读取失败：" + str(exc)[:80]}
            if not isinstance(store, dict):
                return 500, {"ok": False, "error": "令牌池格式异常"}
        keys = list(store.keys())
        if idx < 1 or idx > len(keys):
            return 404, {"ok": False, "error": "账号不存在"}
        removed = keys[idx - 1]
        _lock_history_names(keys)
        del store[removed]
        _atomic_write(STORE_FILE, json.dumps(store, ensure_ascii=False, indent=1), 0o600)
        tokens = []
        for entry in store.values():
            tok = str((entry or {}).get("access_token") or "").strip()
            if tok and tok not in tokens:
                tokens.append(tok)
        _atomic_write(AT_FILE, "@".join(tokens), 0o600)
    env_removed = _remove_env_account(removed)
    message = "已删除账号 " + removed + "，如需恢复请重新扫码登录"
    if env_removed:
        message += "（已同步移除 .env 配置）"
    return 200, {"ok": True, "removed": removed, "remaining": len(store),
                 "env_removed": env_removed, "message": message}


def load_history():
    records = []
    if not os.path.isfile(HISTORY_FILE):
        return records
    try:
        with open(HISTORY_FILE, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        pass
    return records[-HISTORY_LIMIT:]


def list_log_files():
    try:
        names = [name for name in os.listdir(LOG_DIR)
                 if name.endswith(".log") and os.path.isfile(os.path.join(LOG_DIR, name))]
    except OSError:
        return []
    names.sort(key=lambda name: os.path.getmtime(os.path.join(LOG_DIR, name)), reverse=True)
    return names


def default_log_name(files):
    """优先展示有内容的 cron.log；为空则挑最近一次任务日志，最后回落到调度器日志。"""
    def has_content(name):
        try:
            return os.path.getsize(os.path.join(LOG_DIR, name)) > 0
        except OSError:
            return False
    if "cron.log" in files and has_content("cron.log"):
        return "cron.log"
    for name in files:
        if name not in ("dashboard.log", "scheduler.out.log", "scheduler.log") and has_content(name):
            return name
    for name in ("scheduler.log", "cron.log"):
        if name in files:
            return name
    return files[0] if files else ""


def read_log_tail(name, lines=LOG_LINES_DEFAULT):
    name = os.path.basename(str(name or ""))
    if not name or not name.endswith(".log") or name not in list_log_files():
        return None
    path = os.path.join(LOG_DIR, name)
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - 256 * 1024)
            fh.seek(start)
            raw = fh.read()
        if start > 0:
            # 只读了尾部：丢弃可能被截断的首行，避免半行乱码
            cut = raw.find(b"\n")
            raw = raw[cut + 1:] if cut >= 0 else b""
        text = raw.decode("utf-8", "replace")
        limit = max(1, min(int(lines), LOG_LINES_MAX))
        rows = text.splitlines()[-limit:]
        return {
            "file": name,
            "size": size,
            "lines": [sanitize(row)[:500] for row in rows],
        }
    except (OSError, ValueError):
        return None


def scheduler_status():
    pid = None
    try:
        with open(PID_FILE, encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        pass
    running = False
    if pid:
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as fh:
                cmdline = fh.read().decode("utf-8", "ignore").replace("\0", " ")
            running = "scheduler.py" in cmdline
        except OSError:
            running = False
    schedule = []
    limits = {}
    try:
        import scheduler as wb_scheduler
        schedule = wb_scheduler.upcoming_runs(datetime.now(TZ).replace(tzinfo=None), limit=6)
        limits = {kind: int(seconds // 60) for kind, seconds in
                  (getattr(wb_scheduler, "MAX_RUNTIME", {}) or {}).items()}
    except Exception:
        schedule = []
    return {"running": running, "pid": pid if running else None,
            "schedule": schedule, "limits": limits}


def build_overview():
    history = _enrich_history(load_history())
    files = list_log_files()
    default_log = default_log_name(files)
    tail = read_log_tail(default_log, 60) if default_log else None
    return {
        "now": datetime.now(TZ).isoformat(timespec="seconds"),
        "server_uptime_sec": int(time.time() - STARTED_AT),
        "latest": history[-1] if history else None,
        "history": history,
        "accounts": _account_list(),
        "logs": {
            "files": files,
            "default": default_log,
            "tail": tail["lines"] if tail else [],
            "size": tail["size"] if tail else 0,
        },
        "scheduler": scheduler_status(),
        "busy": _workbuddy_busy(),
        "token_health": token_health(),
        "meta": {"host": HOST, "port": PORT, "version": "1.3.1"},
    }


_GZIP_CACHE = {}


def _gzip_cached(path, body):
    """静态资源体积较大且手机链路慢，压缩结果按 路径+大小 缓存复用。"""
    key = (path, len(body))
    cached = _GZIP_CACHE.get(key)
    if cached is None:
        cached = gzip.compress(body, 6)
        _GZIP_CACHE[key] = cached
    return cached


class Handler(BaseHTTPRequestHandler):
    server_version = "WBDash/1.3"
    disable_nagle_algorithm = True

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def _accepts_gzip(self):
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _send(self, code, body, content_type):
        if isinstance(body, str):
            body = body.encode("utf-8")
        compressed = None
        if len(body) >= 1024 and self._accepts_gzip():
            compressed = gzip.compress(body, 6)
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if compressed is not None:
            body = compressed
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self._write_body(body)

    def _write_body(self, data):
        """客户端中途断开时不再打印 BrokenPipe / ConnectionReset 堆栈。"""
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0 or length > 8192:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _serve_asset(self, rel):
        rel = rel.replace("\\", "/")
        candidate = os.path.normpath(os.path.join(ASSET_DIR, rel))
        if not candidate.startswith(ASSET_DIR + os.sep) or not os.path.isfile(candidate):
            self._json({"ok": False, "error": "not found"}, 404)
            return
        ext = os.path.splitext(candidate)[1].lower()
        try:
            with open(candidate, "rb") as fh:
                body = fh.read()
        except OSError:
            self._json({"ok": False, "error": "not found"}, 404)
            return
        encoded = None
        if self._accepts_gzip():
            encoded = _gzip_cached(candidate, body)
        self.send_response(200)
        self.send_header("Content-Type", STATIC_MIME.get(ext, "application/octet-stream"))
        if encoded is not None:
            body = encoded
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self._write_body(body)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/login/wechat/start":
            code, result = wechat_login_start()
        elif path == "/api/login/wechat/poll":
            body = self._read_json_body()
            code, result = wechat_login_poll(body.get("state"))
        elif path == "/api/query":
            code, result = start_action("query")
        elif path == "/api/actions":
            body = self._read_json_body()
            code, result = start_action(body.get("action"), body.get("idx"))
        else:
            self._json({"ok": False, "error": "not found"}, 404)
            return
        self._json(result, code)

    def do_DELETE(self):
        path = urlparse(self.path).path
        match = re.match(r"^/api/accounts/(\d+)$", path)
        if match:
            code, result = delete_account(match.group(1))
            self._json(result, code)
            return
        self._json({"ok": False, "error": "not found"}, 404)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html", "/dashboard.html"):
            try:
                with open(HTML_FILE, "rb") as fh:
                    html = fh.read()
            except OSError:
                self._json({"ok": False, "error": "dashboard.html not found"}, 500)
                return
            self._send(200, html, "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if path.startswith("/assets/"):
            self._serve_asset(path[len("/assets/"):])
            return
        if path == "/api/overview":
            try:
                self._json(build_overview())
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)[:200]}, 500)
            return
        if path == "/api/logs":
            query = parse_qs(parsed.query)
            name = (query.get("file") or [""])[0]
            try:
                lines = int((query.get("lines") or [LOG_LINES_DEFAULT])[0])
            except ValueError:
                lines = LOG_LINES_DEFAULT
            result = read_log_tail(name, lines)
            if result is None:
                self._json({"ok": False, "error": "log file not found"}, 404)
                return
            self._json({"ok": True, **result})
            return
        if path == "/api/action-status":
            self._json(action_status())
            return
        if path == "/healthz":
            self._json({"ok": True, "ts": datetime.now(TZ).isoformat(timespec="seconds")})
            return
        self._json({"ok": False, "error": "not found"}, 404)


class DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def main():
    server = DashboardHTTPServer((HOST, PORT), Handler)
    print("[wbdash] listening on http://%s:%d (state=%s)" % (HOST, PORT, STATE_DIR), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

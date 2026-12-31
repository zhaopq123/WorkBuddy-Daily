#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 签到台 · Token / Cookie 自动续期与续期流水（安全封装，不打印任何 token 明文）。

- WorkBuddy：RT 剩余有效期 ≤ 阈值（默认 7 天）自动续期，并保留「满 N 天（默认 10 天）定期轮换」保底防吊销；
  严格复用 workbuddy_daily 的官方 refresh_one 与令牌池锁，一次一个串行刷新，失败当天本轮不重试。
- 豆包会话心跳：调官方 CLI 同源 passport 心跳 security_token_beat 续服务端会话活跃期（默认每 6 天 144h 一次、极低频；失败不傻等 6 天）；
  失败当轮绝不重试；限流立即停本轮并全局冷却 24h；死号/停用号跳过；单号 10 分钟最小间隔硬闸；重启不重复轰炸。
- 豆包 Cookie：记录上游滑动续期时间与（若有）过期时间，提供保活状态展示与到期提醒。
- 所有续期事件写入 state/token_renewal_log.jsonl（0600，仅摘要，绝不含 token 值）。
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import random
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ8 = timezone(timedelta(hours=8))
BASE = Path(__file__).resolve().parent

DEFAULT_SETTINGS = {
    "wb_auto_enabled": True,
    "wb_renew_days": 7,
    "wb_max_interval_days": 10,
    "db_beat_enabled": True,
    "db_beat_interval_hours": 144,
}

BEAT_INTERVAL_MIN = 2
BEAT_INTERVAL_MAX = 168  # 支持到 7 天；默认 144h（6 天）
BEAT_URL = "https://accounts.doubao.com/passport/doubao/security_token_beat/"
BEAT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) SamanthaDoubao/2.39.2 Chrome/147.0.7727.149 Safari/537.36"
)
# 防封号/防限流护栏常量
MIN_BEAT_GAP_SECONDS = 600          # 单号任意两次心跳（含手动）最小间隔 10 分钟
RATE_LIMIT_COOLDOWN_SECONDS = 24 * 3600  # 触发限流后全局冷却 24 小时
REJECT_BACKOFF_SECONDS = 12 * 3600  # 单号被服务端拒绝后自动心跳退避 12 小时
ALERT_DEDUP_TRANSPORT_SECONDS = 12 * 3600
_RATE_LIMIT_BIZ_CODES = (710022002,)

_SETTINGS_LOCK_FILE = "renew_settings.lock"


def state_dir() -> Path:
    env = os.environ.get("WORKBUDDY_STATE_DIR", "").strip()
    return Path(env) if env else (BASE / "state")


def settings_path() -> Path:
    return state_dir() / "renew_settings.json"


def log_path() -> Path:
    return state_dir() / "token_renewal_log.jsonl"


def doubao_home_dir() -> Path:
    env = os.environ.get("DOUBAO_CHECKIN_HOME", "").strip()
    return Path(env) if env else (state_dir() / "doubao")


def doubao_config_path() -> Path:
    return doubao_home_dir() / "config.json"


def _beat_state_path() -> Path:
    return state_dir() / "doubao_beat_state.json"


def beijing_now() -> datetime:
    return datetime.now(TZ8)


def _fmt_dt(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts), TZ8).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "—"


def _jwt_exp(token: str):
    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return None
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))
        exp = data.get("exp")
        return float(exp) if exp else None
    except Exception:
        return None


def _mask_account(k: str) -> str:
    s = str(k or "")
    if s.isdigit() and len(s) >= 7:
        return s[:3] + "****" + s[-4:]
    return s[:3] + "***" if len(s) > 4 else s


def load_settings() -> dict:
    out = dict(DEFAULT_SETTINGS)
    p = settings_path()
    if p.is_file():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                out.update(d)
        except Exception:
            pass
    out["wb_auto_enabled"] = bool(out.get("wb_auto_enabled", True))
    try:
        out["wb_renew_days"] = max(3, min(15, int(out.get("wb_renew_days", 7))))
    except (TypeError, ValueError):
        out["wb_renew_days"] = 7
    try:
        out["wb_max_interval_days"] = max(3, min(30, int(out.get("wb_max_interval_days", 10))))
    except (TypeError, ValueError):
        out["wb_max_interval_days"] = 10
    out["db_beat_enabled"] = bool(out.get("db_beat_enabled", True))
    try:
        iv = int(out.get("db_beat_interval_hours", 144))
    except (TypeError, ValueError):
        iv = 144
    out["db_beat_interval_hours"] = iv if (BEAT_INTERVAL_MIN <= iv <= BEAT_INTERVAL_MAX) else 144
    return out


@contextlib.contextmanager
def _locked_file(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name != "nt":
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if os.name != "nt":
            try:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def save_settings(body: dict) -> dict:
    """跨进程加锁做 read-modify-write，避免多页面并发保存设置互相覆盖丢字段。"""
    state_dir().mkdir(parents=True, exist_ok=True)
    with _locked_file(state_dir() / _SETTINGS_LOCK_FILE):
        return _save_settings_impl(body)


def _save_settings_impl(body: dict) -> dict:
    cur = load_settings()
    body = body or {}
    if "wb_auto_enabled" in body:
        cur["wb_auto_enabled"] = bool(body.get("wb_auto_enabled"))
    if "wb_renew_days" in body:
        try:
            v = int(body.get("wb_renew_days"))
        except (TypeError, ValueError):
            raise ValueError("wb_renew_days 必须是 3–15 的整数")
        if not (3 <= v <= 15):
            raise ValueError("wb_renew_days 需在 3–15 天之间")
        cur["wb_renew_days"] = v
    if "wb_max_interval_days" in body:
        try:
            v = int(body.get("wb_max_interval_days"))
        except (TypeError, ValueError):
            raise ValueError("wb_max_interval_days 必须是 3–30 的整数")
        if not (3 <= v <= 30):
            raise ValueError("wb_max_interval_days 需在 3–30 天之间")
        cur["wb_max_interval_days"] = v
    if "db_beat_enabled" in body:
        cur["db_beat_enabled"] = bool(body.get("db_beat_enabled"))
    if "db_beat_interval_hours" in body:
        try:
            iv = int(body.get("db_beat_interval_hours"))
        except (TypeError, ValueError):
            raise ValueError(f"db_beat_interval_hours 需为 {BEAT_INTERVAL_MIN}–{BEAT_INTERVAL_MAX} 的整数小时")
        if not (BEAT_INTERVAL_MIN <= iv <= BEAT_INTERVAL_MAX):
            raise ValueError(f"db_beat_interval_hours 需为 {BEAT_INTERVAL_MIN}–{BEAT_INTERVAL_MAX} 的整数小时")
        cur["db_beat_interval_hours"] = iv
    state_dir().mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".renew-", suffix=".tmp", dir=str(state_dir()))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cur, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, str(settings_path()))
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return cur


def append_renewal_log(entry: dict) -> None:
    try:
        row = dict(entry or {})
        row.setdefault("ts", beijing_now().isoformat(timespec="seconds"))
        for k in list(row.keys()):
            if "token" in k.lower() and k not in ("token_type", "kind"):
                row.pop(k, None)
        p = log_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        raw = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
    except Exception:
        pass


def read_renewal_log(limit: int = 80) -> list[dict]:
    p = log_path()
    if not p.is_file():
        return []
    try:
        with open(p, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 131072))
            raw = fh.read()
        rows = []
        for ln in raw.decode("utf-8", "replace").splitlines():
            try:
                r = json.loads(ln)
                if isinstance(r, dict):
                    rows.append(r)
            except ValueError:
                continue
        rows.reverse()
        return rows[:max(1, min(int(limit or 80), 300))]
    except OSError:
        return []


def _wb_store_path() -> Path:
    return state_dir() / "wb_refresh_tokens.json"


def wb_token_overview() -> list[dict]:
    p = _wb_store_path()
    if not p.is_file():
        return []
    try:
        store = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(store, dict):
        return []
    now = time.time()
    out = []
    for k, ent in store.items():
        if not isinstance(ent, dict):
            continue
        rt_exp = _jwt_exp(ent.get("refresh_token"))
        at_exp = _jwt_exp(ent.get("access_token"))
        days_left = round((rt_exp - now) / 86400.0, 1) if rt_exp else None
        out.append({
            "account": _mask_account(k),
            "rt_exp": int(rt_exp) if rt_exp else None,
            "rt_exp_text": _fmt_dt(rt_exp) if rt_exp else "未知",
            "days_left": days_left,
            "at_exp_text": _fmt_dt(at_exp) if at_exp else "未知",
            "updated": str(ent.get("updated") or "—"),
        })
    return out


def doubao_cookie_overview() -> list[dict]:
    p = doubao_config_path()
    if not p.is_file():
        return []
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    now_ms = int(time.time() * 1000)
    out = []
    for a in cfg.get("accounts") or []:
        if not isinstance(a, dict):
            continue
        exp_ms = a.get("cookie_expires_at")
        days_left = round((exp_ms - now_ms) / 86400000.0, 1) if exp_ms else None
        last_state = a.get("last_state") or ""
        out.append({
            "name": str(a.get("name") or ""),
            "enabled": a.get("enabled") is not False,
            "cookie_updated_at": str(a.get("cookie_updated_at") or a.get("added_at") or "—"),
            "cookie_expires_at": exp_ms,
            "expires_text": datetime.fromtimestamp(exp_ms / 1000, TZ8).strftime("%Y-%m-%d %H:%M") if exp_ms else "",
            "days_left": days_left,
            "last_state": last_state,
            "last_verified_at": str(a.get("last_verified_at") or ""),
            "expired": last_state == "auth_expired",
            "last_beat_at": str(a.get("last_beat_at") or ""),
            "last_beat_ok": a.get("last_beat_ok"),
            "last_beat_ok_at": str(a.get("last_beat_ok_at") or ""),
            "last_beat_msg": str(a.get("last_beat_msg") or ""),
            "beat_fail_streak": int(a.get("beat_fail_streak") or 0),
        })
    return out


def summary() -> dict:
    s = load_settings()
    wbs = wb_token_overview()
    min_days = min((x["days_left"] for x in wbs if x.get("days_left") is not None), default=None)
    bstate = _load_beat_state()
    cd_until = float(bstate.get("backoff_until") or 0)
    cd_active = cd_until > time.time()
    return {
        "ok": True,
        "settings": s,
        "wb_tokens": wbs,
        "doubao_cookies": doubao_cookie_overview(),
        "min_wb_days_left": min_days,
        "beat_cooldown_until": int(cd_until) if cd_active else None,
        "beat_cooldown_text": _fmt_dt(cd_until) if cd_active else "",
        "logs": read_renewal_log(80),
    }


def run_wb_renewal(force: bool = False, source: str = "auto") -> dict:
    """执行一次 WB Token 自动续期检查（串行、持令牌池锁、原子保存；每个账号最多一次刷新尝试）。"""
    s = load_settings()
    if not force and not s["wb_auto_enabled"]:
        return {"ok": True, "executed": False, "renewed": 0, "checked": 0, "message": "WorkBuddy 自动续期当前处于关闭状态，未执行检查", "results": []}
    try:
        import workbuddy_daily as wb
    except Exception as exc:
        return {"ok": False, "executed": False, "renewed": 0, "message": "加载 WB 核心模块失败：" + str(exc)[:80], "results": []}

    renew_days = s["wb_renew_days"]
    max_days = s["wb_max_interval_days"]
    now = time.time()
    results = []
    renewed = 0
    checked = 0

    with wb._token_store_lock():
        try:
            store = wb._load_refresh_store()
        except Exception as exc:
            return {"ok": False, "executed": False, "renewed": 0, "message": "读取令牌池失败：" + str(exc)[:80], "results": []}
        if not isinstance(store, dict) or not store:
            return {"ok": True, "executed": False, "renewed": 0, "checked": 0, "message": "令牌池为空，无需续期", "results": []}

        for user, ent in list(store.items()):
            if not isinstance(ent, dict):
                continue
            rt = ent.get("refresh_token") or ""
            at = ent.get("access_token") or ""
            acct_label = _mask_account(user)
            rt_exp = _jwt_exp(rt)
            days_left = (rt_exp - now) / 86400.0 if rt_exp else None
            try:
                last_ts = time.mktime(time.strptime(str(ent.get("updated") or ""), "%Y-%m-%d %H:%M"))
                days_since = (now - last_ts) / 86400.0
            except Exception:
                days_since = max_days + 1  # 无有效更新时间时视为需要刷新

            reason = ""
            if force:
                reason = "手动触发续期"
            elif not rt:
                continue
            elif days_left is not None and days_left <= renew_days:
                reason = f"RT 剩余 {days_left:.1f} 天 ≤ 阈值 {renew_days} 天"
            elif days_since >= max_days:
                reason = f"距上次轮换已满 {days_since:.1f} 天（≥ {max_days} 天定期轮换）"

            if not reason:
                continue
            if not rt:
                results.append({"account": acct_label, "ok": False, "reason": reason, "msg": "只有 AT 没有 RT，需重新扫码"})
                append_renewal_log({"platform": "wb", "account": acct_label, "kind": source, "ok": False, "reason": reason, "msg": "缺少 RT"})
                continue

            checked += 1
            new_at, nrt = None, ""
            try:
                new_at, nrt = wb.refresh_one(rt, at)
            except Exception as exc:
                nrt = str(exc)[:100]
            if new_at:
                store[user] = {**ent, "refresh_token": nrt or rt, "access_token": new_at,
                               "updated": time.strftime("%Y-%m-%d %H:%M")}
                wb._save_refresh_store(store)
                try:
                    wb._rebuild_token_file(store)
                except Exception:
                    pass
                renewed += 1
                new_exp = _jwt_exp(nrt or rt)
                exp_txt = _fmt_dt(new_exp) if new_exp else "已更新"
                msg = f"续期成功，新 RT 有效期至 {exp_txt}"
                results.append({"account": acct_label, "ok": True, "reason": reason, "msg": msg, "days_left_after": round((new_exp - time.time()) / 86400.0, 1) if new_exp else None})
                append_renewal_log({"platform": "wb", "account": acct_label, "kind": source, "ok": True, "reason": reason, "msg": msg, "exp_text": exp_txt})
            else:
                msg = str(nrt or "刷新接口未返回新令牌")[:100]
                results.append({"account": acct_label, "ok": False, "reason": reason, "msg": "续期失败：" + msg})
                append_renewal_log({"platform": "wb", "account": acct_label, "kind": source, "ok": False, "reason": reason, "msg": "续期失败：" + msg})
            time.sleep(1.5)

    if not results:
        min_d = min((x["days_left"] for x in wb_token_overview() if x.get("days_left") is not None), default=None)
        txt = (f"已完成检查：当前所有 Token 剩余充足（最短剩余 {min_d:.1f} 天 > 阈值 {renew_days} 天），本次无需轮换"
               if min_d is not None else "已完成检查：当前 Token 无需轮换")
        return {"ok": True, "executed": True, "renewed": 0, "checked": 0, "message": txt, "results": []}
    ok_cnt = sum(1 for r in results if r.get("ok"))
    fail_cnt = len(results) - ok_cnt
    msg = f"本次检查 {len(results)} 个账号：成功续期 {ok_cnt} 个" + (f"，失败 {fail_cnt} 个（详见续期流水，未重复重试）" if fail_cnt else "")
    return {"ok": fail_cnt == 0, "executed": True, "renewed": renewed, "checked": checked, "message": msg, "results": results}


# ==========================================================================
# 豆包会话心跳（security_token_beat）：官方 CLI 同源 passport 保活，不发积分写请求
# ==========================================================================

_BEAT_THREAD_LOCK = threading.Lock()


def _beat_device_params(account: dict) -> dict:
    seed_src = str((account or {}).get("account_key") or (account or {}).get("seed") or (account or {}).get("name") or "anon")
    did = "19" + "".join(str(b % 10) for b in hashlib.sha256(("doubao-client:" + seed_src).encode()).digest()[:14])
    iid = "".join(str(b % 10) for b in hashlib.sha256(("iid:" + seed_src).encode()).digest()[:10])
    return {
        "aid": "582478",
        "device_id": did,
        "iid": iid,
        "version_code": "2.39.2",
        "device_platform": "web",
        "account_sdk_source": "web",
        "sdk_version": "2.2.11-doubao.0",
        "os_type": "windows",
        "terminal_type": "pc",
    }


def _cookie_map(cookie: str) -> dict:
    out = {}
    for part in str(cookie or "").split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            if k:
                out[k] = v
    return out


def _post_beat_raw(url: str, body: bytes, headers: dict, timeout: float):
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            return int(status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:
            raw = ""
        return int(exc.code or 0), raw


def doubao_security_token_beat(cookie: str, account: dict | None = None, timeout: float = 15.0) -> dict:
    """发一次 passport 会话心跳（纯会话保活，0 积分写副作用）。

    返回 {"ok", "kind", "message", "http_status"}：
      kind ∈ ok / rate_limited / beat_rejected / http_error / transport_error / bad_response。
    异常信息只回传类型名，绝不拼接可能含敏感串的异常原文。
    """
    cookie = str(cookie or "").strip()
    if not cookie:
        return {"ok": False, "kind": "bad_request", "message": "Cookie 为空", "http_status": 0}
    params = _beat_device_params(account or {})
    url = BEAT_URL + "?" + urllib.parse.urlencode(params)
    csrf = _cookie_map(cookie).get("passport_csrf_token", "")
    headers = {
        "cookie": cookie,
        "user-agent": BEAT_UA,
        "x-tt-passport-csrf-token": csrf,
        "content-type": "application/json",
        "accept": "application/json",
    }
    try:
        status, text = _post_beat_raw(url, b"{}", headers, timeout)
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
        return {"ok": False, "kind": "transport_error", "message": "网络异常（" + type(exc).__name__ + "）", "http_status": 0}
    except Exception as exc:  # 兜底，不外抛、不泄漏异常原文
        return {"ok": False, "kind": "transport_error", "message": "请求异常（" + type(exc).__name__ + "）", "http_status": 0}

    if status == 429:
        return {"ok": False, "kind": "rate_limited", "message": "HTTP 429 请求过于频繁", "http_status": status}
    if status != 200:
        return {"ok": False, "kind": "http_error", "message": f"HTTP {status}", "http_status": status}
    try:
        j = json.loads(text)
    except ValueError:
        return {"ok": False, "kind": "bad_response", "message": "响应非 JSON", "http_status": status}
    if not isinstance(j, dict):
        return {"ok": False, "kind": "bad_response", "message": "响应结构异常", "http_status": status}

    msg = str(j.get("message") or j.get("msg") or "")
    if msg == "success":
        return {"ok": True, "kind": "ok", "message": "success", "http_status": status}
    code_vals = [j.get(k) for k in ("code", "error_code", "status_code")]
    codes = set()
    for c in code_vals:
        try:
            codes.add(int(c))
        except (TypeError, ValueError):
            pass
    low = msg.lower()
    if codes.intersection(_RATE_LIMIT_BIZ_CODES) or "频繁" in msg or "rate" in low or "too many" in low:
        return {"ok": False, "kind": "rate_limited", "message": "限流提示：" + (msg[:30] or "rate limit"), "http_status": status}
    return {"ok": False, "kind": "beat_rejected", "message": "服务端返回 " + (msg[:40] if msg else "非 success"), "http_status": status}


@contextlib.contextmanager
def _beat_run_lock():
    """跨线程+跨进程互斥（非阻塞）：同一时间只允许一轮心跳在跑，杜绝手动+定时叠加连发。"""
    if not _BEAT_THREAD_LOCK.acquire(blocking=False):
        yield False
        return
    fd = None
    locked = False
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        fd = os.open(str(state_dir() / "doubao_beat.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        if os.name != "nt":
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                locked = False
        else:
            locked = True
        yield locked
    finally:
        if fd is not None:
            if locked and os.name != "nt":
                try:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)
        _BEAT_THREAD_LOCK.release()


@contextlib.contextmanager
def _doubao_config_lock():
    home = doubao_home_dir()
    home.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(home / "config.json.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name != "nt":
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if os.name != "nt":
            try:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _read_doubao_config() -> dict:
    p = doubao_config_path()
    if not p.is_file():
        return {"accounts": [], "settings": {}}
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"accounts": [], "settings": {}}
    if not isinstance(cfg, dict):
        return {"accounts": [], "settings": {}}
    cfg.setdefault("accounts", [])
    cfg.setdefault("settings", {})
    return cfg


def _update_doubao_config(mutator) -> None:
    """跨进程锁内重读 -> mutator -> 原子写回（与 doubao_core / doubao_bridge 同一把 config.json.lock）。"""
    with _doubao_config_lock():
        cfg = _read_doubao_config()
        if mutator(cfg) is False:
            return
        home = doubao_home_dir()
        home.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".beat-cfg-", suffix=".tmp", dir=str(home))
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, str(doubao_config_path()))
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass


def _load_beat_state() -> dict:
    p = _beat_state_path()
    if not p.is_file():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_beat_state(bstate: dict) -> None:
    p = _beat_state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    now_ts = time.time()
    ats = bstate.get("alert_ts")
    if isinstance(ats, dict):
        bstate["alert_ts"] = {k: v for k, v in ats.items() if now_ts - float(v or 0) < 48 * 3600}
    fd, tmp_name = tempfile.mkstemp(prefix=".beat-state-", suffix=".tmp", dir=str(p.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(bstate, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, str(p))
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _serverchan_raw(key: str, title: str, desp: str) -> None:
    data = urllib.parse.urlencode({"title": title[:32], "desp": desp}).encode("utf-8")
    req = urllib.request.Request(f"https://sctapi.ftqq.com/{key}.send", data=data)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=10) as resp:
        resp.read()


def _push_wechat(cfg: dict, title: str, desp: str) -> bool:
    settings = (cfg or {}).get("settings") or {}
    key = str(settings.get("serverchan_key") or os.environ.get("SERVERCHAN_SENDKEY") or "").strip()
    if not key:
        return False
    try:
        _serverchan_raw(key, title, desp)
        return True
    except Exception:
        return False


def _should_alert(bstate: dict, key: str, min_interval: float, now_ts: float) -> bool:
    m = bstate.setdefault("alert_ts", {})
    last = float(m.get(key) or 0)
    if last and now_ts - last < min_interval:
        return False
    m[key] = now_ts
    return True


def _iso_to_ts(val) -> float:
    s = str(val or "").strip()
    if not s:
        return 0.0
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ8)
        return dt.timestamp()
    except Exception:
        return 0.0


def _select_beat_candidates(cfg: dict, bstate: dict, force: bool, interval_hours: int, now_ts: float):
    """纯内存筛选本轮待心跳账号与跳过原因（0 网络、0 锁）。
    返回 (to_send, skips_dict, early_response_or_None)。"""
    interval_sec = interval_hours * 3600
    backoff_until = float(bstate.get("backoff_until") or 0)
    if backoff_until > now_ts:
        msg = f"限流保护冷却中（至 {_fmt_dt(backoff_until)}），为防止触发风控本次未发送任何心跳"
        return [], {}, {"ok": True, "executed": False, "cooldown": True, "cooldown_until": int(backoff_until),
                        "attempted": 0, "succeeded": 0, "message": msg, "results": []}

    accounts = [a for a in (cfg.get("accounts") or []) if isinstance(a, dict)]
    if not accounts:
        return [], {}, {"ok": True, "executed": False, "attempted": 0, "succeeded": 0,
                        "message": "尚未配置豆包账号，无需心跳", "results": []}

    to_send = []
    skip_disabled = skip_auth = skip_recent = skip_fresh = skip_backoff = 0
    for idx, a in enumerate(accounts):
        if a.get("enabled") is False:
            skip_disabled += 1
            continue
        if (a.get("last_state") or "") == "auth_expired":
            skip_auth += 1
            continue
        if not str(a.get("cookie") or "").strip():
            skip_auth += 1
            continue
        last_attempt_ts = _iso_to_ts(a.get("last_beat_at"))
        # 硬闸：任何模式（含手动连点/重启）下单号 10 分钟内绝不发第二次
        if last_attempt_ts and now_ts - last_attempt_ts < MIN_BEAT_GAP_SECONDS:
            skip_recent += 1
            continue
        if not force:
            last_ok_ts = _iso_to_ts(a.get("last_beat_ok_at")) or (last_attempt_ts if a.get("last_beat_ok") else 0.0)
            if last_ok_ts and now_ts - last_ok_ts < interval_sec:
                skip_fresh += 1
                continue
            next_allowed_ts = _iso_to_ts(a.get("beat_next_allowed_at"))
            if next_allowed_ts and now_ts < next_allowed_ts:
                skip_backoff += 1
                continue
        to_send.append((idx, a))

    if not to_send:
        parts = []
        if skip_recent:
            parts.append(f"{skip_recent} 个号在 10 分钟最小间隔内刚发过，防频繁跳过")
        if skip_fresh:
            parts.append(f"{skip_fresh} 个号在 {interval_hours} 小时间隔内已成功保活，不重复发送")
        if skip_backoff:
            parts.append(f"{skip_backoff} 个号处于退避期")
        if skip_auth:
            parts.append(f"{skip_auth} 个登录失效或缺 Cookie 号已跳过")
        if skip_disabled:
            parts.append(f"{skip_disabled} 个停用号已跳过")
        early = {"ok": True, "executed": False, "attempted": 0, "succeeded": 0,
                 "skipped_fresh": skip_fresh + skip_recent, "skipped_auth": skip_auth, "skipped_disabled": skip_disabled,
                 "message": "本轮无需心跳：" + ("；".join(parts) if parts else "无可心跳账号"), "results": []}
        return [], {}, early

    skips = {"skip_recent": skip_recent, "skip_fresh": skip_fresh, "skip_backoff": skip_backoff,
             "skip_auth": skip_auth, "skip_disabled": skip_disabled}
    return to_send, skips, None


def run_doubao_heartbeat(force: bool = False, source: str = "auto", jitter_max: float = 0.0,
                        inter_gap=None, sleep_fn=None, rng=None, timeout: float = 15.0,
                        beat_fn=None) -> dict:
    """执行一轮豆包会话心跳保活（严格防频繁、防并发、防静默失效）。

    时序设计：
      1) 锁外毫秒级预筛：没到点的 4h 本地检查直接退出，不睡觉也不占锁；
      2) 自动随机抖动在锁外睡：手动点按钮不会被自动任务的抖动阻塞；
      3) 拿非阻塞互斥锁后重读最新配置/设置复筛：抖动期间若手动已心跳，自动轮自动跳过不重复发。
    """
    s = load_settings()
    if not force and not s["db_beat_enabled"]:
        return {"ok": True, "executed": False, "attempted": 0, "succeeded": 0,
                "message": "豆包自动心跳保活当前已关闭，未执行", "results": []}

    sleep_fn = sleep_fn or time.sleep
    rng = rng or random
    beat_fn = beat_fn or doubao_security_token_beat
    is_auto = (source != "manual")
    if inter_gap is None:
        inter_gap = (20.0, 60.0) if is_auto else (5.0, 12.0)
    interval_hours = int(s["db_beat_interval_hours"])

    # 1) 锁外预筛（0 锁、0 外网）：无号到期直接返回
    _, _, early0 = _select_beat_candidates(_read_doubao_config(), _load_beat_state(), force, interval_hours, time.time())
    if early0 is not None:
        return early0

    # 2) 自动随机抖动在锁外执行：不占用互斥锁，手动点击随时可跑
    if jitter_max and jitter_max > 0 and is_auto:
        sleep_fn(rng.uniform(0, float(jitter_max)))

    # 3) 拿锁后复筛最新状态（含设置开关与间隔可能在抖动期间被改过）
    with _beat_run_lock() as got_lock:
        if not got_lock:
            return {"ok": True, "executed": False, "busy": True, "attempted": 0, "succeeded": 0,
                    "message": "另一轮豆包心跳正在发送中，本次未重复发送（防并发保护）", "results": []}

        s = load_settings()
        if not force and not s["db_beat_enabled"]:
            return {"ok": True, "executed": False, "attempted": 0, "succeeded": 0,
                    "message": "自动心跳开关刚被关闭，本轮未发送", "results": []}
        interval_hours = int(s["db_beat_interval_hours"])
        bstate = _load_beat_state()
        cfg = _read_doubao_config()
        to_send, skips, early = _select_beat_candidates(cfg, bstate, force, interval_hours, time.time())
        if early is not None:
            return early
        skip_recent = skips["skip_recent"]
        skip_fresh = skips["skip_fresh"]
        skip_backoff = skips["skip_backoff"]
        skip_auth = skips["skip_auth"]
        skip_disabled = skips["skip_disabled"]

        results = []
        updates = {}  # key_tuple -> fields dict
        rate_limited_hit = None
        bstate_dirty = False

        for i, (idx, a) in enumerate(to_send):
            if i > 0:
                lo, hi = float(inter_gap[0]), float(inter_gap[1])
                gap = rng.uniform(min(lo, hi), max(lo, hi)) if hi > 0 else 0.0
                if gap > 0:
                    sleep_fn(gap)
            name = str(a.get("name") or f"账号{idx + 1}")
            ktuple = (name, str(a.get("account_key") or a.get("seed") or ""))
            try:
                r = beat_fn(a.get("cookie", ""), a, timeout)
            except Exception as exc:
                r = {"ok": False, "kind": "transport_error", "message": "调用异常（" + type(exc).__name__ + "）", "http_status": 0}
            if not isinstance(r, dict):
                r = {"ok": False, "kind": "bad_response", "message": "心跳返回格式异常", "http_status": 0}
            ok = bool(r.get("ok"))
            kind = str(r.get("kind") or ("ok" if ok else "beat_rejected"))
            msg_txt = str(r.get("message") or ("success" if ok else "失败"))[:60]
            ts_iso = beijing_now().isoformat(timespec="seconds")
            now_round = time.time()

            prev_streak = int(a.get("beat_fail_streak") or 0)
            fields = {
                "last_beat_at": ts_iso,
                "last_beat_ok": ok,
                "last_beat_msg": msg_txt,
            }
            if ok:
                fields["last_beat_ok_at"] = ts_iso
                fields["beat_fail_streak"] = 0
                fields["beat_next_allowed_at"] = ""
            else:
                fields["beat_fail_streak"] = prev_streak + 1

            results.append({"name": name, "ok": ok, "kind": kind, "msg": msg_txt, "http_status": r.get("http_status", 0)})

            if kind == "rate_limited":
                bstate["backoff_until"] = now_round + RATE_LIMIT_COOLDOWN_SECONDS
                bstate_dirty = True
                fields["beat_next_allowed_at"] = datetime.fromtimestamp(now_round + RATE_LIMIT_COOLDOWN_SECONDS, TZ8).isoformat(timespec="seconds")
                updates[ktuple] = fields
                rate_limited_hit = name
                if _should_alert(bstate, "rate_limit", RATE_LIMIT_COOLDOWN_SECONDS, now_round):
                    bstate_dirty = True
                    _push_wechat(
                        cfg,
                        "豆包心跳触发限流保护",
                        f"账号「{name}」心跳返回限流信号（{msg_txt}）。\n\n"
                        f"已立即停发本轮剩余账号，并全局退避 24 小时不再发自动心跳（至 {_fmt_dt(bstate['backoff_until'])}）。\n"
                        "这是防封护栏自动动作，无需反复点击重试。",
                    )
                break  # 立即停本轮后续账号，绝不继续打

            if kind == "beat_rejected":
                next_allowed = now_round + REJECT_BACKOFF_SECONDS
                fields["beat_next_allowed_at"] = datetime.fromtimestamp(next_allowed, TZ8).isoformat(timespec="seconds")
                if _should_alert(bstate, "rej:" + name, REJECT_BACKOFF_SECONDS, now_round):
                    bstate_dirty = True
                    _push_wechat(
                        cfg,
                        "豆包心跳未通过提醒",
                        f"账号「{name}」心跳被服务端拒绝（{msg_txt}）。\n\n"
                        "这常见于登录态已失效，也可能是上游临时拒绝。自动心跳已对该号退避 12 小时，不会反复空打。\n"
                        "请到 AI 签到台对该号做一次「刷新积分与状态（只读）」核实；若提示登录失效（710012001），扫码或短信重登即可。",
                    )
            updates[ktuple] = fields

        # 整轮网络/HTTP 全挂（非鉴权拒绝）连续轮次统计：防手机断网导致静默失效（IHUI 6 天无人知教训）
        attempted = len(results)
        transport_fails = sum(1 for r in results if r["kind"] in ("transport_error", "http_error"))
        if attempted > 0 and transport_fails == attempted and rate_limited_hit is None:
            bstate["transport_fail_rounds"] = int(bstate.get("transport_fail_rounds") or 0) + 1
        else:
            bstate["transport_fail_rounds"] = 0
        bstate_dirty = True
        now_for_alert = time.time()
        if int(bstate.get("transport_fail_rounds") or 0) >= 3:
            if _should_alert(bstate, "transport", ALERT_DEDUP_TRANSPORT_SECONDS, now_for_alert):
                _push_wechat(
                    cfg,
                    "豆包心跳连续失败告警",
                    f"豆包会话心跳已连续 {bstate['transport_fail_rounds']} 轮全部网络/HTTP 失败。\n\n"
                    "这不是账号失效判定，多为手机网络/DNS/出口连通性问题；但持续不通会导致会话无法保活。\n"
                    "请检查 vivo 网络后，在签到台手动点一次「立即心跳保活」验证。恢复成功后连续计数自动清零。",
                )

        # 一把 config 锁内原子合并写回，绝不覆盖并发改备注/开关/签到回写
        def _apply(cfg_to_upd):
            changed = False
            for item in cfg_to_upd.get("accounts") or []:
                if not isinstance(item, dict):
                    continue
                ktuple = (str(item.get("name") or ""), str(item.get("account_key") or item.get("seed") or ""))
                if ktuple in updates:
                    item.update(updates[ktuple])
                    changed = True
            return changed

        _update_doubao_config(_apply)
        if bstate_dirty:
            _save_beat_state(bstate)

        ok_cnt = sum(1 for r in results if r["ok"])
        all_ok = (attempted > 0 and ok_cnt == attempted)
        kind_label = "beat_manual" if source == "manual" else "beat_auto"
        log_msg = f"官方会话心跳 {ok_cnt}/{attempted} 成功（间隔 {interval_hours}h）"
        if rate_limited_hit:
            log_msg = f"心跳 {ok_cnt}/{attempted} 成功：{rate_limited_hit} 触发限流，已停本轮并全局冷却 24h"
        append_renewal_log({
            "platform": "doubao",
            "account": f"{attempted} 个心跳账号",
            "kind": kind_label,
            "ok": all_ok,
            "msg": log_msg,
        })

        summary_parts = [f"本轮实际发送 {attempted} 个：成功 {ok_cnt} 个"]
        if rate_limited_hit:
            summary_parts.append(f"触发限流已停本轮并冷却 24h 至 {_fmt_dt(bstate.get('backoff_until'))}")
        other_fail = sum(1 for r in results if not r["ok"] and r["kind"] != "rate_limited")
        if other_fail:
            summary_parts.append(f"{other_fail} 个未通过（不立即重试，顺延下轮检查）")
        skip_total = skip_recent + skip_fresh + skip_auth + skip_disabled + skip_backoff
        if skip_total:
            summary_parts.append(f"{skip_total} 个按护栏跳过（间隔内已续 {skip_recent + skip_fresh} / 退避 {skip_backoff} / 失效或停用 {skip_auth + skip_disabled}）")
        return {
            "ok": all_ok,
            "executed": True,
            "attempted": attempted,
            "succeeded": ok_cnt,
            "skipped_fresh": skip_recent + skip_fresh,
            "skipped_auth": skip_auth + skip_disabled,
            "message": "；".join(summary_parts),
            "results": results,
        }


def main() -> int:
    os.environ.setdefault("PYTHONUTF8", "1")
    args = sys.argv[1:]
    if "--run-check" in args:
        res = run_wb_renewal(force=False, source="auto")
        print(json.dumps({k: res.get(k) for k in ("ok", "executed", "renewed", "checked", "message")}, ensure_ascii=False), flush=True)
        return 0 if res.get("ok") else 1
    if "--run-beat" in args or "--run-beat-now" in args:
        manual_now = "--run-beat-now" in args
        res = run_doubao_heartbeat(
            force=manual_now,
            source="manual" if manual_now else "auto",
            jitter_max=0.0 if manual_now else 600.0,
        )
        for r in res.get("results") or []:
            print(f"  [{'OK' if r.get('ok') else 'FAIL'}] {r.get('name')}: {r.get('msg')}", flush=True)
        print("豆包心跳结果：" + str(res.get("message") or ""), flush=True)
        return 0 if res.get("ok") else 1
    print("用法: python token_renewal.py --run-check | --run-beat | --run-beat-now", flush=True)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

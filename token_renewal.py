#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 签到台 · Token / Cookie 自动续期与续期流水（安全封装，不打印任何 token 明文）。

- WorkBuddy：RT 剩余有效期 ≤ 阈值（默认 7 天）自动续期，并保留「满 N 天（默认 10 天）定期轮换」保底防吊销；
  严格复用 workbuddy_daily 的官方 refresh_one 与令牌池锁，一次一个串行刷新，失败当天本轮不重试。
- 豆包 Cookie：记录上游滑动续期时间与（若有）过期时间，提供保活状态展示与到期提醒。
- 所有续期事件写入 state/token_renewal_log.jsonl（0600，仅摘要，绝不含 token 值）。
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ8 = timezone(timedelta(hours=8))
BASE = Path(__file__).resolve().parent

DEFAULT_SETTINGS = {
    "wb_auto_enabled": True,
    "wb_renew_days": 7,
    "wb_max_interval_days": 10,
}

_SETTINGS_LOCK_FILE = "renew_settings.lock"


def state_dir() -> Path:
    env = os.environ.get("WORKBUDDY_STATE_DIR", "").strip()
    return Path(env) if env else (BASE / "state")


def settings_path() -> Path:
    return state_dir() / "renew_settings.json"


def log_path() -> Path:
    return state_dir() / "token_renewal_log.jsonl"


def doubao_config_path() -> Path:
    return state_dir() / "doubao" / "config.json"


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
    return out


def save_settings(body: dict) -> dict:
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
        })
    return out


def summary() -> dict:
    s = load_settings()
    wbs = wb_token_overview()
    min_days = min((x["days_left"] for x in wbs if x.get("days_left") is not None), default=None)
    return {
        "ok": True,
        "settings": s,
        "wb_tokens": wbs,
        "doubao_cookies": doubao_cookie_overview(),
        "min_wb_days_left": min_days,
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


def main() -> int:
    os.environ.setdefault("PYTHONUTF8", "1")
    args = sys.argv[1:]
    if "--run-check" in args:
        res = run_wb_renewal(force=False, source="auto")
        print(json.dumps({k: res.get(k) for k in ("ok", "executed", "renewed", "checked", "message")}, ensure_ascii=False), flush=True)
        return 0 if res.get("ok") else 1
    print("用法: python token_renewal.py --run-check", flush=True)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

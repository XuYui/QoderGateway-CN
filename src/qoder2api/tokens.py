"""
Token 刷新与限额查询（openapi.qoder.sh）

- 刷新：POST /api/v1/deviceToken/refresh（drt-）或 /api/v1/jobToken/refresh（jrt-）
- 限额：GET /api/v2/quota/usage
- 后台定时刷新线程：每 6 小时刷新一次全部 enabled 账号的 token
"""
from __future__ import annotations

import asyncio
import base64
import os
import threading
import time
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .auth import exchange_job_token, new_machine
from .database import get_db

OPENAPI = "https://gateway.qoder.com.cn"
UA = "qoder/1.1.16"
REFRESH_INTERVAL = 6 * 3600  # 6 小时


def _headers() -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": UA,
    }


def _pat_key() -> bytes:
    raw = os.getenv("QODER_PAT_KEY", "").strip()
    if not raw:
        raise RuntimeError("QODER_PAT_KEY 未配置，无法加解密 PAT")
    key = base64.b64decode(raw)
    if len(key) != 32:
        raise RuntimeError("QODER_PAT_KEY 必须是 32 字节的 base64")
    return key


def encrypt_pat(pat: str) -> str:
    nonce = os.urandom(12)
    blob = AESGCM(_pat_key()).encrypt(nonce, pat.encode(), None)
    return base64.b64encode(nonce + blob).decode()


def decrypt_pat(blob: str) -> str:
    raw = base64.b64decode(blob)
    return AESGCM(_pat_key()).decrypt(raw[:12], raw[12:], None).decode()


async def renew_with_pat(uid: str) -> dict[str, Any]:
    """用存下来的 PAT 重新换 jobToken。refresh_token 失效时走这条路。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT uid, name, pat, machine_id FROM accounts WHERE uid = ?", (uid,)
        ).fetchone()
    if not row:
        return {"ok": False, "uid": uid, "error": "账号不存在"}
    if not row["pat"]:
        return {"ok": False, "uid": uid, "error": "未保存 PAT，需重新导入"}
    try:
        pat = decrypt_pat(row["pat"])
    except Exception as e:
        return {"ok": False, "uid": uid, "error": f"PAT 解密失败: {e}"}

    _, machine_token, machine_type = new_machine()
    try:
        data = await exchange_job_token(pat, row["machine_id"], machine_token, machine_type)
    except Exception as e:
        return {"ok": False, "uid": uid, "error": str(e)}

    new_tok = str(data.get("securityOauthToken") or "").strip()
    new_rt = str(data.get("refreshToken") or "").strip()
    if not new_tok:
        return {"ok": False, "uid": uid, "error": "响应缺少 securityOauthToken"}

    with get_db() as conn:
        conn.execute(
            "UPDATE accounts SET security_oauth_token = ?, refresh_token = ?, "
            "last_status = 'ok', last_error = NULL WHERE uid = ?",
            (new_tok, new_rt, uid),
        )
    return {"ok": True, "uid": uid, "name": row["name"]}


def refresh_one_account(uid: str) -> dict[str, Any]:
    """用 refresh_token 刷新单个账号的 dt-/drt-，并回写数据库。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT uid, name, refresh_token FROM accounts WHERE uid = ?", (uid,)
        ).fetchone()
    if not row:
        return {"ok": False, "uid": uid, "error": "账号不存在"}
    rt = (row["refresh_token"] or "").strip()
    if not rt:
        return {"ok": False, "uid": uid, "error": "无 refresh_token"}

    # drt- → deviceToken/refresh；jrt- → jobToken/refresh
    if rt.startswith("jrt-"):
        url = f"{OPENAPI}/api/v1/jobToken/refresh"
        token_key = "token"
    else:
        url = f"{OPENAPI}/api/v1/deviceToken/refresh"
        token_key = "device_token"

    try:
        r = httpx.post(url, json={"refresh_token": rt}, headers=_headers(), timeout=25)
    except httpx.HTTPError as e:
        return {"ok": False, "uid": uid, "error": f"网络错误: {e}"}

    if r.status_code != 200:
        return {"ok": False, "uid": uid, "error": f"HTTP {r.status_code}: {r.text[:160]}"}

    d = r.json()
    new_tok = str(d.get(token_key) or d.get("token") or "").strip()
    new_rt = str(d.get("refresh_token") or "").strip()
    if not new_tok:
        return {"ok": False, "uid": uid, "error": "响应缺少 token"}
    expires_at = d.get("expires_at") or ""

    with get_db() as conn:
        conn.execute(
            "UPDATE accounts SET security_oauth_token = ?, refresh_token = ?, "
            "token_expires_at = ?, last_status = 'ok', last_error = NULL WHERE uid = ?",
            (new_tok, new_rt, expires_at, uid),
        )
    return {"ok": True, "uid": uid, "name": row["name"], "expires_at": expires_at}


def refresh_all_account_tokens() -> dict[str, Any]:
    """刷新所有 enabled 且有 refresh_token 的账号。"""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT uid FROM accounts WHERE enabled = 1 AND refresh_token IS NOT NULL AND refresh_token != ''"
        ).fetchall()
    results = [refresh_one_account(r["uid"]) for r in rows]
    ok = sum(1 for x in results if x.get("ok"))
    return {
        "ok": ok,
        "failed": len(results) - ok,
        "total": len(results),
        "results": results,
    }


def get_account_quota(uid: str) -> dict[str, Any]:
    """查询单个账号限额（GET /api/v2/quota/usage）。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT uid, name, security_oauth_token FROM accounts WHERE uid = ?", (uid,)
        ).fetchone()
    if not row:
        return {"ok": False, "uid": uid, "error": "账号不存在"}
    tok = row["security_oauth_token"] or ""
    if not tok:
        return {"ok": False, "uid": uid, "error": "无 token"}
    try:
        r = httpx.get(
            f"{OPENAPI}/api/v2/quota/usage",
            headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"},
            timeout=20,
        )
    except httpx.HTTPError as e:
        return {"ok": False, "uid": uid, "error": f"网络错误: {e}"}
    if r.status_code != 200:
        return {"ok": False, "uid": uid, "error": f"HTTP {r.status_code}: {r.text[:160]}"}
    return {"ok": True, "uid": uid, "name": row["name"], "quota": r.json()}


def get_all_accounts_quota() -> dict[str, Any]:
    """查询所有 enabled 账号的限额。"""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT uid, name FROM accounts WHERE enabled = 1 AND security_oauth_token IS NOT NULL AND security_oauth_token != ''"
        ).fetchall()
    quotas = [get_account_quota(r["uid"]) for r in rows]
    return {"total": len(quotas), "quotas": quotas}


# ---------------------------------------------------------------------------
# 后台定时刷新
# ---------------------------------------------------------------------------
_refresh_thread: threading.Thread | None = None
_refresh_lock = threading.Lock()


def _enabled_uids() -> list[str]:
    with get_db() as conn:
        return [r["uid"] for r in conn.execute("SELECT uid FROM accounts WHERE enabled = 1").fetchall()]


def _refresh_loop() -> None:
    while True:
        time.sleep(REFRESH_INTERVAL)
        try:
            ok_uids = {r["uid"] for r in refresh_all_account_tokens()["results"] if r.get("ok")}
        except Exception:
            ok_uids = set()
        for uid in _enabled_uids():
            if uid in ok_uids:
                continue
            try:
                asyncio.run(renew_with_pat(uid))
            except Exception:
                pass


def start_refresh_loop() -> None:
    """启动后台定时刷新线程（幂等）。"""
    global _refresh_thread
    with _refresh_lock:
        if _refresh_thread is None or not _refresh_thread.is_alive():
            _refresh_thread = threading.Thread(target=_refresh_loop, daemon=True)
            _refresh_thread.start()

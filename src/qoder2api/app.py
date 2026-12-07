import argparse
import collections
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Header, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from .auth import SessionContext, create_session, load_local_session
from .bridge import (
    RequestRejected,
    complete_openai_response,
    stream_openai_response,
    UpstreamRateLimited,
)
from .config import load_config, save_config
from .database import get_db
from .env import env_bool
from .models import FALLBACK_CATALOG, get_model_catalog
from .accounts import (
    db_load_accounts,
    db_get_settings,
    db_set_settings,
    import_current_auth,
    get_active_session,
    rotate_next_account,
    batch_import_accounts,
)
from .registrar import get_registrar_status, start_registration, stop_registration
from .usage import get_prices, save_prices, usage_summary
from .tokens import (
    refresh_all_account_tokens,
    refresh_one_account,
    get_account_quota,
    get_all_accounts_quota,
    start_refresh_loop,
    encrypt_pat,
    renew_with_pat,
)

BASE_DIR = os.path.dirname(__file__)
INDEX_HTML = Path(BASE_DIR) / "static" / "index.html"
CONSOLE_HTML = Path(BASE_DIR) / "static" / "console.html"
DOCS_HTML = Path(BASE_DIR) / "static" / "docs.html"

app = FastAPI(title="qoder2api-python")
app.mount("/assets", StaticFiles(directory=os.path.join(BASE_DIR, "static", "assets")), name="assets")

# 浏览器端客户端直连需要 CORS；用环境变量收紧，默认放开
_cors_origins = [o.strip() for o in os.getenv("QODER_CORS_ORIGINS", "*").split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# OpenAI 的错误信封是 {"error": {...}}，FastAPI 默认给 {"detail": ...}，
# 客户端拿不到 type/code 就没法决定重试还是降级。只对 /v1/ 生效，控制台仍用 detail。
_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "invalid_request_error",
    403: "permission_error",
    404: "invalid_request_error",
    409: "invalid_request_error",
    422: "invalid_request_error",
    429: "rate_limit_error",
}
_ERROR_CODES = {401: "invalid_api_key", 404: "not_found", 429: "rate_limit_exceeded"}


def _openai_error(status_code: int, message: str) -> dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": _ERROR_TYPES.get(status_code, "server_error" if status_code >= 500 else "invalid_request_error"),
            "param": None,
            "code": _ERROR_CODES.get(status_code),
        }
    }


def _is_openai_route(request: Request) -> bool:
    return request.url.path.startswith("/v1/")


@app.exception_handler(HTTPException)
async def _http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    if _is_openai_route(request):
        return JSONResponse(status_code=exc.status_code, content=_openai_error(exc.status_code, str(exc.detail)), headers=exc.headers)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    if _is_openai_route(request):
        return JSONResponse(status_code=400, content=_openai_error(400, f"invalid request body: {exc.errors()}"))
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    add_log(f"Unhandled error on {request.url.path}: {exc}", "ERROR")
    if _is_openai_route(request):
        return JSONResponse(status_code=500, content=_openai_error(500, "internal server error"))
    return JSONResponse(status_code=500, content={"detail": "internal server error"})


_session: SessionContext | None = None
_local_auth_error: str | None = None

logs_queue = collections.deque(maxlen=150)


def add_log(msg: str, level: str = "INFO") -> None:
    timestamp = datetime.now().strftime("%H:%M:%S")
    formatted = f"[{timestamp}] [{level}] {msg}"
    logs_queue.append(formatted)
    print(formatted)


# Add initial logs
add_log("Qoder2API Python Bridge initialized.")



def check_gateway_token(x_gateway_token: str | None = Header(default=None)):
    config = load_config()
    gateway_token = config.get("gateway_token", "admin")
    if not x_gateway_token or x_gateway_token != gateway_token:
        raise HTTPException(status_code=401, detail="Unauthorized gateway access")


@app.post("/ui/verify")
async def verify_gateway(payload: dict[str, Any]) -> dict[str, Any]:
    token = payload.get("token", "").strip()
    config = load_config()
    if token == config.get("gateway_token", "admin"):
        return {"status": "ok"}
    raise HTTPException(status_code=401, detail="Invalid Gateway Token")


async def get_session() -> SessionContext:
    global _local_auth_error
    data = db_load_accounts()
    if not data["accounts"]:
        # Try importing environment PAT if available
        pat = os.getenv("QODER_PAT", "").strip()
        if pat:
            add_log("No accounts stored. Importing QODER_PAT from environment...")
            try:
                sess = await create_session(pat)
                with get_db() as conn:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO accounts (
                            uid, name, user_type, security_oauth_token, refresh_token, machine_id,
                            enabled, last_status, last_error, pat
                        ) VALUES (?, ?, ?, ?, ?, ?, 1, 'ok', NULL, ?)
                        """,
                        (sess.identity.uid, sess.identity.name or "Environment PAT", sess.identity.user_type,
                         sess.identity.security_oauth_token, sess.identity.refresh_token, sess.machine_id,
                         encrypt_pat(pat))
                    )
                db_set_settings("active_uid", sess.identity.uid)
                add_log(f"Imported environment PAT as account: {sess.identity.name}")
                _local_auth_error = None
            except Exception as exc:
                add_log(f"Failed to import environment PAT: {exc}", "ERROR")

        data = db_load_accounts()
        if not data["accounts"]:
            add_log("No accounts stored. Attempting to auto-import current local Qoder auth session...")
            try:
                await import_current_auth()
                add_log("Auto-imported current local Qoder session successfully.")
                _local_auth_error = None
            except Exception as exc:
                _local_auth_error = str(exc)
                add_log(f"Auto-import of local session failed: {exc}", "WARNING")

    try:
        return get_active_session()
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"No active session available: {exc}. Please configure/import an account first."
        )


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    if not env_bool("QODER_ENABLE_LANDING", True):
        raise HTTPException(status_code=404, detail="Landing page is disabled")
    return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"))


@app.get("/console", response_class=HTMLResponse)
async def console() -> HTMLResponse:
    return HTMLResponse(CONSOLE_HTML.read_text(encoding="utf-8"))


@app.get("/documents", response_class=HTMLResponse)
async def documents() -> HTMLResponse:
    if not env_bool("QODER_ENABLE_DOCUMENTS", True):
        raise HTTPException(status_code=404, detail="Documents page is disabled")
    return HTMLResponse(DOCS_HTML.read_text(encoding="utf-8"))


@app.get("/ui/status")
async def status(verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    global _local_auth_error
    try:
        await get_session()
    except Exception:
        pass

    data = db_load_accounts()
    active_uid = data.get("active_uid")
    active_acc = None
    for acc in data["accounts"]:
        if acc["uid"] == active_uid:
            active_acc = acc
            break

    if active_acc is not None:
        return {
            "ready": True,
            "mode": "accounts",
            "username": active_acc["name"],
            "uid": active_acc["uid"],
            "user_type": active_acc["user_type"],
            "error": None,
            "accounts_count": len(data["accounts"])
        }
    return {
        "ready": False,
        "mode": "none",
        "username": None,
        "uid": None,
        "user_type": None,
        "error": _local_auth_error,
        "accounts_count": len(data["accounts"])
    }


@app.get("/ui/accounts")
async def get_accounts(verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    return db_load_accounts()


@app.post("/ui/accounts/import")
async def import_account(verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    try:
        acc = await import_current_auth()
        add_log(f"Imported local Qoder session account: {acc['name']}")
        return {"status": "ok", "account": acc}
    except Exception as exc:
        add_log(f"Failed to import local session account: {exc}", "ERROR")
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/ui/accounts/batch-import")
async def batch_import(payload: dict[str, Any], verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    """批量导入注册机导出的 JSON：{"accounts": [{user_id, token, refresh_token, ...}]}。"""
    records = payload.get("accounts") or payload.get("records") or []
    if not isinstance(records, list) or not records:
        raise HTTPException(status_code=400, detail="accounts 数组为空")
    result = batch_import_accounts(records)
    add_log(f"Batch imported {result['imported']} accounts (skipped {result['skipped']})")
    return {"status": "ok", **result}


@app.post("/ui/accounts/select")
async def select_account(payload: dict[str, Any], verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    uid = payload.get("uid")
    if not uid:
        raise HTTPException(status_code=400, detail="uid is required")
    with get_db() as conn:
        res = conn.execute("SELECT uid FROM accounts WHERE uid = ?", (uid,)).fetchone()
        if not res:
            raise HTTPException(status_code=404, detail="Account not found")
    db_set_settings("active_uid", uid)
    add_log(f"Selected active account UID: {uid}")
    return {"status": "ok"}


@app.post("/ui/accounts/toggle")
async def toggle_account(payload: dict[str, Any], verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    uid = payload.get("uid")
    enabled = bool(payload.get("enabled", True))
    if not uid:
        raise HTTPException(status_code=400, detail="uid is required")
    enabled_val = 1 if enabled else 0
    with get_db() as conn:
        res = conn.execute("UPDATE accounts SET enabled = ? WHERE uid = ?", (enabled_val, uid))
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Account not found")
    add_log(f"Account toggle enabled={enabled} for UID: {uid}")
    return {"status": "ok"}


@app.post("/ui/accounts/refresh-tokens")
async def refresh_account_tokens(verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    """手动触发：刷新所有账号的 token（drt- → deviceToken/refresh）。"""
    result = refresh_all_account_tokens()
    add_log(f"Token refresh: ok={result['ok']} failed={result['failed']} total={result['total']}")
    return {"status": "ok", **result}


@app.get("/ui/accounts/quota")
async def accounts_quota(verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    """查看所有启用账号的限额（GET /api/v2/quota/usage）。"""
    return get_all_accounts_quota()


@app.delete("/ui/accounts/{uid}")
async def delete_account(uid: str, verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    with get_db() as conn:
        res = conn.execute("DELETE FROM accounts WHERE uid = ?", (uid,))
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Account not found")
            
    active_uid = db_get_settings("active_uid")
    if active_uid == uid:
        data = db_load_accounts()
        new_active = data["accounts"][0]["uid"] if data["accounts"] else None
        if new_active:
            db_set_settings("active_uid", new_active)
        else:
            with get_db() as conn:
                conn.execute("DELETE FROM settings WHERE key = 'active_uid'")
    add_log(f"Deleted account UID: {uid}")
    return {"status": "ok"}


@app.get("/ui/usage/prices")
async def ui_usage_prices(verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    """控制台：读取各模型单价（元 / 百万 token）。"""
    return {"prices": get_prices(), "currency": "CNY"}


@app.post("/ui/usage/prices")
async def ui_usage_prices_save(payload: dict[str, Any], verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    """控制台：保存各模型单价。payload={"items":[{"model":..,"input":..,"output":..}]}"""
    items = payload.get("items") if isinstance(payload, dict) else None
    return {"prices": save_prices(items or []), "currency": "CNY"}


@app.get("/ui/usage")
async def ui_usage(days: int = 7, verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    """控制台：本地累计 token 用量（总量 / 今日 / 按模型 / 最近 N 天）。"""
    return usage_summary(days)


@app.get("/ui/logs")
async def get_logs(verify: None = Depends(check_gateway_token)) -> list[str]:
    return list(logs_queue)


@app.post("/ui/registrar/start")
async def registrar_start(payload: dict[str, Any] | None = None, verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    """启动注册机（无限循环：parents 个母线程 × 每批 3 个子任务，直到调用 stop）。

    body 可选：{"parents": 2}  —— 母线程数（1-6），每母线程 3 子任务并发。
    """
    payload = payload or {}
    try:
        parents = int(payload.get("parents", 2))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="parents 参数无效")
    return start_registration(parents=parents)


@app.post("/ui/registrar/stop")
async def registrar_stop(verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    """请求停止：当前批次完成后停止，返回本次注册统计。"""
    return stop_registration()


@app.get("/ui/registrar/status")
async def registrar_status(verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    """查询注册机任务状态（stage / logs / result）。"""
    return get_registrar_status()


@app.get("/ui/config")
async def get_ui_config(verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    return load_config()


@app.post("/ui/config")
async def post_ui_config(payload: dict[str, Any], verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    save_config(payload)
    add_log("API Key configuration updated.")
    return {"status": "ok"}


@app.post("/ui/session")
async def set_session(payload: dict[str, Any], verify: None = Depends(check_gateway_token)) -> dict[str, Any]:
    global _local_auth_error
    pat = str(payload.get("pat") or os.getenv("QODER_PAT", "")).strip()
    if not pat:
        raise HTTPException(status_code=400, detail="PAT is required")
    try:
        add_log("Attempting to save session from PAT...")
        sess = await create_session(pat)
        
        # Insert or update in SQLite
        with get_db() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO accounts (
                    uid, name, user_type, security_oauth_token, refresh_token, machine_id,
                    enabled, last_status, last_error, pat
                ) VALUES (?, ?, ?, ?, ?, ?, 1, 'ok', ?, ?)
                """,
                (sess.identity.uid, sess.identity.name or "PAT Account", sess.identity.user_type,
                 sess.identity.security_oauth_token, sess.identity.refresh_token, sess.machine_id, None,
                 encrypt_pat(pat))
            )
            
        db_set_settings("active_uid", sess.identity.uid)
        
        add_log(f"Session saved from PAT. User: {sess.identity.name}")
        _local_auth_error = None
        return {"ready": True, "id": sess.identity.uid, "name": sess.identity.name, "user_type": sess.identity.user_type}
    except Exception as exc:
        msg = f"Failed to authenticate with provided PAT: {exc}"
        add_log(msg, "ERROR")
        raise HTTPException(status_code=502, detail=msg) from exc


def is_quota_error(exc: Exception) -> bool:
    """判断是否为 quota/限流类错误（429 / quota / rate limit）。
    这类错误需先查询真实限额确认，不能直接跳过账户。"""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429
    if isinstance(exc, RuntimeError):
        msg = str(exc).lower()
        return any(k in msg for k in ("http 429", "quota", "rate limit", "insufficient"))
    return False


def is_account_error(exc: Exception) -> bool:
    """判断是否'账号级'错误（token 无效/限额/服务端拒绝）。只有这类才应跳过账户。

    网络/流中断/超时（如 httpx.ReadError 的 incomplete chunk read）是临时性问题，
    换账户也无效，不应触发 rotate。
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (401, 403, 429)
    if isinstance(exc, httpx.HTTPError):
        return False  # 连接/超时/读错误等网络问题
    if isinstance(exc, RuntimeError):
        msg = str(exc).lower()
        if any(code in msg for code in ("http 401", "http 403", "http 429")):
            return True
        for kw in ("unauthorized", "invalid token", "quota", "rate limit",
                   "insufficient", "personal token", "credit"):
            if kw in msg:
                return True
    return False


@app.get("/health")
async def health() -> dict[str, Any]:
    """存活探针：不碰上游、不需要鉴权。"""
    return {"status": "ok"}


@app.get("/health/ready")
async def health_ready() -> dict[str, Any]:
    """就绪探针：本地是否有可用账号。不请求上游。"""
    data = db_load_accounts()
    enabled = [acc for acc in data["accounts"] if acc.get("enabled", True)]
    if not enabled:
        raise HTTPException(status_code=503, detail="no enabled account")
    return {"status": "ok", "accounts": len(enabled)}


@app.get("/models")
@app.get("/v1/models")
async def list_models(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    config = load_config()
    if config.get("auth_required", False):
        incoming_key = authorization[len("Bearer "):].strip() if authorization and authorization.startswith("Bearer ") else None
        if not incoming_key or incoming_key not in config.get("allowed_keys", []):
            raise HTTPException(status_code=401, detail="Invalid or missing API Key")
    try:
        sess = await get_session()
        return (await get_model_catalog(sess)).payload()
    except Exception as exc:
        add_log(f"Model catalog unavailable, using fallback: {exc}", "WARNING")
        return FALLBACK_CATALOG.payload()


@app.post("/v1/chat/completions")
async def chat_completions(payload: dict[str, Any], authorization: str | None = Header(default=None)):
    config = load_config()
    if config.get("auth_required", False):
        allowed_keys = config.get("allowed_keys", [])
        incoming_key = None
        if authorization and authorization.startswith("Bearer "):
            incoming_key = authorization[len("Bearer "):].strip()
        
        if not incoming_key or incoming_key not in allowed_keys:
            add_log("Access denied: Invalid or missing API Key in request header.", "WARNING")
            raise HTTPException(status_code=401, detail="Invalid or missing API Key")

    model = payload.get("model", "lite")
    stream = bool(payload.get("stream", False))
    messages_count = len(payload.get("messages", []))
    add_log(f"Incoming completion request: model={model}, stream={stream}, messages={messages_count}")
    
    accounts_data = db_load_accounts()
    enabled_count = sum(1 for acc in accounts_data["accounts"] if acc.get("enabled", True))
    max_retries = max(1, enabled_count)
    renewed = False

    # 多一轮：账号级鉴权失败时用存的 PAT 重新换 token 再试一次
    for attempt in range(max_retries + 1):
        try:
            sess = await get_session()
            catalog = await get_model_catalog(sess)
            add_log(f"Request routing via account: {sess.identity.name} ({sess.identity.uid})")
            if stream:
                gen = stream_openai_response(payload, sess, catalog)
                try:
                    first_item = await gen.__anext__()
                except StopAsyncIteration:
                    first_item = None
                
                async def stream_success_wrapper(first, g):
                    if first is not None:
                        yield first
                    async for chunk in g:
                        yield chunk
                
                add_log(f"Streaming response initiated (Attempt {attempt+1}/{max_retries}).")
                return StreamingResponse(
                    stream_success_wrapper(first_item, gen),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache"}
                )
            else:
                add_log(f"Generating full completion response (Attempt {attempt+1}/{max_retries})...")
                resp = await complete_openai_response(payload, sess, catalog)
                add_log("Completion request finished successfully.")
                return resp
        except UpstreamRateLimited as exc:
            add_log(f"Upstream rate limited: {exc}", "WARNING")
            raise HTTPException(
                status_code=429,
                detail=str(exc),
                headers={"Retry-After": str(exc.retry_after)},
            ) from exc
        except RequestRejected as exc:
            add_log(f"Rejected request: {exc}", "WARNING")
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            current_uid = sess.identity.uid if 'sess' in locals() else "unknown"
            if is_account_error(exc) and not is_quota_error(exc) and not renewed:
                renewal = await renew_with_pat(current_uid)
                if renewal.get("ok"):
                    renewed = True
                    add_log(f"Renewed jobToken for {current_uid} via stored PAT. Retrying...", "WARNING")
                    continue
                add_log(f"PAT renewal failed for {current_uid}: {renewal.get('error')}", "WARNING")
            if is_account_error(exc):
                if is_quota_error(exc):
                    # quota 类错误：先发一次请求确认是否真正 exceeded，而不是直接跳过
                    q = get_account_quota(current_uid)
                    if q.get("ok"):
                        quota = q["quota"]
                        truly_exceeded = bool(quota.get("isQuotaExceeded")) or (quota.get("userQuota") or {}).get("remaining", 1) <= 0
                        if not truly_exceeded:
                            add_log(f"Quota check on {current_uid}: NOT exceeded (remaining={quota.get('userQuota', {}).get('remaining')}), not rotating.", "WARNING")
                            raise HTTPException(status_code=502, detail=f"{exc}")
                        add_log(f"Quota confirmed exceeded for {current_uid}: {exc}. Rotating...", "WARNING")
                    else:
                        # 限额查询失败：无法确认，保守不跳过账户
                        add_log(f"Quota check failed for {current_uid} ({q.get('error')}), not rotating.", "WARNING")
                        raise HTTPException(status_code=502, detail=f"{exc}")
                else:
                    add_log(f"Account-level error on {current_uid}: {exc}. Rotating to next account...", "WARNING")
                try:
                    rotate_next_account(current_uid, str(exc))
                except Exception as e:
                    add_log(f"Failed to rotate account: {e}", "ERROR")
                    raise HTTPException(status_code=502, detail=f"Request failed and no other account is available. Error: {exc}")
            else:
                add_log(f"Transient error on account {current_uid}: {exc}. Not rotating account.", "WARNING")
                raise HTTPException(status_code=502, detail=str(exc))
                
    raise HTTPException(status_code=502, detail="Request failed on all available accounts.")


# ---------------------------------------------------------------------------
# OpenAI Responses API
# ---------------------------------------------------------------------------
def _responses_text(content: Any) -> str:
    """Responses 的 content 可能是字符串或 input_text / output_text 片段。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and isinstance(part.get("text"), str):
            parts.append(part["text"])
    return "\n\n".join(p for p in parts if p)

def _responses_content(content: Any) -> Any:
    """保留图片片段：Responses 用 input_image，chat 侧用 image_url。"""
    if not isinstance(content, list):
        return content
    converted = []
    for part in content:
        if isinstance(part, dict) and part.get("type") in {"input_image", "image_url"}:
            url = part.get("image_url")
            if isinstance(url, dict):
                url = url.get("url")
            if not isinstance(url, str) and isinstance(part.get("url"), str):
                url = part["url"]
            if isinstance(url, str) and url:
                converted.append({"type": "image_url", "image_url": {"url": url}})
            continue
        converted.append(part)
    return converted


def responses_to_chat_request(payload: dict[str, Any]) -> dict[str, Any]:
    """把 Responses 请求翻译成内部的 chat 请求。"""
    messages: list[dict[str, Any]] = []
    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})

    raw_input = payload.get("input")
    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "function_call_output":
                messages.append({
                    "role": "tool",
                    "tool_call_id": item.get("call_id") or item.get("id") or "",
                    "content": _responses_text(item.get("output")),
                })
                continue
            content = item.get("content")
            text = _responses_text(content)
            if text or isinstance(content, list):
                messages.append({"role": item.get("role") or "user", "content": _responses_content(content)})

    req: dict[str, Any] = {
        "model": payload.get("model", "lite"),
        "messages": messages,
        "stream": bool(payload.get("stream")),
    }
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("effort"):
        req["reasoning_effort"] = reasoning["effort"]
    for src, dst in (("temperature", "temperature"), ("top_p", "top_p"), ("max_output_tokens", "max_tokens")):
        if src in payload:
            req[dst] = payload[src]

    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        converted = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
                converted.append(tool)
            elif tool.get("type") == "function" and tool.get("name"):
                converted.append({
                    "type": "function",
                    "function": {
                        "name": tool.get("name"),
                        "description": tool.get("description", ""),
                        "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
                    },
                })
        if converted:
            req["tools"] = converted
    return req


def build_response_object(chat: dict[str, Any]) -> dict[str, Any]:
    """把 chat.completion 结果包装成 Responses 的 response 对象。"""
    choice = (chat.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    output: list[dict[str, Any]] = []

    reasoning = message.get("reasoning_content")
    if reasoning:
        output.append({
            "type": "reasoning",
            "id": "rs_" + uuid.uuid4().hex[:24],
            "summary": [{"type": "summary_text", "text": reasoning}],
        })
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        output.append({
            "type": "function_call",
            "id": "fc_" + uuid.uuid4().hex[:24],
            "call_id": call.get("id") or "",
            "name": function.get("name") or "",
            "arguments": function.get("arguments") or "",
            "status": "completed",
        })
    content = message.get("content")
    if content:
        output.append({
            "type": "message",
            "id": "msg_" + uuid.uuid4().hex[:24],
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": content, "annotations": []}],
        })

    usage = chat.get("usage") or {}
    return {
        "id": "resp_" + uuid.uuid4().hex[:24],
        "object": "response",
        "created_at": chat.get("created", 0),
        "status": "completed",
        "model": chat.get("model", ""),
        "output": output,
        "output_text": content or "",
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
            "total_tokens": usage.get("total_tokens", 0),
            "input_tokens_details": {
                "cached_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
            },
            "output_tokens_details": {
                "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0),
            },
        },
        "tools": [],
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "metadata": {},
    }


async def stream_responses(req: dict[str, Any], sess: SessionContext, catalog: Any) -> AsyncIterator[str]:
    """把 chat.completion 的 SSE 流转成 Responses 的事件流。"""
    resp_id = "resp_" + uuid.uuid4().hex[:24]
    msg_id = "msg_" + uuid.uuid4().hex[:24]
    created = int(time.time())
    model = str(req.get("model") or "")
    sequence = 0

    def send(event: str, data: dict[str, Any]) -> str:
        nonlocal sequence
        sequence += 1
        data["sequence_number"] = sequence
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"

    def envelope(status: str, output: list[dict[str, Any]] | None = None, usage: dict[str, Any] | None = None) -> dict[str, Any]:
        body = {
            "id": resp_id,
            "object": "response",
            "created_at": created,
            "status": status,
            "model": model,
            "output": output or [],
            "output_text": "",
            "metadata": {},
        }
        if usage is not None:
            body["usage"] = usage
        return body

    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: dict[int, dict[str, Any]] = {}
    message_open = False
    reasoning_open = False
    usage: dict[str, Any] | None = None

    yield send("response.created", {"type": "response.created", "response": envelope("in_progress")})
    yield send("response.in_progress", {"type": "response.in_progress", "response": envelope("in_progress")})

    async for raw in stream_openai_response(req, sess, catalog):
        if not raw.startswith("data: "):
            continue
        body = raw[6:].strip()
        if body == "[DONE]":
            break
        try:
            chunk = json.loads(body)
        except json.JSONDecodeError:
            continue
        if chunk.get("usage"):
            chat_usage = chunk["usage"]
            usage = {
                "input_tokens": chat_usage.get("prompt_tokens", 0),
                "output_tokens": chat_usage.get("completion_tokens", 0),
                "total_tokens": chat_usage.get("total_tokens", 0),
                "input_tokens_details": {
                    "cached_tokens": (chat_usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
                },
                "output_tokens_details": {
                    "reasoning_tokens": (chat_usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0),
                },
            }
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("reasoning_content"):
                if not reasoning_open:
                    reasoning_open = True
                    yield send("response.output_item.added", {
                        "type": "response.output_item.added",
                        "output_index": 0,
                        "item": {"type": "reasoning", "id": "rs_" + uuid.uuid4().hex[:24], "summary": []},
                    })
                reasoning_parts.append(delta["reasoning_content"])
                yield send("response.reasoning_summary_text.delta", {
                    "type": "response.reasoning_summary_text.delta",
                    "output_index": 0,
                    "summary_index": 0,
                    "delta": delta["reasoning_content"],
                })
            for call in delta.get("tool_calls") or []:
                index = call.get("index", 0)
                function = call.get("function") or {}
                if index not in tool_calls:
                    tool_calls[index] = {"id": call.get("id") or "", "name": function.get("name") or "", "arguments": ""}
                    yield send("response.output_item.added", {
                        "type": "response.output_item.added",
                        "output_index": len(tool_calls),
                        "item": {
                            "type": "function_call",
                            "id": "fc_" + uuid.uuid4().hex[:24],
                            "call_id": tool_calls[index]["id"],
                            "name": tool_calls[index]["name"],
                            "arguments": "",
                            "status": "in_progress",
                        },
                    })
                if function.get("arguments"):
                    tool_calls[index]["arguments"] += function["arguments"]
                    yield send("response.function_call_arguments.delta", {
                        "type": "response.function_call_arguments.delta",
                        "output_index": len(tool_calls),
                        "item_id": "fc_" + tool_calls[index]["id"],
                        "delta": function["arguments"],
                    })
            if delta.get("content"):
                if not message_open:
                    message_open = True
                    yield send("response.output_item.added", {
                        "type": "response.output_item.added",
                        "output_index": 0,
                        "item": {"type": "message", "id": msg_id, "role": "assistant", "status": "in_progress", "content": []},
                    })
                    yield send("response.content_part.added", {
                        "type": "response.content_part.added",
                        "output_index": 0,
                        "content_index": 0,
                        "item_id": msg_id,
                        "part": {"type": "output_text", "text": "", "annotations": []},
                    })
                text_parts.append(delta["content"])
                yield send("response.output_text.delta", {
                    "type": "response.output_text.delta",
                    "output_index": 0,
                    "content_index": 0,
                    "item_id": msg_id,
                    "delta": delta["content"],
                })

    text = "".join(text_parts)
    reasoning = "".join(reasoning_parts)
    if message_open:
        yield send("response.output_text.done", {
            "type": "response.output_text.done",
            "output_index": 0,
            "content_index": 0,
            "item_id": msg_id,
            "text": text,
        })
        yield send("response.content_part.done", {
            "type": "response.content_part.done",
            "output_index": 0,
            "content_index": 0,
            "item_id": msg_id,
            "part": {"type": "output_text", "text": text, "annotations": []},
        })
        yield send("response.output_item.done", {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "message",
                "id": msg_id,
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            },
        })

    final_output: list[dict[str, Any]] = []
    if reasoning:
        final_output.append({
            "type": "reasoning",
            "id": "rs_" + uuid.uuid4().hex[:24],
            "summary": [{"type": "summary_text", "text": reasoning}],
        })
    for index in sorted(tool_calls):
        call = tool_calls[index]
        final_output.append({
            "type": "function_call",
            "id": "fc_" + uuid.uuid4().hex[:24],
            "call_id": call["id"],
            "name": call["name"],
            "arguments": call["arguments"],
            "status": "completed",
        })
    if text:
        final_output.append({
            "type": "message",
            "id": msg_id,
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        })

    done = envelope("completed", final_output, usage)
    done["output_text"] = text
    yield send("response.completed", {"type": "response.completed", "response": done})


@app.post("/v1/responses")
async def create_response(payload: dict[str, Any], authorization: str | None = Header(default=None)):
    config = load_config()
    if config.get("auth_required", False):
        incoming_key = authorization[len("Bearer "):].strip() if authorization and authorization.startswith("Bearer ") else None
        if not incoming_key or incoming_key not in config.get("allowed_keys", []):
            raise HTTPException(status_code=401, detail="Invalid or missing API Key")

    req = responses_to_chat_request(payload)
    add_log(f"Incoming responses request: model={req.get('model')}, stream={req.get('stream')}")
    renewed = False

    for _ in range(2):
        try:
            sess = await get_session()
            catalog = await get_model_catalog(sess)
            if req.get("stream"):
                return StreamingResponse(stream_responses(req, sess, catalog), media_type="text/event-stream")
            chat = await complete_openai_response(req, sess, catalog)
            return build_response_object(chat)
        except UpstreamRateLimited as exc:
            add_log(f"Upstream rate limited: {exc}", "WARNING")
            raise HTTPException(
                status_code=429,
                detail=str(exc),
                headers={"Retry-After": str(exc.retry_after)},
            ) from exc
        except RequestRejected as exc:
            add_log(f"Rejected request: {exc}", "WARNING")
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            current_uid = sess.identity.uid if 'sess' in locals() else "unknown"
            if is_account_error(exc) and not is_quota_error(exc) and not renewed:
                renewal = await renew_with_pat(current_uid)
                if renewal.get("ok"):
                    renewed = True
                    add_log(f"Renewed jobToken for {current_uid} via stored PAT. Retrying...", "WARNING")
                    continue
            add_log(f"Responses request failed on {current_uid}: {exc}", "WARNING")
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    raise HTTPException(status_code=502, detail="Request failed on all available accounts.")


def main() -> None:
    import uvicorn

    start_refresh_loop()  # 启动 token 定时刷新线程（每 6 小时）

    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("QODER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("QODER_PORT", "5050")))
    args = parser.parse_args()
    uvicorn.run("qoder2api.app:app", host=args.host, port=args.port, reload=False)

if __name__ == "__main__":
    main()

"""本地 token 用量统计（控制台「总用量」用）。

只做两件事：
1. record_usage()  每次请求结束后写一行到 usage_log
2. usage_summary() 汇总总量 / 今日 / 按模型 / 最近 N 天

时间分桶按 UTC+8（可用 QODER_TZ_OFFSET 改），避免服务器 UTC 导致「今日」错位。
"""
from __future__ import annotations

import os
import time
from typing import Any

from .database import get_db

TZ_OFFSET = int(os.getenv("QODER_TZ_OFFSET", "8")) * 3600

# Qoder 官方「Credits 用量参考系数」（docs.qoder.cn/user-guide/model-selector）
MODEL_FACTORS: dict[str, float] = {
    "Auto": 0.5,
    "Qwen3.8-Max": 0.5,
    "Qwen3.8-Flash": 0.1,
    "DeepSeek-V4-Pro": 0.5,
    "DeepSeek-Flash": 0.1,
    "GLM-5.3": 0.8,
    "GLM-5.3-Flash": 0.1,
    "Kimi-K3.1-Pro": 1.0,
    "Kimi-K2.8-Preview": 0.8,
    "MiniMax-M3.1-Flash": 0.1,
}

# 1.0× 对应的基准价（元 / 百万 token），仅作为折算参考，可被 QODER_BASE_PRICE_IN/OUT 覆盖
BASE_PRICE_INPUT = float(os.getenv("QODER_BASE_PRICE_IN", "4"))
BASE_PRICE_OUTPUT = float(os.getenv("QODER_BASE_PRICE_OUT", "16"))
_SUM_COLS = (
    "COUNT(*), "
    "COALESCE(SUM(prompt_tokens),0), "
    "COALESCE(SUM(completion_tokens),0), "
    "COALESCE(SUM(total_tokens),0), "
    "COALESCE(SUM(reasoning_tokens),0)"
)


def record_usage(model: str, account_uid: str | None, usage: dict[str, Any] | None) -> None:
    """把一次请求的 usage 写进本地库。任何异常都不能影响主流程。"""
    if not usage or not isinstance(usage, dict):
        return
    try:
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or (prompt + completion))
        details = usage.get("completion_tokens_details")
        reasoning = int(details.get("reasoning_tokens") or 0) if isinstance(details, dict) else 0
        estimated = 1 if usage.get("estimated") else 0
        with get_db() as conn:
            conn.execute(
                "INSERT INTO usage_log (ts, model, account_uid, prompt_tokens, completion_tokens, "
                "total_tokens, reasoning_tokens, estimated) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (int(time.time()), model or "", account_uid or "", prompt, completion, total, reasoning, estimated),
            )
    except Exception:
        pass


def _seed_prices(conn: Any) -> None:
    """按官方倍率播种单价（基准价 × 倍率）。已经播种过（factor 非 0）或手工填过价的不覆盖。"""
    for model, factor in MODEL_FACTORS.items():
        price_in = round(BASE_PRICE_INPUT * factor, 4)
        price_out = round(BASE_PRICE_OUTPUT * factor, 4)
        conn.execute(
            "INSERT INTO model_prices (model, input_price, output_price, factor) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(model) DO UPDATE SET "
            "input_price = CASE WHEN COALESCE(model_prices.factor, 0) = 0 AND COALESCE(model_prices.input_price, 0) = 0 "
            "THEN excluded.input_price ELSE model_prices.input_price END, "
            "output_price = CASE WHEN COALESCE(model_prices.factor, 0) = 0 AND COALESCE(model_prices.output_price, 0) = 0 "
            "THEN excluded.output_price ELSE model_prices.output_price END, "
            "factor = CASE WHEN COALESCE(model_prices.factor, 0) = 0 THEN excluded.factor ELSE model_prices.factor END",
            (model, price_in, price_out, factor),
        )


def get_prices() -> dict[str, dict[str, float]]:
    """读取模型单价（元 / 百万 token）与官方倍率。"""
    with get_db() as conn:
        _seed_prices(conn)
        rows = conn.execute("SELECT model, input_price, output_price, factor FROM model_prices").fetchall()
    return {
        r[0]: {
            "input": float(r[1] or 0),
            "output": float(r[2] or 0),
            "factor": float(r[3] or MODEL_FACTORS.get(r[0], 0)),
        }
        for r in rows
    }


def save_prices(items: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """保存模型单价。items: [{"model": str, "input": float, "output": float}]"""
    with get_db() as conn:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            model = str(item.get("model") or "").strip()
            if not model:
                continue
            try:
                price_in = max(0.0, float(item.get("input") or 0))
                price_out = max(0.0, float(item.get("output") or 0))
            except (TypeError, ValueError):
                continue
            factor = MODEL_FACTORS.get(model, 0.0)
            conn.execute(
                "INSERT INTO model_prices (model, input_price, output_price, factor) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(model) DO UPDATE SET input_price = excluded.input_price, "
                "output_price = excluded.output_price",
                (model, price_in, price_out, factor),
            )
    return get_prices()


def _cost(prompt_tokens: int, completion_tokens: int, price: dict[str, float] | None) -> float:
    if not price:
        return 0.0
    return round(
        prompt_tokens / 1_000_000 * float(price.get("input") or 0)
        + completion_tokens / 1_000_000 * float(price.get("output") or 0),
        6,
    )


def _bucket(row: Any) -> dict[str, int]:
    return {
        "requests": int(row[0] or 0),
        "prompt_tokens": int(row[1] or 0),
        "completion_tokens": int(row[2] or 0),
        "total_tokens": int(row[3] or 0),
        "reasoning_tokens": int(row[4] or 0),
    }


def usage_summary(days: int = 7) -> dict[str, Any]:
    now = int(time.time())
    today_start = ((now + TZ_OFFSET) // 86400) * 86400 - TZ_OFFSET
    days = max(1, min(int(days or 7), 30))
    prices = get_prices()
    with get_db() as conn:
        all_row = conn.execute(f"SELECT {_SUM_COLS} FROM usage_log").fetchone()
        today_row = conn.execute(f"SELECT {_SUM_COLS} FROM usage_log WHERE ts >= ?", (today_start,)).fetchone()
        models = []
        for r in conn.execute(
            "SELECT model, COUNT(*), COALESCE(SUM(prompt_tokens),0), "
            "COALESCE(SUM(completion_tokens),0), COALESCE(SUM(total_tokens),0) "
            "FROM usage_log GROUP BY model ORDER BY 5 DESC LIMIT 12"
        ):
            name = r[0] or "unknown"
            price = prices.get(name)
            models.append({
                "model": name,
                "requests": int(r[1] or 0),
                "prompt_tokens": int(r[2] or 0),
                "completion_tokens": int(r[3] or 0),
                "total_tokens": int(r[4] or 0),
                "cost": _cost(int(r[2] or 0), int(r[3] or 0), price),
                "priced": bool(price and (price.get("input") or price.get("output"))),
                "factor": float(price.get("factor") or 0) if price else 0.0,
                "price_input": float(price.get("input") or 0) if price else 0.0,
                "price_output": float(price.get("output") or 0) if price else 0.0,
            })
        today_models = {
            (r[0] or "unknown"): (int(r[1] or 0), int(r[2] or 0))
            for r in conn.execute(
                "SELECT model, COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(completion_tokens),0) "
                "FROM usage_log WHERE ts >= ? GROUP BY model",
                (today_start,),
            )
        }
        daily = []
        for i in range(days - 1, -1, -1):
            start = today_start - i * 86400
            row = conn.execute(
                f"SELECT {_SUM_COLS} FROM usage_log WHERE ts >= ? AND ts < ?", (start, start + 86400)
            ).fetchone()
            label = time.strftime("%Y-%m-%d", time.gmtime(start + TZ_OFFSET))
            bucket = _bucket(row)
            daily.append({"date": label, **bucket})

    total_cost = round(sum(m["cost"] for m in models), 6)
    today_cost = round(
        sum(_cost(p, c, prices.get(m)) for m, (p, c) in today_models.items()), 6
    )
    return {
        "all": {**_bucket(all_row), "cost": total_cost},
        "today": {**_bucket(today_row), "cost": today_cost},
        "models": models,
        "daily": daily,
        "prices": prices,
        "currency": "CNY",
        "base_price": {"input": BASE_PRICE_INPUT, "output": BASE_PRICE_OUTPUT},
        "tz_offset": TZ_OFFSET // 3600,
    }

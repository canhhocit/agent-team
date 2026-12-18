import json
import math
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tables import UsageLog


@lru_cache(maxsize=1)
def _pricing() -> dict:
    path = Path(__file__).resolve().parents[4] / "configs" / "model_pricing.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / 4) if text else 0


def estimated_cost(model: str, input_tokens: int, output_tokens: int) -> Decimal:
    rates = _pricing().get(model)
    if not isinstance(rates, dict):
        return Decimal(0)
    try:
        input_rate = Decimal(str(rates["input_usd_per_million"]))
        output_rate = Decimal(str(rates["output_usd_per_million"]))
    except (KeyError, ArithmeticError, ValueError):
        return Decimal(0)
    cost = (
        Decimal(input_tokens) * input_rate
        + Decimal(output_tokens) * output_rate
    ) / Decimal(1_000_000)
    return cost.quantize(Decimal("0.000001"))


async def record_usage(
    db: AsyncSession,
    *,
    task_id,
    role: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    duration_ms: int,
    cost_usd: Decimal | float | str | None = None,
    is_estimated: bool = False,
) -> UsageLog:
    input_tokens = max(0, int(input_tokens))
    output_tokens = max(0, int(output_tokens))
    cost = (
        Decimal(str(cost_usd))
        if cost_usd is not None
        else estimated_cost(model, input_tokens, output_tokens)
    )
    row = UsageLog(
        task_id=task_id,
        role=role if role in {"ba", "dev", "qa"} else "dev",
        model=model[:128],
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        estimated_cost_usd=cost,
        duration_ms=max(0, int(duration_ms)),
        is_estimated=is_estimated,
    )
    db.add(row)
    await db.flush()
    return row


async def task_usage_summary(db: AsyncSession, task_id) -> dict:
    totals = (
        await db.execute(
            select(
                func.count(UsageLog.id).label("requests"),
                func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                func.coalesce(func.sum(UsageLog.total_tokens), 0).label("total_tokens"),
                func.coalesce(func.sum(UsageLog.estimated_cost_usd), 0).label("cost"),
                func.coalesce(func.sum(UsageLog.duration_ms), 0).label("duration_ms"),
            ).where(UsageLog.task_id == task_id)
        )
    ).one()
    rows = (
        await db.execute(
            select(
                UsageLog.role,
                func.count(UsageLog.id).label("requests"),
                func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                func.coalesce(func.sum(UsageLog.total_tokens), 0).label("total_tokens"),
                func.coalesce(func.sum(UsageLog.estimated_cost_usd), 0).label("cost"),
                func.coalesce(func.sum(UsageLog.duration_ms), 0).label("duration_ms"),
            )
            .where(UsageLog.task_id == task_id)
            .group_by(UsageLog.role)
        )
    ).all()
    roles = {
        row.role: {
            "requests": int(row.requests),
            "input_tokens": int(row.input_tokens),
            "output_tokens": int(row.output_tokens),
            "total_tokens": int(row.total_tokens),
            "estimated_cost_usd": float(row.cost),
            "duration_ms": int(row.duration_ms),
        }
        for row in rows
    }
    return {
        "task_id": str(task_id),
        "requests": int(totals.requests),
        "input_tokens": int(totals.input_tokens),
        "output_tokens": int(totals.output_tokens),
        "total_tokens": int(totals.total_tokens),
        "estimated_cost_usd": float(totals.cost),
        "duration_ms": int(totals.duration_ms),
        "roles": {
            role: roles.get(
                role,
                {
                    "requests": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "estimated_cost_usd": 0.0,
                    "duration_ms": 0,
                },
            )
            for role in ("ba", "dev", "qa")
        },
    }

import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import TypeVar

from app.models.tables import UsageLog
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_SQLITE_WRITE_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}
_T = TypeVar("_T")


def is_sqlite_session(db: AsyncSession) -> bool:
    bind = getattr(db, "bind", None)
    return bool(bind is not None and bind.dialect.name == "sqlite")


async def run_sqlite_write(
    db: AsyncSession,
    operation: Callable[[AsyncSession], Awaitable[_T]],
) -> _T:
    """Run a short SQLite write in its own serialized, retryable transaction."""
    bind = db.bind
    if bind is None or bind.dialect.name != "sqlite":
        raise ValueError("run_sqlite_write requires a SQLite-bound session.")

    url = str(bind.url)
    loop = asyncio.get_running_loop()
    lock = _SQLITE_WRITE_LOCKS.setdefault((id(loop), url), asyncio.Lock())
    session_factory = async_sessionmaker(
        bind=bind,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    delays = (0.1, 0.2, 0.4)

    for attempt in range(len(delays) + 1):
        try:
            async with lock, session_factory() as write_db:
                result = await operation(write_db)
                await write_db.commit()
                return result
        except OperationalError as exc:
            if "database is locked" not in str(exc).casefold() or attempt == len(delays):
                raise
            await asyncio.sleep(delays[attempt])

    raise RuntimeError("SQLite write retry loop exited unexpectedly.")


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
    values = {
        "task_id": task_id,
        "role": role if role in {"ba", "dev", "qa"} else "dev",
        "model": model[:128],
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "estimated_cost_usd": cost,
        "duration_ms": max(0, int(duration_ms)),
        "is_estimated": is_estimated,
    }
    if is_sqlite_session(db):
        return await run_sqlite_write(
            db,
            lambda writer: _add_usage_row(writer, UsageLog(**values)),
        )
    row = UsageLog(**values)
    db.add(row)
    await db.flush()
    return row


async def _add_usage_row(db: AsyncSession, row: UsageLog) -> UsageLog:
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

"""Which month does an early salary belong to?

Many employers pay on the last days of a month ("SALARY FOR DEC" arrives on
30 Dec), but that money is spent in January. Saved with the bank's date, one
month gets two salaries and the next gets none. So a salary that arrives in
the last few days of a month is dated the 1st of the next month. So is money
moved to savings right after it.

Users who set a payday other than the 1st (/salary ... 28) are left alone:
their budget month already starts on payday (app/month_plan.py:plan_period).
"""

from __future__ import annotations

from datetime import date, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.categories import is_savings_category
from app.config import settings
from app.models import Income, SalaryProfile


def next_month_if_early(txn_date: date) -> date | None:
    """The 1st of the next month if txn_date is in the last few days of its
    month (settings.early_salary_days), else None."""
    first_of_next_month = (txn_date.replace(day=1) + timedelta(days=32)).replace(day=1)
    days_until_next_month = (first_of_next_month - txn_date).days
    return first_of_next_month if days_until_next_month <= settings.early_salary_days else None


def income_date(kind: str, txn_date: date, profile: SalaryProfile | None) -> date:
    """The date to save an income under. Only an early salary is moved."""
    has_own_payday = profile is not None and profile.payday_day is not None and profile.payday_day > 1
    if kind != "salary" or has_own_payday:
        return txn_date
    return next_month_if_early(txn_date) or txn_date


async def expense_date(session: AsyncSession, user_id: UUID, category: str, txn_date: date) -> date:
    """The date to save an expense under. Only a savings transfer is moved,
    and only if next month's salary has already arrived early — it was saved
    out of that salary. Normal spending always keeps its real date."""
    next_month = next_month_if_early(txn_date)
    if next_month is None or not is_savings_category(category):
        return txn_date
    early_salary = await session.execute(
        select(Income.id)
        .where(Income.user_id == user_id, Income.kind == "salary", Income.txn_date == next_month)
        .limit(1)
    )
    return next_month if early_salary.first() is not None else txn_date

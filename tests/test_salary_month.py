"""A salary paid at the end of a month counts for the next month, and so does
the money moved to savings out of it (app/salary_month.py)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app.audit import _load_month, build_snapshot
from app.expenses import resolve_ask_user_answer
from app.income import get_income_summary
from app.ingestion import ingest_sms_transaction
from app.models import Expense, Income, OwnAccount, ReconciliationRun, SalaryProfile, Transaction, User
from app.month_plan import get_month_plan
from app.salary_month import expense_date, income_date, next_month_if_early
from app.telegram.handlers.messages import _next_month_reply

JAN_1 = date(2027, 1, 1)


def _salary_sms(day: str, month: str) -> str:
    return (
        f"Update! INR 35,687.00 deposited in HDFC Bank A/c XX1234 on {day} for "
        f"EXAMPLE PRIVATE LIMITED-SALARY FOR {month}.Avl bal INR 35,881.91."
    )


class _NoLLM:
    async def parse_transaction(self, raw_text: str):
        from app.llm.base import LLMDecisionError

        raise LLMDecisionError("offline")


async def _user(session) -> User:
    user = User(telegram_chat_id=777)
    session.add(user)
    await session.commit()
    return user


async def _early_salary(session, user: User) -> None:
    session.add(Income(user_id=user.id, amount=Decimal("35687"), txn_date=JAN_1, raw_text="s", kind="salary"))
    await session.commit()


def test_only_the_last_five_days_are_early():
    assert next_month_if_early(date(2026, 12, 26)) is None
    assert next_month_if_early(date(2026, 12, 27)) == JAN_1
    assert next_month_if_early(date(2026, 12, 31)) == JAN_1
    assert next_month_if_early(date(2027, 2, 28)) == date(2027, 3, 1)
    assert next_month_if_early(date(2027, 1, 1)) is None


def test_only_salary_is_moved():
    assert income_date("salary", date(2026, 12, 30), None) == JAN_1
    assert income_date("refund", date(2026, 12, 30), None) == date(2026, 12, 30)
    assert income_date("other", date(2026, 12, 30), None) == date(2026, 12, 30)


def test_a_payday_later_than_the_1st_keeps_the_real_date():
    payday_28 = SalaryProfile(expected_salary=Decimal("35000"), payday_day=28)
    payday_1 = SalaryProfile(expected_salary=Decimal("35000"), payday_day=1)
    assert income_date("salary", date(2026, 12, 28), payday_28) == date(2026, 12, 28)
    assert income_date("salary", date(2026, 12, 30), payday_1) == JAN_1


async def test_two_early_salaries_land_in_two_different_months(db_session):
    """The real bug: Nov salary on 30 Nov and Dec salary on 30 Dec must give
    December one salary, not two."""
    user = await _user(db_session)
    await ingest_sms_transaction(db_session, user, _salary_sms("30-NOV-26", "NOV2026"), _NoLLM())
    result = await ingest_sms_transaction(db_session, user, _salary_sms("30-DEC-26", "DEC2026"), _NoLLM())
    assert (result.outcome, result.income_kind, result.txn_date) == ("income_recorded", "salary", JAN_1)

    december = await get_month_plan(db_session, user.id, today=date(2026, 12, 31))
    january = await get_month_plan(db_session, user.id, today=JAN_1)
    assert december.salary == january.salary == Decimal("35687")

    rows = await _load_month(
        db_session, user.id, date(2026, 12, 1), date(2026, 12, 31), date(2026, 11, 1), date(2026, 11, 30)
    )
    snapshot = build_snapshot(date(2026, 12, 1), date(2026, 12, 31), *rows, salary_tolerance_pct=0.05)
    assert snapshot.total_income == Decimal("35687")

    summary = await get_income_summary(db_session, user.id, today=date(2026, 12, 31))
    assert summary.month == Decimal("35687")


async def test_early_salary_forwarded_twice_counts_once(db_session):
    user = await _user(db_session)
    sms = _salary_sms("30-DEC-26", "DEC2026")
    await ingest_sms_transaction(db_session, user, sms, _NoLLM())
    second = await ingest_sms_transaction(db_session, user, sms, _NoLLM())
    assert second.outcome == "already_seen"
    assert len((await db_session.execute(select(Income))).scalars().all()) == 1


async def test_savings_follow_an_early_salary_but_spending_does_not(db_session):
    user = await _user(db_session)
    dec_31 = date(2026, 12, 31)
    assert await expense_date(db_session, user.id, "Savings", dec_31) == dec_31  # no early salary yet
    await _early_salary(db_session, user)
    assert await expense_date(db_session, user.id, "savings", dec_31) == JAN_1
    assert await expense_date(db_session, user.id, "Food", dec_31) == dec_31
    assert await expense_date(db_session, user.id, "Savings", date(2026, 12, 10)) == date(2026, 12, 10)


async def test_savings_transfer_sms_after_an_early_salary(db_session):
    user = await _user(db_session)
    db_session.add(OwnAccount(user_id=user.id, last4="4321", kind="savings"))
    await _early_salary(db_session, user)
    sms = "Rs.30,000.00 debited from A/c XX1234 on 31-12-26 and credited to A/c XX4321"
    result = await ingest_sms_transaction(db_session, user, sms, _NoLLM())
    assert (result.outcome, result.txn_date) == ("savings_transfer", JAN_1)
    # The bank transaction keeps its real date, so a re-forward is still caught.
    assert (await db_session.execute(select(Transaction))).scalar_one().txn_date == date(2026, 12, 31)
    again = await ingest_sms_transaction(db_session, user, sms, _NoLLM())
    assert again.outcome == "already_seen"


async def test_answering_savings_on_a_button_follows_the_early_salary(db_session):
    user = await _user(db_session)
    await _early_salary(db_session, user)
    txn = Transaction(
        user_id=user.id, raw_text="t", amount=Decimal("30000"), merchant="FAMILY", txn_date=date(2026, 12, 31)
    )
    db_session.add(txn)
    await db_session.flush()
    run = ReconciliationRun(
        user_id=user.id,
        transaction_id=txn.id,
        decision="ask_user",
        reasoning="?",
        confidence=Decimal("0.5"),
        status="open",
    )
    db_session.add(run)
    await db_session.commit()
    expense = await resolve_ask_user_answer(db_session, run.id, "Savings", user_id=user.id)
    assert isinstance(expense, Expense) and expense.txn_date == JAN_1


def test_reply_says_which_month_it_counts_for():
    assert "January 2027" in _next_month_reply(Decimal("35687"), "salary", JAN_1)
    assert "savings" in _next_month_reply(Decimal("30000"), None, JAN_1)

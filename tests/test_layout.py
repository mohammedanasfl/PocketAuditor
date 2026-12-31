"""app/layout.py: the shared look of every message, and the parts of the
messages that are easy to break."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from app.agent import RunSummary
from app.audit import _format_message, build_snapshot
from app.budgets import BudgetStatus, format_budgets_message
from app.income import get_income_summary
from app.layout import block, has_block, make_card, make_table, to_html
from app.models import Expense, Income, User
from app.month_plan import MonthPlan
from app.telegram.sending import edit, reply, send


def test_card_lines_up_values_and_shortens_long_names():
    card = make_card([("Amount", "Rs.90.00"), ("Paid to", "A VERY LONG MERCHANT NAME PVT LTD")])
    assert card.split("\n") == ["Amount   Rs.90.00", "Paid to  A VERY LONG MERCHANT NA…"]


def test_only_tables_are_fixed_width_and_everything_is_escaped():
    text = "M&S <1>\n" + block("a<b") + "\nend\n" + block("c")
    assert to_html(text) == "M&amp;S &lt;1&gt;\n<pre>a&lt;b</pre>\nend\n<pre>c</pre>"


def test_a_stray_fence_is_plain_text():
    assert not has_block("look ``` here")
    assert to_html("look ``` <here>") == "look ``` &lt;here&gt;"


async def test_messages_use_html_only_when_there_is_a_table():
    calls = []

    async def record(*args, **kwargs):
        calls.append(kwargs.get("parse_mode"))

    target = SimpleNamespace(reply_text=record, send_message=record, edit_message_text=record)
    for text in ("plain <text>", block("t")):
        await reply(target, text)
        await send(target, 1, text)
        await edit(target, text)
    assert calls == [None, None, None, "HTML", "HTML", "HTML"]


def test_budgets_fit_a_phone_and_show_percent_used():
    text = format_budgets_message([BudgetStatus("Entertainment", Decimal("40000"), Decimal("36000"))])
    assert "90%" in text
    assert max(len(line) for line in text.split("\n")) <= 38


async def test_income_shows_the_early_salary_on_its_own_line(db_session):
    user = User(telegram_chat_id=1)
    db_session.add(user)
    await db_session.commit()
    for day in (date(2026, 12, 1), date(2027, 1, 1)):
        db_session.add(Income(user_id=user.id, amount=Decimal("35000"), txn_date=day, raw_text=str(day), kind="salary"))
    await db_session.commit()
    summary = await get_income_summary(db_session, user.id, today=date(2026, 12, 31))
    text = " ".join(summary.as_message().split())
    assert "This year 35,000.00 For next month 35,000.00" in text
    assert "All time 70,000.00" in text


def test_plan_table_ends_with_money_left():
    zero = Decimal("0")
    plan = MonthPlan(
        date(2026, 12, 1),
        date(2026, 12, 31),
        date(2026, 12, 31),
        Decimal("35707"),
        zero,
        Decimal("30000"),
        zero,
        Decimal("2954.52"),
    )
    lines = plan.as_message().split("\n")
    assert lines[0] == "📅 December so far"
    assert any(line.split() == ["Money", "left", "2,752.48"] for line in lines)


def test_audit_lists_categories_biggest_first_without_savings():
    def spend(amount: str, category: str, day: date) -> Expense:
        return Expense(amount=Decimal(amount), category=category, txn_date=day)

    december = [spend("100", "Food", date(2026, 12, 2)), spend("900", "Shopping", date(2026, 12, 3))]
    december.append(spend("30000", "Savings", date(2026, 12, 1)))
    snapshot = build_snapshot(
        date(2026, 12, 1),
        date(2026, 12, 31),
        [],
        december,
        [spend("70", "Food", date(2026, 11, 2))],
        [],
        None,
        salary_tolerance_pct=0.05,
    )
    text = _format_message(snapshot, None)
    table = text[text.index("Spending by category") :]
    assert "Dec" in table and "Nov" in table and "70.00" in table
    assert table.index("Shopping") < table.index("Food")
    assert "Savings" not in table


def test_status_of_one_sms_and_of_several():
    assert RunSummary(auto_logged=1).status() == "Saved"
    assert RunSummary(asked_user=1).status() == "Needs your answer"
    assert RunSummary(auto_logged=2, errors=1).status() == "2 saved, 1 failed, will retry"
    assert "Waiting for your answer" in RunSummary(asked_user=1).as_reply()
    assert make_table(["A", "B"], [["x", "1"]]).startswith("A B")

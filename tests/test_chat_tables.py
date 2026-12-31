"""Chat answers show ordered tables built in code, not lists typed by the model."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import select

import app.telegram.handlers.messages as messages_module
from app.agent_core.chat import ChatReply, answer_chat
from app.agent_core.prompts import chat_system
from app.agent_core.tables import expenses_table
from app.layout import make_table, period_label
from app.models import Budget, ConversationMessage, Expense, Income, User
from app.timeutil import local_today
from tests.test_agent_core import ScriptedChatProvider, answer, calls

NOVEMBER = {"date_range": "custom", "custom_start": "2026-11-01", "custom_end": "2026-11-30"}


async def _user(session) -> User:
    user = User(telegram_chat_id=1)
    session.add(user)
    await session.commit()
    return user


async def _spend(session, user: User, day: date, amount: str, category: str = "Food", merchant: str | None = None):
    session.add(Expense(user_id=user.id, amount=Decimal(amount), category=category, merchant=merchant, txn_date=day))
    await session.commit()


async def _ask(session, user: User, tool: str, args: dict) -> tuple[ChatReply, dict]:
    provider = ScriptedChatProvider([calls((tool, args)), answer("Here you go.")])
    reply = await answer_chat(session, provider, user.id, "question")
    return reply, provider.seen_messages[1][-1].result


def test_columns_line_up_and_amounts_are_right_aligned():
    table = make_table(["Item", "Rs."], [["Tea", "30.00"], ["Ekart", "1,305.00"]], ["Total", "1,335.00"])
    assert table.split("\n") == [
        "Item       Rs.",
        "──────────────",
        "Tea      30.00",
        "Ekart 1,305.00",
        "──────────────",
        "Total 1,335.00",
    ]


async def test_last_5_spends_are_newest_first_across_months_without_savings(db_session):
    user = await _user(db_session)
    today = local_today()
    for days_ago in (40, 3, 20, 1, 10, 2):
        await _spend(db_session, user, today - timedelta(days=days_ago), f"{days_ago}", merchant=f"Shop{days_ago}")
    await _spend(db_session, user, today, "30000", category="Savings", merchant="MINE")

    reply, result = await _ask(db_session, user, "list_expenses", {"limit": 5})

    assert [e["merchant"] for e in result["expenses"]] == ["Shop1", "Shop2", "Shop3", "Shop10", "Shop20"]
    assert (result["shown"], result["total_matching"]) == (5, 6)
    [table] = reply.tables
    rows = [line for line in table.split("\n") if "Shop" in line]
    assert [row.split()[2] for row in rows] == ["Shop1", "Shop2", "Shop3", "Shop10", "Shop20"]
    assert "5 of 6" in table and "36.00" in table and "MINE" not in table


async def test_biggest_first_and_savings_only_when_asked(db_session):
    user = await _user(db_session)
    await _spend(db_session, user, date(2026, 11, 3), "50", merchant="Tea")
    await _spend(db_session, user, date(2026, 11, 1), "900", merchant="Shoes")
    await _spend(db_session, user, date(2026, 11, 2), "30000", category="Savings", merchant="MINE")

    _, result = await _ask(db_session, user, "list_expenses", {**NOVEMBER, "sort_by": "biggest"})
    assert [e["merchant"] for e in result["expenses"]] == ["Shoes", "Tea"]
    _, result = await _ask(db_session, user, "list_expenses", {**NOVEMBER, "category": "Savings"})
    assert [e["merchant"] for e in result["expenses"]] == ["MINE"]


async def test_a_long_list_shows_every_row_and_fits_a_phone(db_session):
    user = await _user(db_session)
    for day in range(1, 31):
        await _spend(db_session, user, date(2026, 11, day), "1234.50", "Entertainment", "A VERY LONG MERCHANT NAME")
    reply, _ = await _ask(db_session, user, "list_expenses", NOVEMBER)
    lines = reply.tables[0].split("\n")
    assert sum("1,234.50" in line for line in lines) == 30
    assert max(len(line) for line in lines) <= 38
    assert len(reply.as_html()) < 4096


async def test_spending_is_per_category_and_keeps_savings_apart(db_session):
    user = await _user(db_session)
    await _spend(db_session, user, date(2026, 11, 3), "100", "Food")
    await _spend(db_session, user, date(2026, 11, 4), "50", "Food")
    await _spend(db_session, user, date(2026, 11, 4), "400", "Shopping")
    await _spend(db_session, user, date(2026, 11, 4), "30000", "Savings")

    reply, result = await _ask(db_session, user, "get_spending", NOVEMBER)

    assert Decimal(result["total_spent"]) == 550
    assert Decimal(result["moved_to_savings_not_counted"]) == 30000
    table = reply.tables[0]
    assert table.index("Shopping") < table.index("Food") < table.index("550.00")
    assert "Savings" not in table


async def test_one_category_total_is_just_a_sentence(db_session):
    user = await _user(db_session)
    await _spend(db_session, user, date(2026, 11, 3), "100", "Food")
    reply, _ = await _ask(db_session, user, "get_spending", {**NOVEMBER, "category": "Food"})
    assert reply.tables == []


async def test_plan_balance_and_budget_tables(db_session):
    user = await _user(db_session)
    today = local_today()
    db_session.add(Income(user_id=user.id, amount=Decimal("1000"), txn_date=today, raw_text="s", kind="salary"))
    db_session.add(Budget(user_id=user.id, category="Food", monthly_limit=Decimal("500")))
    await _spend(db_session, user, today, "100", "Food")
    await _spend(db_session, user, today, "300", "Savings")

    plan, _ = await _ask(db_session, user, "get_month_plan", {})
    assert "Money left" in plan.tables[0] and "600.00" in plan.tables[0]
    balance, _ = await _ask(db_session, user, "get_balance", {"date_range": "today"})
    assert "900.00" in balance.tables[0] and "not counted as spending" in balance.tables[0]
    budgets, _ = await _ask(db_session, user, "get_budgets", {})
    assert "500.00" in budgets.tables[0]


async def test_no_table_next_to_a_yes_no_question_or_when_nothing_matches(db_session):
    user = await _user(db_session)
    empty, _ = await _ask(db_session, user, "list_expenses", {})
    assert empty.tables == []
    await _spend(db_session, user, local_today(), "100", "Food")
    provider = ScriptedChatProvider(
        [calls(("list_expenses", {})), calls(("set_budget", {"category": "Food", "monthly_limit": "9"})), answer("ok")]
    )
    reply = await answer_chat(db_session, provider, user.id, "q")
    assert reply.confirmations and reply.tables == []


async def test_the_table_is_remembered_for_follow_ups(db_session):
    user = await _user(db_session)
    await _spend(db_session, user, local_today(), "100", merchant="TeaStall")
    await _ask(db_session, user, "list_expenses", {})
    saved = (
        await db_session.execute(select(ConversationMessage).where(ConversationMessage.role == "assistant"))
    ).scalar_one()
    assert "TeaStall" in saved.text


def test_shop_names_cannot_break_the_html():
    html = ChatReply(text="a < b", tables=["M&S <b>"]).as_html()
    assert html == "a &lt; b\n\n<pre>M&amp;S &lt;b&gt;</pre>"


async def test_telegram_message_is_sent_as_html(db_session, monkeypatch):
    sent = []

    async def reply_text(text, **kwargs):
        sent.append((text, kwargs))

    async def fake_answer(*args):
        return ChatReply(text="Hi", tables=["T"])

    class _Session:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(messages_module, "SessionLocal", _Session)
    monkeypatch.setattr(messages_module, "answer_chat", fake_answer)
    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply_text), effective_chat=SimpleNamespace(id=1))
    context = SimpleNamespace(bot_data={"llm_provider": None}, bot=None)
    await messages_module.answer_chat_message(update, context, "hi")
    assert sent == [("Hi\n\n<pre>T</pre>", {"parse_mode": "HTML"})]


def test_the_model_is_given_exact_week_dates():
    prompt = chat_system(date(2026, 12, 31))  # a Thursday
    assert "This week: 2026-12-28 to 2026-12-31. Last week: 2026-12-21 to 2026-12-27." in prompt
    assert "2026-12-21 to 2026-12-31" in prompt
    assert "2026-12-18 to 2026-12-31" in prompt


def test_the_list_title_shows_the_period():
    row = Expense(amount=Decimal("5"), category="Food", txn_date=date(2026, 12, 3))
    table = expenses_table([row], 1, period_label(date(2026, 12, 1), date(2026, 12, 31)))
    assert table.startswith("Expenses, 01 Dec to 31 Dec\n")

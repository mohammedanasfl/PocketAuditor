"""The tables shown under a chat answer.

Built in plain code from the tool's own rows, never typed by the model: a
model retyping a list drops rows, loses the order or changes a number.
Telegram has no real tables, so these are lined up with spaces and sent in a
fixed-width block. Rows stay narrow enough for a phone screen.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.budgets import BudgetStatus
from app.models import Expense
from app.month_plan import MonthPlan
from app.query import QueryResult

_LINE = "─"


def money(amount: Decimal) -> str:
    return f"{amount:,.2f}"


def _short(text: str, width: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1] + "…"


def make_table(title: str, headers: list[str], rows: list[list[str]], footer: list[str] | None = None) -> str:
    """Line up the columns. The last column (the amount) is right-aligned."""
    every_row = [headers, *rows] + ([footer] if footer else [])
    widths = [max(len(row[i]) for row in every_row) for i in range(len(headers))]

    def line(row: list[str]) -> str:
        cells = [cell.ljust(width) for cell, width in zip(row[:-1], widths[:-1], strict=True)]
        return " ".join([*cells, row[-1].rjust(widths[-1])])

    divider = _LINE * (sum(widths) + len(widths) - 1)
    lines = [title, line(headers), divider, *[line(row) for row in rows]]
    if footer:
        lines += [divider, line(footer)]
    return "\n".join(lines)


def period_label(start: date, end: date) -> str:
    return f"{start:%d %b}" if start == end else f"{start:%d %b} to {end:%d %b}"


def expenses_table(expenses: list[Expense], total_count: int, period: str) -> str:
    """One row per expense, in the order given."""
    rows = [
        [
            f"{e.txn_date:%d %b}",
            _short(e.merchant or e.notes or "-", 11),
            _short(e.category, 9),
            money(e.amount),
        ]
        for e in expenses
    ]
    title = f"Expenses, {period}"
    if total_count > len(expenses):
        title += f" ({len(expenses)} of {total_count})"
    total = sum((e.amount for e in expenses), Decimal("0"))
    return make_table(title, ["Date", "Item", "Category", "Rs."], rows, ["Total", "", "", money(total)])


def spending_table(period: str, by_category: list[tuple[str, Decimal]], total: Decimal) -> str:
    """Spending per category, biggest first."""
    rows = [[_short(category, 16), money(amount)] for category, amount in by_category]
    return make_table(f"Spending, {period}", ["Category", "Rs."], rows, ["Total", money(total)])


def balance_table(result: QueryResult) -> str:
    rows = [["Income", money(result.net_income)], ["Spent", money(result.net_spend)]]
    if result.net_moved_to_savings > 0:
        rows.append(["Moved to savings*", money(result.net_moved_to_savings)])
    left = result.net_income - result.net_spend
    table = make_table(
        f"Balance, {period_label(result.start, result.end)}", ["", "Rs."], rows, ["Income - spent", money(left)]
    )
    if result.net_moved_to_savings > 0:
        table += "\n* not counted as spending"
    return table


def month_plan_table(plan: MonthPlan) -> str:
    rows = [["Salary", money(plan.salary)]]
    if plan.other_income > 0:
        rows.append(["Other income", money(plan.other_income)])
    if plan.moved_to_savings > 0:
        rows.append(["Moved to savings", money(-plan.moved_to_savings)])
    if plan.taken_back_from_savings > 0:
        rows.append(["Back from savings", money(plan.taken_back_from_savings)])
    rows.append(["Spent", money(-plan.spent)])
    title = f"Money, {period_label(plan.month_start, plan.today)}"
    return make_table(title, ["", "Rs."], rows, ["Money left", money(plan.money_left)])


def budgets_table(statuses: list[BudgetStatus]) -> str:
    rows = [[_short(s.category, 13), money(s.spent), money(s.monthly_limit)] for s in statuses]
    return make_table("Budgets this month", ["Category", "Spent", "Limit"], rows)

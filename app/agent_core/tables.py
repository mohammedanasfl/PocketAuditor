"""The tables shown under a chat answer.

Built in plain code from the tool's own rows, never typed by the model: a
model retyping a list drops rows, loses the order or changes a number. The look of
every table comes from app/layout.py.
"""

from __future__ import annotations

from decimal import Decimal

from app.budgets import BudgetStatus, budget_rows_table
from app.layout import make_table, money, period_label, short
from app.models import Expense
from app.month_plan import MonthPlan
from app.query import QueryResult


def _titled(title: str, table: str) -> str:
    return f"{title}\n{table}"


def expenses_table(expenses: list[Expense], total_count: int, period: str) -> str:
    """One row per expense, in the order given."""
    rows = [
        [
            f"{e.txn_date:%d %b}",
            short(e.merchant or e.notes or "-", 11),
            short(e.category, 9),
            money(e.amount),
        ]
        for e in expenses
    ]
    title = f"Expenses, {period}"
    if total_count > len(expenses):
        title += f" ({len(expenses)} of {total_count})"
    total = sum((e.amount for e in expenses), Decimal("0"))
    return _titled(title, make_table(["Date", "Item", "Category", "Rs."], rows, ["Total", "", "", money(total)]))


def spending_table(period: str, by_category: list[tuple[str, Decimal]], total: Decimal) -> str:
    """Spending per category, biggest first."""
    rows = [[short(category, 16), money(amount)] for category, amount in by_category]
    return _titled(f"Spending, {period}", make_table(["Category", "Rs."], rows, ["Total", money(total)]))


def balance_table(result: QueryResult) -> str:
    rows = [["Income", money(result.net_income)], ["Spent", money(result.net_spend)]]
    if result.net_moved_to_savings > 0:
        rows.append(["Moved to savings*", money(result.net_moved_to_savings)])
    left = result.net_income - result.net_spend
    table = make_table(["", "Rs."], rows, ["Income - spent", money(left)])
    table = _titled(f"Balance, {period_label(result.start, result.end)}", table)
    if result.net_moved_to_savings > 0:
        table += "\n* not counted as spending"
    return table


def month_plan_table(plan: MonthPlan) -> str:
    return _titled(f"Money, {period_label(plan.month_start, plan.today)}", plan.as_table())


def budgets_table(statuses: list[BudgetStatus]) -> str:
    return _titled("Budgets this month", budget_rows_table(statuses))

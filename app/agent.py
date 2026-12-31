"""The agent's decision loop: perceive -> compare -> decide -> act.

Deliberately imports only app.llm.base / app.schemas for the LLM side and
app.models for the DB side — never `anthropic` or `httpx` directly — so the
provider swap and unit tests (a scripted FakeProvider against aiosqlite)
stay cheap.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.categories import normalize_category
from app.config import settings
from app.layout import block, make_table
from app.llm.base import LLMDecisionError, LLMProvider
from app.merchant_memory import recall_merchant_category
from app.models import Expense, ReconciliationRun, Transaction
from app.privacy import redact
from app.salary_month import expense_date
from app.schemas import MatchDecision

logger = logging.getLogger(__name__)

_MAX_CANDIDATES = 3

# One lock per user: if /reconcile and the weekly cron run at the same time,
# the second waits for the first instead of both processing the same
# pending transactions. (The app runs as a single process, so an in-memory
# lock is enough.)
_user_locks: dict[UUID, asyncio.Lock] = {}


def lock_for(user_id: UUID) -> asyncio.Lock:
    if user_id not in _user_locks:
        _user_locks[user_id] = asyncio.Lock()
    return _user_locks[user_id]


@dataclass
class PendingQuestion:
    """An ask_user decision that needs a Telegram message sent. Returned to
    the caller rather than sent directly from here — keeps Telegram concerns
    out of the agent loop entirely."""

    transaction: Transaction
    run_id: UUID
    suggested_category: str | None
    reasoning: str


@dataclass
class RunSummary:
    auto_linked: int = 0
    auto_logged: int = 0
    asked_user: int = 0
    errors: int = 0
    pending_questions: list[PendingQuestion] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.auto_linked + self.auto_logged + self.asked_user + self.errors

    def as_message(self) -> str:
        if self.total == 0:
            return "Nothing to reconcile — you're all caught up."
        parts = [
            f"{self.auto_linked} matched",
            f"{self.auto_logged} auto-logged",
            f"{self.asked_user} needs your input",
        ]
        if self.errors:
            parts.append(f"{self.errors} failed")
        return ", ".join(parts)

    def as_reply(self) -> str:
        """The /reconcile result as a table (as_message is the one-line log)."""
        if self.total == 0:
            return self.as_message()
        rows = [
            ["Matched to an expense", str(self.auto_linked)],
            ["Saved as new", str(self.auto_logged)],
            ["Waiting for your answer", str(self.asked_user)],
        ]
        if self.errors:
            rows.append(["Failed, will retry", str(self.errors)])
        return "🔄 Transactions checked\n" + block(make_table(["Result", "Count"], rows, ["Total", str(self.total)]))

    def status(self) -> str:
        """Short text for one forwarded SMS, e.g. "Saved"."""
        counts = [
            (self.auto_linked, "Matched"),
            (self.auto_logged, "Saved"),
            (self.asked_user, "Needs your answer"),
            (self.errors, "Failed, will retry"),
        ]
        found = [(count, text) for count, text in counts if count > 0]
        if self.total == 1:
            return found[0][1]
        return ", ".join(f"{count} {text.lower()}" for count, text in found) or "Saved"


def transaction_to_dict(txn: Transaction) -> dict:
    return {
        "amount": str(txn.amount),
        "merchant": redact(txn.merchant) if txn.merchant else None,
        "txn_date": txn.txn_date.isoformat(),
        "raw_text": redact(txn.raw_text),
        "category_hint": txn.category_hint,
    }


def expense_to_dict(expense: Expense) -> dict:
    return {
        "id": str(expense.id),
        "amount": str(expense.amount),
        "category": expense.category,
        "merchant": expense.merchant,
        "txn_date": expense.txn_date.isoformat(),
        "notes": expense.notes,
    }


async def find_candidates(session: AsyncSession, user_id: UUID, txn: Transaction) -> list[Expense]:
    """Up to 3 not-yet-linked expenses within an amount/date window, closest
    first. Excluding already-linked expenses is what stops one expense
    absorbing two transactions."""
    tolerance = txn.amount * Decimal(str(settings.candidate_amount_tolerance_pct))
    amount_low = txn.amount - tolerance
    amount_high = txn.amount + tolerance
    window = timedelta(days=settings.candidate_date_window_days)
    date_low = txn.txn_date - window
    date_high = txn.txn_date + window

    stmt = select(Expense).where(
        Expense.user_id == user_id,
        Expense.linked_transaction_id.is_(None),
        Expense.amount.between(amount_low, amount_high),
        Expense.txn_date.between(date_low, date_high),
    )
    result = await session.execute(stmt)
    candidates = list(result.scalars().all())

    def sort_key(expense: Expense) -> tuple[Decimal, int]:
        amount_delta = abs(expense.amount - txn.amount)
        date_delta = abs((expense.txn_date - txn.txn_date).days)
        return (amount_delta, date_delta)

    candidates.sort(key=sort_key)
    return candidates[:_MAX_CANDIDATES]


async def find_recent_duplicate_expense(session: AsyncSession, user_id: UUID, txn: Transaction) -> Expense | None:
    """Same merchant + same amount within duplicate_charge_window_days of an
    EXISTING expense — unlike find_candidates, this checks every expense
    (not just unlinked ones), since a duplicate SMS for something already
    logged is still a duplicate. Only meaningful when txn.merchant is set;
    callers must not call this for a merchant-less transaction."""
    assert txn.merchant is not None  # callers only invoke this when txn.merchant is truthy
    window = timedelta(days=settings.duplicate_charge_window_days)
    stmt = select(Expense).where(
        Expense.user_id == user_id,
        func.lower(Expense.merchant) == txn.merchant.strip().lower(),
        Expense.amount == txn.amount,
        Expense.txn_date >= txn.txn_date - window,
        Expense.txn_date <= txn.txn_date + window,
    )
    result = await session.execute(stmt)
    return result.scalars().first()


def _apply_guard(decision: MatchDecision, candidate_ids: set[str], txn: Transaction) -> MatchDecision:
    """Enforce conservatism in code, not just via the prompt — a 7B model
    will not reliably obey a prompt-only rule. Downgrades auto_link/auto_log
    to ask_user when:
    - confidence is below threshold;
    - the model names a matched_expense_id that wasn't actually among the
      candidates offered (treated as a hallucination);
    - a photo-sourced transaction has no user-provided category_hint — a
      receipt photo with no caption and an unfamiliar merchant (e.g. a
      personal name from a P2P transfer) is exactly the ambiguous case that
      should ask rather than let the model guess a category;
    - auto_log's suggested_category doesn't match one of the canonical
      CATEGORIES (case-insensitively) and there's no category_hint to fall
      back on — an SMS merchant can be perfectly recognizable (e.g. "MUTHU
      SUPER MARKET") while the model still invents an uncontrolled category
      string ("Groceries", "Food & Dining") that /setbudget and /budgets can
      never match, silently making that spend invisible to the budget it
      should count against.
    ask_user decisions pass through untouched — they're already the
    conservative choice."""
    if decision.action == "ask_user":
        return decision

    guard_note: str | None = None
    if decision.confidence < settings.confidence_threshold:
        guard_note = f"confidence {decision.confidence:.2f} below threshold {settings.confidence_threshold}"
    elif decision.action == "auto_link" and (
        decision.matched_expense_id is None or str(decision.matched_expense_id) not in candidate_ids
    ):
        guard_note = "matched_expense_id was not among the candidates offered"
    elif decision.action == "auto_log" and not txn.category_hint:
        if txn.source == "photo":
            guard_note = "photo transaction has no category hint — asking instead of guessing"
        elif normalize_category(decision.suggested_category or "") is None:
            guard_note = (
                f"suggested category {decision.suggested_category!r} isn't one of the known "
                "categories — asking instead of guessing"
            )

    if guard_note is None:
        return decision

    logger.info("guard fired: %s (was %s)", guard_note, decision.action)
    return MatchDecision(
        action="ask_user",
        matched_expense_id=None,
        suggested_category=decision.suggested_category,
        confidence=decision.confidence,
        reasoning=f"{decision.reasoning} [downgraded to ask_user: {guard_note}]",
    )


def _apply_duplicate_guard(decision: MatchDecision, duplicate: Expense | None) -> MatchDecision:
    """A same-merchant, same-amount expense within duplicate_charge_window_days
    is often a double-debit, not two separate purchases — downgrade an
    auto_link/auto_log to ask_user regardless of confidence so the user can
    confirm it's real. Same style as _apply_guard: rebuild the decision, log
    and note why. ask_user decisions are already conservative and pass through
    untouched, same as _apply_guard."""
    if decision.action == "ask_user" or duplicate is None:
        return decision

    guard_note = (
        f"possible duplicate of an existing Rs.{duplicate.amount} expense "
        f"on {duplicate.txn_date} ({duplicate.merchant})"
    )
    logger.info("guard fired: %s (was %s)", guard_note, decision.action)
    return MatchDecision(
        action="ask_user",
        matched_expense_id=None,
        suggested_category=decision.suggested_category,
        confidence=decision.confidence,
        reasoning=f"{decision.reasoning} [downgraded to ask_user: {guard_note}]",
    )


def _apply_category_hint(decision: MatchDecision, txn: Transaction) -> MatchDecision:
    """A category_hint is the user's explicit choice (e.g. from a receipt
    photo's caption) — trust it over whatever category the model guessed,
    same "guard in code, don't just hope the prompt used it" reasoning as
    _apply_guard. Only touches auto_log; auto_link uses the matched
    expense's own category, and ask_user is already deferring to the user."""
    if decision.action != "auto_log" or not txn.category_hint:
        return decision
    if decision.suggested_category == txn.category_hint:
        return decision
    return MatchDecision(
        action=decision.action,
        matched_expense_id=decision.matched_expense_id,
        suggested_category=txn.category_hint,
        confidence=decision.confidence,
        reasoning=decision.reasoning,
    )


def _normalize_auto_log_category(decision: MatchDecision) -> MatchDecision:
    """Once auto_log has passed _apply_guard, its suggested_category is
    guaranteed to normalize to one of the canonical CATEGORIES (or to have
    come from category_hint, which is already canonical) — this just fixes
    up casing so the ledger is consistent with /setbudget and the ask_user
    buttons, e.g. a model-returned "food" becomes "Food"."""
    if decision.action != "auto_log" or not decision.suggested_category:
        return decision
    normalized = normalize_category(decision.suggested_category)
    if normalized is None or normalized == decision.suggested_category:
        return decision
    return MatchDecision(
        action=decision.action,
        matched_expense_id=decision.matched_expense_id,
        suggested_category=normalized,
        confidence=decision.confidence,
        reasoning=decision.reasoning,
    )


async def act_on_decision(
    session: AsyncSession, user_id: UUID, txn: Transaction, decision: MatchDecision
) -> PendingQuestion | None:
    now = datetime.now(UTC)

    if decision.action == "auto_link":
        expense = await session.get(Expense, decision.matched_expense_id)
        # _apply_guard already confirmed matched_expense_id was among the
        # candidates queried from the DB moments ago, so it's guaranteed to
        # still resolve here.
        assert expense is not None
        expense.linked_transaction_id = txn.id
        txn.status = "processed"
        run_status = "resolved"
        resolved_at = now
    elif decision.action == "auto_log":
        category = decision.suggested_category or "Uncategorized"
        expense = Expense(
            user_id=user_id,
            amount=txn.amount,
            category=category,
            merchant=txn.merchant,
            txn_date=await expense_date(session, user_id, category, txn.txn_date),
            linked_transaction_id=txn.id,
            created_via="auto_log",
        )
        session.add(expense)
        txn.status = "processed"
        run_status = "resolved"
        resolved_at = now
    else:  # ask_user — transaction stays 'pending' until the user answers
        run_status = "open"
        resolved_at = None

    run = ReconciliationRun(
        user_id=user_id,
        transaction_id=txn.id,
        decision=decision.action,
        reasoning=decision.reasoning,
        confidence=Decimal(str(round(decision.confidence, 2))),
        status=run_status,
        resolved_at=resolved_at,
    )
    session.add(run)
    await session.commit()  # per-transaction commit: one bad decision can't roll back the rest of the batch

    if decision.action == "ask_user":
        return PendingQuestion(
            transaction=txn,
            run_id=run.id,
            suggested_category=decision.suggested_category,
            reasoning=decision.reasoning,
        )
    return None


async def reconcile_user(session: AsyncSession, provider: LLMProvider, user_id: UUID) -> RunSummary:
    """Run the full perceive -> compare -> decide -> act loop over every
    pending transaction for one user. A single transaction's LLM failure is
    recorded and skipped rather than aborting the whole run. Only one run per
    user at a time (see _user_locks)."""
    async with lock_for(user_id):
        return await _reconcile_user_locked(session, provider, user_id)


async def _reconcile_user_locked(session: AsyncSession, provider: LLMProvider, user_id: UUID) -> RunSummary:
    summary = RunSummary()

    stmt = (
        select(Transaction)
        .where(Transaction.user_id == user_id, Transaction.status == "pending")
        .order_by(Transaction.created_at)
    )
    result = await session.execute(stmt)
    transactions = list(result.scalars().all())

    # A transaction we already asked about stays 'pending' until the user
    # taps a button. Don't ask about it again on every run.
    already_asked = set(
        (
            await session.execute(
                select(ReconciliationRun.transaction_id).where(
                    ReconciliationRun.user_id == user_id, ReconciliationRun.status == "open"
                )
            )
        )
        .scalars()
        .all()
    )
    transactions = [txn for txn in transactions if txn.id not in already_asked]
    logger.info("reconcile_user: user=%s — %d pending transaction(s)", user_id, len(transactions))

    for txn in transactions:
        candidates = await find_candidates(session, user_id, txn)
        candidate_dicts = [expense_to_dict(expense) for expense in candidates]
        candidate_ids = {c["id"] for c in candidate_dicts}

        remembered_category = None
        if txn.merchant and not txn.category_hint:
            remembered_category = await recall_merchant_category(session, user_id, txn.merchant)

        if not candidates and remembered_category:
            # Already canonical and fully trusted (learned from a past
            # ask_user answer, not a model guess) — skip the LLM call and the
            # model-trust guards entirely (_apply_guard/_apply_category_hint/
            # _normalize_auto_log_category), since those exist to second-guess
            # the model, not a deterministic memory lookup. Still runs through
            # the duplicate-charge guard below — memory doesn't rule that out.
            decision = MatchDecision(
                action="auto_log",
                matched_expense_id=None,
                suggested_category=remembered_category,
                confidence=1.0,
                reasoning=f"Remembered category for merchant '{txn.merchant}' from a previous manual choice.",
            )
            duplicate = await find_recent_duplicate_expense(session, user_id, txn)
            decision = _apply_duplicate_guard(decision, duplicate)
        else:
            try:
                decision = await provider.decide_match(transaction_to_dict(txn), candidate_dicts)
            except LLMDecisionError as exc:
                logger.warning("txn=%s: provider error, skipping (%s)", txn.id, exc)
                summary.errors += 1
                continue

            duplicate = await find_recent_duplicate_expense(session, user_id, txn) if txn.merchant else None
            decision = _apply_guard(decision, candidate_ids, txn)
            decision = _apply_duplicate_guard(decision, duplicate)
            decision = _apply_category_hint(decision, txn)
            decision = _normalize_auto_log_category(decision)
        pending = await act_on_decision(session, user_id, txn, decision)
        logger.info(
            "txn=%s: decision=%s confidence=%.2f candidates=%d",
            txn.id,
            decision.action,
            decision.confidence,
            len(candidate_dicts),
        )

        if decision.action == "auto_link":
            summary.auto_linked += 1
        elif decision.action == "auto_log":
            summary.auto_logged += 1
        else:
            summary.asked_user += 1
            if pending is not None:
                summary.pending_questions.append(pending)

    logger.info("reconcile_user: user=%s finished — %s", user_id, summary.as_message())
    return summary

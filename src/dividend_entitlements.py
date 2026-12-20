"""Resolve cash payments to explicitly reported, unambiguous entitlements."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from .parse_ibkr import CashTransaction, DividendAccrual

DIVIDEND_TYPES = {"Dividends", "Payment In Lieu Of Dividends"}
PaymentKey = tuple[date, str, str, str, str, str]


def payment_key(tx: CashTransaction) -> PaymentKey:
    return (
        tx.settle_date,
        tx.currency,
        tx.action_id,
        tx.conid,
        tx.model,
        tx.ex_date.isoformat() if tx.ex_date else "",
    )


def _group_identifiers(
    transactions: list[CashTransaction],
) -> tuple[str, str, str, date | None]:
    def unique_identifier[T](field: str, values: Iterable[T | None]) -> T | None:
        present = {value for value in values if value}
        if len(present) > 1:
            tx = transactions[0]
            raise ValueError(
                f"Conflicting {field} in cash transactions for "
                f"{tx.isin} on {tx.settle_date} ({tx.currency})"
            )
        return next(iter(present), None)

    return (
        unique_identifier("actionID", (t.action_id for t in transactions)) or "",
        unique_identifier("conid", (t.conid for t in transactions)) or "",
        unique_identifier("model", (t.model for t in transactions)) or "",
        unique_identifier("exDate", (t.ex_date for t in transactions)),
    )


def _matching_accruals(
    transactions: list[CashTransaction], accruals: list[DividendAccrual]
) -> set[DividendAccrual]:
    tx = transactions[0]
    action_id, conid, model, ex_date = _group_identifiers(transactions)
    adjustments = [
        t
        for t in transactions
        if (t.tx_type == "Withholding Tax" and t.amount > 0)
        or (t.tx_type in DIVIDEND_TYPES and t.amount < 0)
    ]
    candidates = []
    for accrual in accruals:
        if accrual.isin != tx.isin or accrual.model != model:
            continue
        if conid and accrual.conid != conid:
            continue
        if action_id and accrual.action_id and action_id != accrual.action_id:
            continue
        if ex_date and accrual.ex_date != ex_date:
            continue
        shared_action = bool(action_id and action_id == accrual.action_id)
        if any(
            not ((t.action_id and t.action_id == accrual.action_id) or t.ex_date)
            for t in adjustments
        ):
            continue
        if not (shared_action or ex_date or accrual.pay_date == tx.settle_date):
            continue
        candidates.append(accrual)

    income = [t for t in transactions if t.tx_type in DIVIDEND_TYPES]
    same_currency = [a for a in candidates if a.currency == tx.currency]
    # Tax can be booked in another currency, but only an unambiguous entitlement
    # can supply its quantity. Never use currency to alter the entitlement itself.
    if income or same_currency:
        candidates = same_currency
    # Po and Re corroborate one entitlement when only the gross sign differs.
    return {replace(a, gross_amount=abs(a.gross_amount)) for a in candidates}


def reconcile_income_groups(
    income_txs: list[CashTransaction], accruals: list[DividendAccrual]
) -> dict[PaymentKey, list[CashTransaction]]:
    """Reconcile same-day, same-currency income matching one unambiguous accrual.

    IBKR can omit optional identifiers such as exDate or actionID on part of a
    split payout (e.g. dividend plus payment in lieu) or on a duplicate row.
    Merging unambiguous single-accrual groups before gross validation lets split
    payouts sum to the accrual while duplicates fail gross validation.
    """
    raw_groups: dict[PaymentKey, list[CashTransaction]] = {}
    for tx in income_txs:
        raw_groups.setdefault(payment_key(tx), []).append(tx)

    counts = Counter(key[:2] for key in raw_groups)
    reconciled: dict[PaymentKey, list[CashTransaction]] = {}
    by_entitlement: dict[tuple[date, DividendAccrual], list[CashTransaction]] = {}
    for key, txs in raw_groups.items():
        if counts[key[:2]] > 1:
            candidates = _matching_accruals(txs, accruals)
            if len(candidates) == 1:
                (entitlement,) = candidates
                by_entitlement.setdefault((key[0], entitlement), []).extend(txs)
                continue
        # A withholding row may still supply a missing identifier.
        reconciled[key] = txs

    for (day, entitlement), txs in by_entitlement.items():
        action, conid, model, ex_date = _group_identifiers(txs)
        key = (
            day,
            entitlement.currency,
            action,
            conid,
            model,
            ex_date.isoformat() if ex_date else "",
        )
        reconciled.setdefault(key, []).extend(txs)

    return reconciled


def linked_income_keys(
    tax: CashTransaction, income_keys: set[PaymentKey]
) -> list[PaymentKey]:
    """Return the income payments, in any currency, a withholding row belongs to.

    IBKR may omit the exDate or actionID on the tax row, so rows on the same
    date link when no identifier reported by both differs. Refunds can land on
    a new dividend's date and therefore need a shared action ID or ex-date.
    """
    key = payment_key(tax)
    if key in income_keys:
        return [key]
    linked = []
    for income in sorted(income_keys):
        if income[0] != key[0]:
            continue
        # Identifiers: action ID, conid, model, ex-date.
        pairs = list(zip(key[2:], income[2:], strict=True))
        if any(ours and theirs and ours != theirs for ours, theirs in pairs):
            continue
        shared_action = bool(key[2]) and key[2] == income[2]
        shared_ex_date = bool(key[5]) and key[5] == income[5]
        if tax.amount > 0 and not (shared_action or shared_ex_date):
            continue
        linked.append(income)
    return linked


def match_entitlement(
    transactions: list[CashTransaction], accruals: list[DividendAccrual]
) -> DividendAccrual:
    tx = transactions[0]
    context = f"{tx.isin} on {tx.settle_date.isoformat()} ({tx.currency})"
    entitlements = _matching_accruals(transactions, accruals)
    if len(entitlements) != 1:
        reason = "Missing" if not entitlements else "Ambiguous"
        raise ValueError(
            f"{reason} dividend entitlement for {context}. Include Change in "
            "Dividend Accruals with quantity, exDate, payDate, grossAmount, "
            "ISIN, currency and matching identifiers; reconcile corrections "
            "before generating the statement."
        )
    (entitlement,) = entitlements
    income = [t for t in transactions if t.tx_type in DIVIDEND_TYPES]
    if income:
        gross = sum((Decimal(str(t.amount)) for t in income), Decimal(0))
        cents = Decimal("0.01")
        if abs(gross).quantize(cents, rounding=ROUND_HALF_UP) != abs(
            entitlement.gross_amount
        ).quantize(cents, rounding=ROUND_HALF_UP):
            raise ValueError(
                f"Dividend gross amount does not match the accrual for {context}; "
                "reconcile split payments, cancellations or corrections."
            )
    return entitlement

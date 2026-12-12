"""Resolve cash payments to explicitly reported, unambiguous entitlements."""

from collections.abc import Iterable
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

    def unique_identifier[T](field: str, values: Iterable[T | None]) -> T | None:
        present = {value for value in values if value}
        if len(present) > 1:
            raise ValueError(f"Conflicting {field} in cash transactions for {context}")
        return next(iter(present), None)

    conid = unique_identifier("conid", (t.conid for t in transactions))
    action_id = unique_identifier("actionID", (t.action_id for t in transactions))
    model = unique_identifier("model", (t.model for t in transactions))
    ex_date = unique_identifier("exDate", (t.ex_date for t in transactions))
    adjustments = [
        t
        for t in transactions
        if (t.tx_type == "Withholding Tax" and t.amount > 0)
        or (t.tx_type in DIVIDEND_TYPES and t.amount < 0)
    ]
    candidates = []
    for accrual in accruals:
        if accrual.isin != tx.isin or accrual.model != (model or ""):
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

    # Po and Re are accrual lifecycle records, not extra shares or cash income.
    # Accept corroborating records only; conflicting corrections must be resolved.
    entitlements = {
        (
            a.quantity,
            a.ex_date,
            a.pay_date,
            abs(a.gross_amount),
            a.currency,
            a.conid,
            a.model,
            a.action_id,
        )
        for a in candidates
    }
    if len(entitlements) != 1:
        reason = "Missing" if not entitlements else "Ambiguous"
        raise ValueError(
            f"{reason} dividend entitlement for {context}. Include Change in "
            "Dividend Accruals with quantity, exDate, payDate, grossAmount, "
            "ISIN, currency and matching identifiers; reconcile corrections "
            "before generating the statement."
        )
    entitlement = candidates[0]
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

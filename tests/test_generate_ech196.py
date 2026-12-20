"""Tests for eCH-196 XML generation (src/generate_ech196.py)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from src.generate_ech196 import (
    NS,
    _chf,
    _exchange_rate,
    _fx_to_chf,
    _security_category,
    _security_type,
    build,
    serialize,
)

YEAR_END = date(2025, 12, 31)


def _q(tag: str) -> str:
    return f"{{{NS}}}{tag}"


class TestChfFormatting:
    def test_two_decimal_places(self):
        assert _chf(3000) == "3000.00"

    def test_half_up_rounding(self):
        assert _chf(1.005) == "1.01"
        assert _chf(2.675) == "2.68"


class TestExchangeRateFormatting:
    @pytest.mark.parametrize(
        ("rate", "expected"),
        [
            (1.0, "1.0"),
            (1 / 1.074, "0.931099"),
            # IDR-sized rates keep significant digits and never use exponents.
            (4.75e-05, "0.0000475"),
            (1 / 17000, "0.0000588235"),
            (125.5, "125.5"),
        ],
    )
    def test_formats_as_plain_decimal(self, rate, expected):
        assert _exchange_rate(rate) == expected


class TestFxToChf:
    def test_chf_is_identity(self, fx_rates):
        assert _fx_to_chf("CHF", YEAR_END, fx_rates) == Decimal(1)

    def test_chf_needs_no_conversion_rates(self):
        assert _fx_to_chf("CHF", YEAR_END, {}) == Decimal(1)

    def test_eur_to_chf_is_reciprocal(self, fx_rates):
        # EUR->CHF = 1 / (CHF->EUR) = 1 / 1.074
        assert _fx_to_chf("EUR", YEAR_END, fx_rates) == Decimal(1) / Decimal("1.074")

    def test_usd_to_chf_via_eur(self, fx_rates):
        # USD->CHF = (USD->EUR) / (CHF->EUR)
        assert _fx_to_chf("USD", YEAR_END, fx_rates) == (
            Decimal("0.85135") / Decimal("1.074")
        )

    def test_walks_back_to_earlier_rate(self):
        rates = {(date(2025, 12, 29), "CHF", "EUR"): 1.07}
        # Query on the 31st; nearest earlier rate within 5 days is the 29th.
        assert _fx_to_chf("EUR", date(2025, 12, 31), rates) == (
            Decimal(1) / Decimal("1.07")
        )

    def test_missing_chf_rate_raises(self):
        with pytest.raises(ValueError):
            _fx_to_chf("EUR", YEAR_END, {})

    def test_missing_foreign_rate_raises(self, fx_rates):
        with pytest.raises(ValueError):
            _fx_to_chf("GBP", YEAR_END, fx_rates)


class TestSecurityClassification:
    def _pos(self, sub_category="ETF", description="FUND"):
        from src.parse_ibkr import OpenPosition

        return OpenPosition(
            isin="X",
            symbol="S",
            description=description,
            currency="EUR",
            fx_rate_to_base=1.0,
            quantity=1,
            mark_price=1,
            position_value=1,
            issuer_country_code="IE",
            report_date=YEAR_END,
            sub_category=sub_category,
        )

    def test_etf_maps_to_fund(self):
        assert _security_category(self._pos(sub_category="ETF")) == "FUND"

    def test_stock_maps_to_share(self):
        assert _security_category(self._pos(sub_category="STK")) == "SHARE"

    def test_accumulation_detected(self):
        assert (
            _security_type(self._pos(description="MSCI WORLD ACC"))
            == "FUND.ACCUMULATION"
        )

    def test_distribution_detected(self):
        assert (
            _security_type(self._pos(description="MSCI WORLD DIST"))
            == "FUND.DISTRIBUTION"
        )

    def test_unknown_defaults_to_accumulation(self):
        with pytest.warns(UserWarning):
            assert (
                _security_type(self._pos(description="SOME FUND"))
                == "FUND.ACCUMULATION"
            )

    def test_share_category_has_no_fund_security_type(self):
        # Stocks use the SHARE.* enumeration, not FUND.ACCUMULATION/DISTRIBUTION.
        # "APPLE INC" would previously match the " INC" substring heuristic and
        # be mislabeled as a distributing fund despite being a plain stock.
        pos = self._pos(sub_category="STK", description="APPLE INC")
        assert _security_type(pos) is None

    def test_word_boundary_avoids_false_positive(self):
        # "INCORPORATED" contains "INC" as a substring but not as a whole word;
        # the old `" INC" in text` heuristic misclassified this as DIST.
        pos = self._pos(description="GLOBAL INCORPORATED FUND")
        with pytest.warns(UserWarning):
            assert _security_type(pos) == "FUND.ACCUMULATION"


class TestBuild:
    def test_root_metadata(self, data):
        root = build(data)
        assert root.tag == _q("taxStatement")
        assert root.get("canton") == "ZH"
        assert root.get("taxPeriod") == "2025"
        assert root.get("periodFrom") == "2025-01-01"
        assert root.get("periodTo") == "2025-12-31"

    def test_security_value_uses_year_end_rate(self, data):
        root = build(data)
        tax_value = root.find(
            f"{_q('listOfSecurities')}/{_q('depot')}/{_q('security')}/{_q('taxValue')}"
        )
        assert tax_value is not None
        # 3000 EUR * (1/1.074) CHF/EUR
        assert float(tax_value.get("value")) == pytest.approx(3000 / 1.074, abs=0.01)

    def test_eur_chf_override_changes_valuation(self, data):
        root = build(data, eur_chf_override=0.90)
        tax_value = root.find(
            f"{_q('listOfSecurities')}/{_q('depot')}/{_q('security')}/{_q('taxValue')}"
        )
        # 3000 EUR * 0.90 = 2700.00 CHF
        assert float(tax_value.get("value")) == pytest.approx(2700.00, abs=0.01)

    @pytest.mark.parametrize(
        ("currency", "balance", "expected"),
        [("EUR", 101, "94.44"), ("USD", 202, "94.44"), ("CHF", 101, "101.00")],
    )
    def test_override_preserves_half_cent_valuations(
        self, data, currency, balance, expected
    ):
        position = data.positions[0]
        position.currency = currency
        position.position_value = balance
        data.fx_rates = {(YEAR_END, "USD", "EUR"): Decimal("0.5")}

        root = build(data, eur_chf_override=Decimal("0.935"))

        assert root.get("totalTaxValue") == expected

    def test_mixed_listings_round_the_combined_chf_value_once(self, data):
        from dataclasses import replace

        eur = replace(data.positions[0], position_value=Decimal("50"))
        chf = replace(eur, currency="CHF", position_value=Decimal("1.95"))
        data.positions = [eur, chf]

        root = build(data, eur_chf_override=Decimal("0.9311"))

        assert root.get("totalTaxValue") == "48.51"

    def test_eur_chf_override_does_not_mutate_input(self, data):
        original_rates = dict(data.fx_rates)

        build(data, eur_chf_override=0.90)

        assert data.fx_rates == original_rates

    def test_valuation_override_does_not_change_payment_date_rates(self, data):
        from dataclasses import replace

        from src.parse_ibkr import CashTransaction

        from .conftest import with_dividend_accruals

        data.positions.append(replace(data.positions[0], currency="USD"))
        data.cash_transactions = [
            CashTransaction(
                YEAR_END,
                "EUR",
                1.0,
                100,
                "Dividends",
                "",
                data.positions[0].isin,
                "TEST",
            ),
            CashTransaction(
                YEAR_END,
                "USD",
                0.85,
                -15,
                "Withholding Tax",
                "",
                data.positions[0].isin,
                "TEST",
            ),
            CashTransaction(
                YEAR_END, "EUR", 1.0, 10, "Broker Interest Received", "", "", ""
            ),
            CashTransaction(
                YEAR_END, "USD", 0.85, -5, "Broker Interest Paid", "", "", ""
            ),
        ]

        data = with_dividend_accruals(data)
        original = build(data)
        overridden = build(data, eur_chf_override=0.5)

        assert original.get("totalTaxValue") != overridden.get("totalTaxValue")
        assert original.get("totalGrossRevenueB") == overridden.get(
            "totalGrossRevenueB"
        )
        assert [p.attrib for p in original.iter(_q("payment"))] == [
            p.attrib for p in overridden.iter(_q("payment"))
        ]
        assert original.find(_q("listOfSecurities")).get("totalLumpSumTaxCredit") == (
            overridden.find(_q("listOfSecurities")).get("totalLumpSumTaxCredit")
        )

    def test_override_does_not_supply_a_missing_income_rate(self, data):
        from dataclasses import replace

        data.cash_transactions = [
            replace(data.cash_transactions[0], settle_date=YEAR_END, currency="EUR")
        ]
        data.fx_rates = {}

        with pytest.raises(ValueError, match="No CHF"):
            build(data, eur_chf_override=0.9)

    @pytest.mark.parametrize("rate", [0, -1, float("inf"), float("nan")])
    def test_invalid_valuation_override_is_rejected(self, data, rate):
        with pytest.raises(ValueError, match="finite and positive"):
            build(data, eur_chf_override=rate)

    def test_chf_holdings_and_interest_work_without_fx(self, data):
        from dataclasses import replace

        data.positions = [replace(data.positions[0], currency="CHF")]
        data.fx_rates = {}

        root = build(data)

        assert root.get("totalTaxValue") == "3000.00"
        assert root.get("totalGrossRevenueB") == "2.85"

    def test_foreign_bank_withholding_is_annotated_at_each_transaction_date(
        self, account, eur_position, fx_rates
    ):
        from src.parse_ibkr import CashTransaction, IBKRData

        first_date = date(2025, 3, 1)
        second_date = date(2025, 9, 1)
        withholding = [
            CashTransaction(
                first_date, "EUR", 1.0, -10.0, "Withholding Tax", "", "", ""
            ),
            CashTransaction(
                second_date, "EUR", 1.0, -10.0, "Withholding Tax", "", "", ""
            ),
        ]
        fx = dict(fx_rates)
        fx[(first_date, "CHF", "EUR")] = 1.0
        fx[(second_date, "CHF", "EUR")] = 2.0
        data = IBKRData(account, [eur_position], withholding, fx)

        with pytest.warns(UserWarning, match="annotations only"):
            root = build(data)

        # 10 EUR * 1 CHF/EUR + 10 EUR * 0.5 CHF/EUR
        payments = root.findall(
            f"{_q('listOfBankAccounts')}/{_q('bankAccount')}/{_q('payment')}"
        )
        assert "10.00 EUR (10.00 CHF)" in payments[0].get("name")
        assert "10.00 EUR (5.00 CHF)" in payments[1].get("name")
        assert root.get("totalWithHoldingTaxClaim") == "0.00"
        assert root.get("totalGrossRevenueB") == "0.00"

    def test_bank_accounts_precede_securities(self, data):
        root = build(data)
        children = [c.tag for c in root]
        assert (
            _q("listOfBankAccounts") in children
        ), "cash interest should produce a bank account"
        assert children.index(_q("listOfBankAccounts")) < children.index(
            _q("listOfSecurities")
        )

    def test_broker_interest_paid_becomes_liability(
        self, account, eur_position, fx_rates
    ):
        from src.parse_ibkr import CashTransaction, IBKRData

        debit_interest = CashTransaction(
            settle_date=date(2025, 3, 5),
            currency="USD",
            fx_rate_to_base=0.85,
            amount=-0.15,
            tx_type="Broker Interest Paid",
            description="USD DEBIT INT FOR FEB-2025",
            isin="",
            symbol="",
        )
        fx = dict(fx_rates)
        fx[(date(2025, 3, 5), "USD", "EUR")] = 0.86
        fx[(date(2025, 3, 5), "CHF", "EUR")] = 1.07
        data = IBKRData(
            account=account,
            positions=[eur_position],
            cash_transactions=[debit_interest],
            fx_rates=fx,
        )
        root = build(data)

        liabilities = root.find(_q("listOfLiabilities"))
        assert (
            liabilities is not None
        ), "debit interest should produce a listOfLiabilities section"
        payment = liabilities.find(f"{_q('liabilityAccount')}/{_q('payment')}")
        assert payment is not None
        assert float(payment.get("grossRevenueB")) > 0

        # Debt interest is an expense, not income — it must NOT be folded into
        # the document's totalGrossRevenueB (which is income-only per XSD).
        assert root.get("totalGrossRevenueB") == "0.00"

        children = [c.tag for c in root]
        assert children.index(_q("listOfLiabilities")) < children.index(
            _q("listOfSecurities")
        )

    def test_no_liabilities_section_when_no_debit_interest(self, data):
        root = build(data)
        assert root.find(_q("listOfLiabilities")) is None

    def test_doc_id_embeds_date_and_seq(self, data):
        root = build(data)
        doc_id = root.get("id")
        # BEIL2 §2.1 layout: CH + clearing(5) + docpage(2) + account(14) + date(8) + seq(2)
        assert doc_id.startswith("CH")
        assert "20251231" in doc_id
        assert doc_id.endswith("01")

    def test_period_is_derived_from_export(self, account):
        from src.parse_ibkr import IBKRData, OpenPosition

        year_end = date(2024, 12, 31)
        position = OpenPosition(
            isin="IE00BKM4GZ66",
            symbol="EIMI",
            description="ISHARES CORE MSCI EM IMI ACC",
            currency="EUR",
            fx_rate_to_base=1.0,
            quantity=1,
            mark_price=10,
            position_value=10,
            issuer_country_code="IE",
            report_date=year_end,
            sub_category="ETF",
        )
        data = IBKRData(
            account,
            [position],
            [],
            {(year_end, "CHF", "EUR"): 1.05},
            period_from=date(2024, 1, 1),
            period_to=year_end,
        )

        root = build(data)

        assert root.get("taxPeriod") == "2024"
        assert root.get("periodFrom") == "2024-01-01"
        assert root.get("periodTo") == "2024-12-31"
        assert "20241231" in root.get("id")
        tax_value = root.find(
            f"{_q('listOfSecurities')}/{_q('depot')}/"
            f"{_q('security')}/{_q('taxValue')}"
        )
        assert tax_value.get("referenceDate") == "2024-12-31"

    def test_partial_year_export_is_rejected(self, data):
        data.period_from = date(2025, 2, 1)
        with pytest.raises(ValueError, match="full calendar year"):
            build(data)

    @pytest.mark.parametrize("day", [date(2024, 12, 31), date(2026, 1, 1)])
    def test_out_of_period_settlement_is_rejected(self, data, day):
        data.period_from = date(2025, 1, 1)
        data.period_to = date(2025, 12, 31)
        data.cash_transactions[0].settle_date = day
        with pytest.raises(ValueError, match=f"{day} is outside the statement period"):
            build(data)

    def test_cash_and_debit_interest_round_half_up(self, data):
        from dataclasses import replace

        credit = data.cash_transactions[0]
        data.cash_transactions = [
            replace(credit, amount=0.125),
            replace(credit, amount=-0.125, tx_type="Broker Interest Paid"),
        ]
        root = build(data)

        # Float round() gives banker's 0.12; the eCH totals use half-up.
        assert root.find(_q("listOfBankAccounts")).get("totalGrossRevenueB") == "0.13"
        assert root.find(_q("listOfLiabilities")).get("totalGrossRevenueB") == "0.13"

    def test_security_value_rounds_half_up(self, data):
        from dataclasses import replace

        data.positions = [
            replace(data.positions[0], currency="CHF", position_value=0.125)
        ]
        tax_value = build(data).find(
            f"{_q('listOfSecurities')}/{_q('depot')}/"
            f"{_q('security')}/{_q('taxValue')}"
        )
        assert tax_value.get("value") == "0.13"

    @pytest.mark.parametrize(
        ("entity", "country"), [("IB-UK", "GB"), ("IB-LLC", "US"), ("IB-IE", "IE")]
    )
    def test_bank_country_follows_ibkr_entity(self, data, entity, country):
        from dataclasses import replace

        credit = data.cash_transactions[0]
        data.cash_transactions = [
            credit,
            replace(credit, amount=-1.0, tx_type="Broker Interest Paid"),
        ]
        data.account.ib_entity = entity
        root = build(data)

        accounts = root.findall(f"{_q('listOfBankAccounts')}/{_q('bankAccount')}")
        accounts += root.findall(f"{_q('listOfLiabilities')}/{_q('liabilityAccount')}")
        assert len(accounts) == 2
        assert {a.get("bankAccountCountry") for a in accounts} == {country}

    def test_unknown_ibkr_entity_warns(self, data):
        data.account.ib_entity = ""
        with pytest.warns(UserWarning, match="Unknown IBKR entity"):
            root = build(data)
        account = root.find(f"{_q('listOfBankAccounts')}/{_q('bankAccount')}")
        assert account.get("bankAccountCountry") == "GB"

    def test_interest_with_isin_is_still_reported(self, data):
        from dataclasses import replace

        data.cash_transactions = [replace(data.cash_transactions[0], isin="XS1")]
        root = build(data)
        assert root.find(_q("listOfBankAccounts")).get("totalGrossRevenueB") == "2.85"

    def test_serialize_roundtrips(self, data):
        xml = serialize(build(data))
        assert xml.startswith("<taxStatement") or "taxStatement" in xml
        assert NS in xml

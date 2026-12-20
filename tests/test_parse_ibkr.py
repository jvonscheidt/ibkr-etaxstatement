"""Tests for IBKR FlexQuery parsing (src/parse_ibkr.py)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal

import pytest

from src.parse_ibkr import _date, _parse_account, parse

from .conftest import TAX_XML


class TestDateParsing:
    def test_valid_ddmmyyyy(self):
        assert _date("31/12/2025") == date(2025, 12, 31)

    def test_strips_time_component(self):
        # IBKR sometimes appends ";HHMMSS"
        assert _date("31/12/2025;235959") == date(2025, 12, 31)

    def test_empty_returns_none(self):
        assert _date("") is None

    def test_invalid_returns_none(self):
        assert _date("2025-12-31") is None  # ISO format is not accepted
        assert _date("garbage") is None


class TestAccountParsing:
    def _elem(self, **attrs) -> ET.Element:
        el = ET.Element("AccountInformation")
        for k, v in attrs.items():
            el.set(k, v)
        return el

    def test_simple_name_and_canton(self):
        acct = _parse_account(
            self._elem(
                accountId="U1",
                name="Max Mustermann",
                state="CH-ZH",
                currency="EUR",
            )
        )
        assert acct.first_name == "Max"
        assert acct.last_name == "Mustermann"
        assert acct.canton == "ZH"

    def test_nobiliary_particle_kept_in_last_name(self):
        acct = _parse_account(
            self._elem(
                accountId="U1",
                name="Johannes von Scheidt",
                state="CH-ZG",
            )
        )
        assert acct.first_name == "Johannes"
        assert acct.last_name == "von Scheidt"

    def test_canton_without_prefix(self):
        acct = _parse_account(self._elem(name="A B", state="ZH"))
        assert acct.canton == "ZH"

    def test_base_currency_defaults_to_eur(self):
        acct = _parse_account(self._elem(name="A B"))
        assert acct.base_currency == "EUR"


@pytest.fixture(scope="module")
def parsed():
    assert TAX_XML.exists(), f"sample data missing: {TAX_XML}"
    return parse(str(TAX_XML))


class TestParseRealFile:
    def test_account(self, parsed):
        assert parsed.account.account_id == "U00000000"
        assert parsed.account.canton == "ZH"

    def test_four_year_end_positions(self, parsed):
        assert len(parsed.positions) == 4
        assert all(p.report_date == date(2025, 12, 31) for p in parsed.positions)
        assert all(p.isin for p in parsed.positions)

    def test_cash_transactions_filtered_to_income_types(self, parsed):
        # Deposits/Withdrawals and "AF" must be excluded; only income types remain.
        types = {t.tx_type for t in parsed.cash_transactions}
        income_types = {
            "Withholding Tax",
            "Broker Interest Received",
            "Broker Interest Paid",
            "Dividends",
            "Payment In Lieu Of Dividends",
        }
        source = ET.parse(TAX_XML)
        expected = [
            tx
            for tx in source.findall(
                "FlexStatements/FlexStatement/CashTransactions/CashTransaction"
            )
            if tx.get("type") in income_types
        ]
        assert types == {tx.get("type") for tx in expected}
        assert len(parsed.cash_transactions) == len(expected)
        assert "Deposits/Withdrawals" not in types

    def test_fx_rates_present(self, parsed):
        assert parsed.fx_rates[(date(2025, 12, 31), "CHF", "EUR")] == Decimal("1.074")
        assert parsed.fx_rates[(date(2025, 12, 31), "USD", "EUR")] == Decimal("0.85135")

    def test_statement_period_is_parsed(self, parsed):
        assert parsed.period_from == date(2025, 1, 1)
        assert parsed.period_to == date(2025, 12, 31)


def _parse_statement(
    tmp_path,
    body: str = "",
    *,
    currency: str = "EUR",
    include_empty_sections: bool = True,
    from_date: str | None = "01/01/2025",
    to_date: str | None = "31/12/2025",
    statement_account_id: str | None = None,
    account_id: str | None = "U1",
):
    sections = body
    if include_empty_sections:
        if "<OpenPositions" not in body:
            sections = "<OpenPositions/>\n" + sections
        if "<CashTransactions" not in body:
            sections = sections + "\n<CashTransactions/>"
    xml = ET.fromstring(f"""<FlexQueryResponse><FlexStatements>
      <FlexStatement>
      <AccountInformation name="A B" state="CH-ZH" currency="{currency}"/>
      {sections}
    </FlexStatement></FlexStatements></FlexQueryResponse>""")
    stmt = xml.find("FlexStatements/FlexStatement")
    if statement_account_id is not None:
        stmt.set("accountId", statement_account_id)
    if account_id is not None:
        stmt.find("AccountInformation").set("accountId", account_id)
    if from_date is not None:
        stmt.set("fromDate", from_date)
    if to_date is not None:
        stmt.set("toDate", to_date)
    f = tmp_path / "mini.xml"
    ET.ElementTree(xml).write(f, encoding="utf-8")
    return parse(str(f))


_X4 = """<OpenPosition levelOfDetail="SUMMARY" isin="X4" reportDate="31/12/2025"
    position="1" currency="EUR" markPrice="10" positionValue="10"/>"""


def test_positions_exclude_lot_rows_and_warn_on_other_dates(tmp_path):
    body = f"""<OpenPositions>
      <OpenPosition levelOfDetail="LOT" isin="X1" reportDate="31/12/2025" position="1"/>
      <OpenPosition levelOfDetail="SUMMARY" isin="X2" reportDate="30/06/2025" position="1"/>
      {_X4}
    </OpenPositions>"""
    with pytest.warns(UserWarning, match="2025-06-30"):
        parsed = _parse_statement(tmp_path, body)
    assert [p.isin for p in parsed.positions] == ["X4"]


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        (
            '<OpenPosition levelOfDetail="LOT" isin="X1" reportDate="31/12/2025"/>',
            "no SUMMARY rows",
        ),
        (
            '<OpenPosition levelOfDetail="SUMMARY" isin="X2" reportDate="30/12/2025"/>',
            "No open positions are reported at the statement period end",
        ),
        (
            '<OpenPosition levelOfDetail="SUMMARY" isin="" symbol="OPT" '
            'assetCategory="OPT" reportDate="31/12/2025"/>' + _X4,
            "'OPT'.*has no ISIN",
        ),
    ],
)
def test_positions_that_would_be_dropped_are_rejected(tmp_path, rows, message):
    with pytest.raises(ValueError, match=message):
        _parse_statement(tmp_path, f"<OpenPositions>{rows}</OpenPositions>")


def _cash(tx_type: str, amount: str = "10", isin: str = "", **attrs) -> str:
    element = ET.Element(
        "CashTransaction",
        {
            "type": tx_type,
            "currency": "CHF",
            "amount": amount,
            "settleDate": "15/06/2025",
            "isin": isin,
            **attrs,
        },
    )
    return ET.tostring(element, encoding="unicode")


def test_summary_cash_rows_are_not_counted_twice(tmp_path):
    rows = _cash("Broker Interest Received", levelOfDetail="DETAIL") + _cash(
        "Broker Interest Received", levelOfDetail="SUMMARY"
    )
    parsed = _parse_statement(tmp_path, f"<CashTransactions>{rows}</CashTransactions>")
    assert [tx.amount for tx in parsed.cash_transactions] == [Decimal("10")]


def test_summary_only_cash_rows_are_rejected(tmp_path):
    rows = _cash("Broker Interest Received", levelOfDetail="SUMMARY")
    with pytest.raises(ValueError, match="only SUMMARY rows"):
        _parse_statement(tmp_path, f"<CashTransactions>{rows}</CashTransactions>")


@pytest.mark.parametrize(
    "tx_type", ["Bond Interest Received", "Bond Interest Paid", "871(m) Withholding"]
)
def test_unsupported_tax_relevant_cash_types_are_rejected(tmp_path, tx_type):
    rows = _cash(tx_type, isin="US0000000001")
    with pytest.raises(ValueError, match="not supported"):
        _parse_statement(tmp_path, f"<CashTransactions>{rows}</CashTransactions>")


@pytest.mark.parametrize("tx_type", ["Dividends", "Payment In Lieu Of Dividends"])
def test_dividends_without_isin_are_rejected(tmp_path, tx_type):
    rows = _cash(tx_type, symbol="ABC")
    with pytest.raises(ValueError, match="'ABC' has no ISIN"):
        _parse_statement(tmp_path, f"<CashTransactions>{rows}</CashTransactions>")


def test_unrecognised_cash_types_warn_and_known_non_income_is_silent(tmp_path, recwarn):
    rows = _cash("Deposits/Withdrawals", "1000") + _cash("Mystery Credit")
    parsed = _parse_statement(tmp_path, f"<CashTransactions>{rows}</CashTransactions>")
    assert parsed.cash_transactions == []
    assert [str(w.message) for w in recwarn] == [
        "Ignoring cash transactions of unrecognised type: 'Mystery Credit'"
    ]


@pytest.mark.parametrize(
    ("attribute", "value", "field"),
    [
        ("amount", "N/A", "CashTransaction.amount"),
        ("settleDate", "2025-06-15", "CashTransaction.settleDate"),
    ],
)
def test_invalid_cash_transaction_fields_are_rejected(
    tmp_path, attribute, value, field
):
    attrs = {
        "type": "Dividends",
        "isin": "X1",
        "currency": "USD",
        "amount": "10",
        "settleDate": "15/06/2025",
    }
    attrs[attribute] = value
    cash_transaction = ET.Element("CashTransaction", attrs)
    cash_xml = ET.tostring(cash_transaction, encoding="unicode")
    xml = f"""<FlexQueryResponse><FlexStatements>
      <FlexStatement fromDate="01/01/2025" toDate="31/12/2025">
      <AccountInformation accountId="U1" name="A B" state="CH-ZH" currency="EUR"/>
      <OpenPositions/>
      <CashTransactions>{cash_xml}</CashTransactions>
    </FlexStatement></FlexStatements></FlexQueryResponse>"""
    path = tmp_path / "invalid.xml"
    path.write_text(xml, encoding="utf-8")

    with pytest.raises(ValueError, match=field):
        parse(str(path))


@pytest.mark.parametrize("second_account", ["U1", "U2"])
def test_multiple_statements_are_rejected(tmp_path, second_account):
    xml = f"""<FlexQueryResponse><FlexStatements>
      <FlexStatement>
        <AccountInformation accountId="U1" name="A B" currency="EUR"/>
      </FlexStatement>
      <FlexStatement>
        <AccountInformation accountId="{second_account}" name="A B" currency="EUR"/>
      </FlexStatement>
    </FlexStatements></FlexQueryResponse>"""
    path = tmp_path / "multiple.xml"
    path.write_text(xml, encoding="utf-8")

    with pytest.raises(ValueError, match="Multiple FlexStatements"):
        parse(str(path))


def test_missing_account_information_is_rejected(tmp_path):
    xml = """<FlexQueryResponse><FlexStatements>
      <FlexStatement fromDate="01/01/2025" toDate="31/12/2025"/>
    </FlexStatements></FlexQueryResponse>"""
    path = tmp_path / "no_account.xml"
    path.write_text(xml, encoding="utf-8")

    with pytest.raises(ValueError, match="No AccountInformation"):
        parse(str(path))


@pytest.mark.parametrize("currency", ["USD", "CHF", ""])
def test_non_eur_account_currency_is_rejected(tmp_path, currency):
    with pytest.raises(ValueError, match="only EUR base currency"):
        _parse_statement(tmp_path, currency=currency)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("<CashTransactions/>", "No OpenPositions section"),
        ("<OpenPositions/>", "No CashTransactions section"),
        ("", "No OpenPositions section"),
    ],
)
def test_missing_required_sections_are_rejected(tmp_path, body, message):
    with pytest.raises(ValueError, match=message):
        _parse_statement(tmp_path, body, include_empty_sections=False)


def test_explicitly_empty_required_sections_are_accepted(tmp_path):
    parsed = _parse_statement(
        tmp_path,
        "<OpenPositions/><CashTransactions/>",
        include_empty_sections=False,
    )
    assert parsed.positions == []
    assert parsed.cash_transactions == []


def test_high_precision_numeric_fields_preserve_decimal_precision(tmp_path):
    body = """<OpenPositions>
      <OpenPosition levelOfDetail="SUMMARY" isin="IE0000000001" symbol="ETF1"
        description="Test ETF" currency="USD" reportDate="31/12/2025"
        fxRateToBase="0.851351234567890123" position="12.34567890123456789"
        markPrice="123.4567890123456789" positionValue="1524.157875323883675019"/>
    </OpenPositions>
    <CashTransactions>
      <CashTransaction levelOfDetail="DETAIL" type="Broker Interest Received"
        currency="USD" settleDate="15/06/2025"
        fxRateToBase="0.912345678901234567" amount="98.76543210987654321"/>
    </CashTransactions>
    <ConversionRates>
      <ConversionRate reportDate="31/12/2025" fromCurrency="CHF" toCurrency="EUR"
        rate="1.074123456789012345"/>
    </ConversionRates>"""
    parsed = _parse_statement(tmp_path, body, include_empty_sections=False)

    position = parsed.positions[0]
    assert position.fx_rate_to_base == Decimal("0.851351234567890123")
    assert position.quantity == Decimal("12.34567890123456789")
    assert position.mark_price == Decimal("123.4567890123456789")
    assert position.position_value == Decimal("1524.157875323883675019")

    cash_tx = parsed.cash_transactions[0]
    assert cash_tx.fx_rate_to_base == Decimal("0.912345678901234567")
    assert cash_tx.amount == Decimal("98.76543210987654321")

    fx_rate = parsed.fx_rates[(date(2025, 12, 31), "CHF", "EUR")]
    assert fx_rate == Decimal("1.074123456789012345")


@pytest.mark.parametrize(
    ("from_date", "to_date", "message"),
    [
        (None, "31/12/2025", r"FlexStatement\.fromDate"),
        ("01/01/2025", None, r"FlexStatement\.toDate"),
        ("31/12/2025", "01/01/2025", r"fromDate must not be after"),
    ],
)
def test_statement_requires_explicit_valid_period_dates(
    tmp_path, from_date, to_date, message
):
    with pytest.raises(ValueError, match=message):
        _parse_statement(tmp_path, from_date=from_date, to_date=to_date)


def test_matching_and_omitted_account_ids_are_accepted(tmp_path):
    rows = _cash("Broker Interest Received", accountId="U1") + _cash(
        "Withholding Tax", "-0.86", accountId=""
    )
    parsed = _parse_statement(
        tmp_path,
        f"<CashTransactions>{rows}</CashTransactions>",
        statement_account_id="U1",
        account_id=None,
    )
    assert parsed.account.account_id == "U1"
    assert len(parsed.cash_transactions) == 2


def test_statement_vs_account_information_account_id_mismatch_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="AccountInformation accountId 'U2'"):
        _parse_statement(tmp_path, statement_account_id="U1", account_id="U2")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            "<OpenPositions>"
            + _X4.replace("<OpenPosition ", '<OpenPosition accountId="U2" ')
            + "</OpenPositions>",
            "OpenPosition accountId 'U2'",
        ),
        (
            "<CashTransactions>"
            + _cash("Broker Interest Received", accountId="U2")
            + "</CashTransactions>",
            "CashTransaction accountId 'U2'",
        ),
    ],
)
def test_row_account_id_mismatch_is_rejected(tmp_path, body, message):
    with pytest.raises(ValueError, match=message):
        _parse_statement(tmp_path, body)


@pytest.mark.parametrize(
    ("attrs", "expected_label"),
    [
        ({"assetCategory": "STK"}, "STK"),
        ({"conid": "123456"}, "123456"),
        ({"actionID": "1001"}, "1001"),
        ({"symbol": "AAPL"}, "AAPL"),
        ({"exDate": "01/06/2025"}, "01/06/2025"),
        ({"subCategory": "ETF"}, "ETF"),
        ({"cusip": "037833100"}, "037833100"),
    ],
)
def test_security_withholding_without_isin_is_rejected(tmp_path, attrs, expected_label):
    rows = _cash("Withholding Tax", "-1.50", **attrs)
    with pytest.raises(
        ValueError,
        match=f"Withholding Tax for '{expected_label}' has no ISIN",
    ):
        _parse_statement(tmp_path, f"<CashTransactions>{rows}</CashTransactions>")


def test_cash_withholding_without_security_metadata_is_accepted(tmp_path):
    rows = _cash("Withholding Tax", "-0.86", model="MODEL0000") + _cash(
        "Withholding Tax", "0.86", assetCategory="CASH"
    )
    parsed = _parse_statement(tmp_path, f"<CashTransactions>{rows}</CashTransactions>")
    assert [tx.amount for tx in parsed.cash_transactions] == [
        Decimal("-0.86"),
        Decimal("0.86"),
    ]
    assert all(tx.isin == "" for tx in parsed.cash_transactions)

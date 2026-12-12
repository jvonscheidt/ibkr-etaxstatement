# ibkr-etaxstatement (eSteuerauszug / eRelevé fiscal)

Convert an **Interactive Brokers (IBKR) FlexQuery XML export** into a Swiss
**eCH-0196 v2.2.0 E-Steuerauszug** (validated XML) and an **eCH-0270 barcode
PDF** that imports directly into cantonal tax software (e.g. ZHPrivateTax /
TaxMe) via *"Steuerausweis importieren"*.

> **Disclaimer:** Unofficial, independent tool — not affiliated with or
> endorsed by Interactive Brokers, Verein eCH, or any Swiss tax authority. You
> are responsible for verifying every figure before filing. Provided without
> warranty (see [LICENSE](LICENSE)).

## Features

- Converts IBKR FlexQuery XML (positions, dividend accruals, dividends,
  interest, withholding tax, margin interest, FX rates) to XSD-validated
  **eCH-0196 v2.2.0** XML.
- Generates an **eCH-0270 barcode PDF** (human-readable statement + PDF417
  barcode sheets), tested with ZHPrivateTax.
- Converts EUR/USD holdings and income to **CHF**, with an optional override
  for the official ESTV year-end rate (*Jahresendkurs*).
- Preserves fractional shares and historical dividend entitlement quantities
  (including securities sold before year-end).
- Separates Swiss withholding claims from foreign withholding (for **DA-1**
  review) and reports margin interest as deductible debt interest.

Realised capital gains and losses are intentionally **not** reported — Swiss
private capital gains are tax-exempt and have no eCH-0196 field.

## Installation

### Windows executable

Download `ibkr-etaxstatement.exe` from the
[latest release](https://github.com/jvonscheidt/ibkr-etaxstatement/releases/latest)
(or via WinGet once accepted):

```powershell
winget install --id jvonscheidt.ibkr-etaxstatement --exact
```

It accepts the same CLI arguments as `python convert.py`.

### From source

Requires **Python 3.12+**:

```bash
pip install -r requirements.txt
```

The official eCH-0196 v2.2 XSD is downloaded automatically on startup and
cached in `documentation/`. If validation fails because of a corrupted cache,
delete `documentation/` and rerun online.

## Usage

```bash
# eCH-0196 XML only
python convert.py data/Tax.xml output.xml

# Override the year-end EUR→CHF rate (official ESTV Jahresendkurs)
python convert.py data/Tax.xml output.xml --eur-chf-rate 0.9311

# Also generate the eCH-0270 barcode PDF for ZHPrivateTax / TaxMe
python convert.py data/Tax.xml output.xml --eur-chf-rate 0.9311 \
    --barcode-pdf output_barcode.pdf
```

Import `output_barcode.pdf` via *"Steuerausweis importieren"*.

`--eur-chf-rate` applies to year-end valuations only; dividends, interest, and
withholding keep their payment-date FX rates.

## IBKR FlexQuery setup

In IBKR Client Portal, create a **FlexQuery** covering the full tax year for
**one account** (EUR base currency, `DD/MM/YYYY` dates) with these sections:

| Section | Required settings / fields |
| --- | --- |
| **Account Information** | Include `ibEntity` (sets bank country; falls back to `GB` with a warning). |
| **Open Positions** | **Summary** level of detail. |
| **Cash Transactions** | **Detail** level of detail; include `Ex Date` and account/contract/model/action IDs when available. |
| **Change in Dividend Accruals** | Include `ISIN`, `Currency`, `Quantity`, `Ex Date`, `Pay Date`, `Gross Amount`, and identifiers. |
| **Conversion Rates** | Daily currency-to-EUR rates. |

Trades are not required and are not used to infer dividend entitlements.
The converter rejects partial-year exports, multiple statements, non-EUR base
currencies and cash settlements outside the tax year. Include both Open Positions
and Cash Transactions even if one is empty: a missing section cannot be
distinguished from an incomplete export.

Use distinct paths for the FlexQuery input, XML output and optional barcode PDF.

The bundled `data/Tax.xml` sample has no security dividends; to try historical
dividend accrual matching, run:

```bash
python convert.py tests/fixtures/dividend_accruals.xml output.xml
```

## Tax caveats & limitations

- **DA-1 / foreign withholding tax:** Foreign withholding is included, but DA-1
  eligibility and treaty-limited non-recoverable amounts are not inferred
  (`totalNonRecoverableTax` stays `0`). Review warnings and enter eligible DA-1
  claims in your tax software.
- **Foreign tax on cash interest:** eCH-0196 has no foreign-tax field for bank
  payments, so it is preserved in payment annotations with a warning.
- **Strict fail-fast validation:** Rather than silently dropping data, the
  converter stops with an error on open positions without an ISIN (e.g. options
  or futures), bond interest, `871(m) Withholding`, dividends without an ISIN,
  or missing/conflicting dividend accrual records.
- **Unmatched Swiss withholding:** Emits a warning so you can confirm the
  A/B revenue classification manually.

## Development

```text
src/parse_ibkr.py            # FlexQuery XML → dataclasses
src/dividend_entitlements.py # Match cash payments to historical accruals
src/generate_ech196.py       # dataclasses → eCH-0196 XML (+ XSD validation)
src/generate_barcode_pdf.py  # eCH-0196 XML → eCH-0270 barcode PDF
convert.py                   # CLI entrypoint
tests/                       # pytest suite
```

See [`AGENTS.md`](AGENTS.md) for eCH-0196 / eCH-0270 technical details and
specification links.

### Tests & linting

```bash
pip install -r requirements-dev.txt
black --check .
ruff check .
python -m pytest
```

XSD and optional barcode/release-script tests skip automatically when their
optional local dependencies (XSD, decode libs, Node.js 24) are absent.

### Building & releasing

Build the Windows executable locally:

```powershell
pip install -r requirements-build.txt
python -m PyInstaller --noconfirm --clean ibkr-etaxstatement.spec
```

Pushing a `vMAJOR.MINOR.PATCH` tag on `main` (matching `convert.py` and
`packaging/windows-version-info.txt`) runs `.github/workflows/release.yml` to
test, build, validate WinGet manifests, publish the GitHub release, and open a
`microsoft/winget-pkgs` PR. WinGet publishing requires a
`jvonscheidt/winget-pkgs` fork and a `WINGET_TOKEN` secret (`public_repo`
scope); if submission fails after release publication, rerun only failed jobs.

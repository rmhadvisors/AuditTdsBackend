# Audit TDS – backend

FastAPI service that turns Tally JSON exports into a TDS working Excel.

```
backend/
  app/
    main.py      FastAPI endpoints
    tally.py     Tally JSON reader (UTF-16/UTF-8, Masters + Vouchers)
    engine.py    TDS logic (section, rate, threshold, linking, remarks, review points)
    rates.py     Statutory section/rate/threshold registry (copied from the TDS project)
    winman.py    Optional WinMan / portal export reader
    report.py    Excel output (TDS Working, Summary, Review Points)
  input/         Master.json, Transactions.json  (+ optional winman.xlsx, overrides.json)
  output/        Generated Excel; 'TDS Working format.xlsx' is the manual reference working
  compare_with_expected.py   Row-by-row check of the generated working against the reference
```

## Run

```
pip install -r requirements.txt
uvicorn app.main:app --reload
```
Open http://127.0.0.1:8000/docs

| Endpoint | What it does |
|---|---|
| `POST /api/process` | Upload `master`, `transactions` (+ optional `winman`, `overrides`) → Excel download, also saved in `output/` |
| `POST /api/process-local` | Uses the files in `input/`, writes `output/TDS_Working_generated.xlsx`, returns a JSON summary |
| `GET /api/download/{name}` | Download a file from `output/` |

## How a row is built

* **Rows**: every non-cash voucher where an expense is debited and a party credited (a bill), plus every
  journal between a party and a TDS ledger (a TDS entry), plus partner remuneration/interest (194T).
  Payments, receipts and contras are not rows; they are used for bases and review points.
* **Section** (first that applies): `overrides.json` → TDS ledger in the same voucher → the TDS ledger the party is
  normally deducted under → nature of the expense ledger (statutory keyword registry) → Tally TDS category.
  No section → not a TDS row (no default to 194C). Goods purchases without TDS are not rows.
* **Rate**: section + PAN (4th character P/H = individual/HUF). No PAN in Tally → company/LLP by name, else the
  entity rate the client booked (only 1% vs 2% type choices), else individual — always written in *Basis*
  and listed under *PAN not in Tally*. The rate is never fitted from the booked amount.
* **Threshold**: per payee (PAN, else name without the project suffix) per section for the year:
  194C 30,000 per bill / 1,00,000 per year; 194J 50,000; 194I 50,000 per month; 194H/194T 20,000; 194A 10,000.
  If the client deducted below the threshold, the deduction is still checked at the rate.
* **TDS journals** are linked to the bill(s) they cover (same amount, nearest date, up to 31 days ahead,
  earlier bills adding up, or a later year-end bill whose amount equals the earlier TDS bases).
  An unlinked TDS entry gets its base from: the client's narration ("117% of payments"; the bills in that window
  are marked *Covered*), else payments + TDS when that gives an exact statutory rate, else purchases ex-GST,
  else implied from the TDS (flagged).
* **Gross-up** of net payments is off by default (TDS is on the amount credited); switch on per party or
  globally in `overrides.json` only when the payer bears the tax.

## Review Points sheet
Possible duplicate bills, payments without a bill, rent/contract expenses paid straight from bank,
TDS reversals, TDS entries without a bill, payees without PAN.

## Against the manual working (`output/TDS Working format.xlsx`)
`python compare_with_expected.py` → 55 of 68 rows identical. The rest are manual judgements that are not in
Tally (gross-ups of Yusuf/Sainath/Chetan, the Ayub Contractor split from D K Enterprises, Poonam's payment
treated as a bill) or places where the tool is stricter (Sainath's two ledgers aggregated for the 1 lakh
limit; base shown on the bill row instead of the TDS row).

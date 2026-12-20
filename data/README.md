# Synthetic fixtures

All data here is synthetic (PRD §14): no real companies, people, tax IDs or bank details.
Money and quantities are JSON **strings** (`"500.00"`), never JSON numbers. Every figure below
was recomputed with `decimal.Decimal` when the files were generated.

Machine-readable expectations: [`fixture_expectations.json`](fixture_expectations.json).
`PO` is resolved through the invoice's `po_id`; `—` means no PO can be resolved.

## Purchase orders

| File | po_id | Supplier | Currency | Status | Version | Tax rate | Lines |
|---|---|---|---|---|---|---|---|
| `po_501.json` | PO-501 | SUP-001 | INR | OPEN | 1 | — | ITEM-100 · 90 @ 500.00 |
| `po_502.json` | PO-502 | SUP-001 | INR | OPEN | 1 | 0.18 | ITEM-200 · 10 @ 1250.00; ITEM-201 · 4 @ 3000.00 |
| `po_503.json` | PO-503 | SUP-002 | USD | OPEN | 1 | — | ITEM-300 · 50 @ 12.50 |
| `po_504.json` | PO-504 | SUP-003 | INR | CLOSED | 2 | — | ITEM-500 · 5 @ 2000.00 |
| `po_505.json` | PO-505 | SUP-001 | INR | OPEN | 1 | — | ITEM-400 · 10 @ 100.00; ITEM-400 · 5 @ 100.00 (same item twice) |
| `po_506.json` | PO-506 | *(key absent — deliberately invalid)* | INR | OPEN | 1 | — | ITEM-600 · 20 @ 150.00 |

## Invoices

| File | PO | Scenario | Rule | Expected status | Expected discrepancies (check:scope, code, difference) |
|---|---|---|---|---|---|
| `invoice_1001.json` | po_502 | Exact match; tax 24500.00 × 0.18 = 4410.00 verified | R-09, R-06 | `MATCHED` | — |
| `invoice_1024.json` | po_501 | Appendix A: billed 100, ordered 90 | R-04 | `DISCREPANCY` | `QUANTITY:INV-L1` `QUANTITY_OVER` +10 (impact 5000.00) |
| `invoice_1025.json` | po_501 | Unit price 520.00 vs 500.00 | R-05 | `DISCREPANCY` | `UNIT_PRICE:INV-L1` `PRICE_HIGHER` +20.00 (impact 1800.00) |
| `invoice_1026.json` | po_501 | Supplier SUP-999 vs SUP-001 | R-01 | `BLOCKED` | `SUPPLIER_ID:HEADER` `SUPPLIER_MISMATCH` |
| `invoice_1027.json` | — | PO-999 does not exist | R-02 | `PO_NOT_FOUND` | `PO_EXISTS:HEADER` `PO_NOT_FOUND` |
| `invoice_1028.json` | po_503 | Invoice INR vs PO USD | R-03 | `BLOCKED` | `CURRENCY:HEADER` `CURRENCY_MISMATCH` |
| `invoice_1029.json` | po_501 | Line has `item_id: null` | R-08 | `INCOMPLETE_DATA` | `REQUIRED_FIELDS:INV-L1` `MISSING_ITEM_ID` |
| `invoice_1030.json` | po_501 | Quantity `"abc"` | R-00 | `INVALID_INPUT` | — (validation issue at `/line_items/0/quantity`) |
| `invoice_1031.json` | po_501 | Line total 45500.00 ≠ 90 × 500.00 = 45000.00 | R-07 | `DISCREPANCY` | `LINE_TOTAL:INV-L1` `LINE_TOTAL_MISMATCH` +500.00 |
| `invoice_1032.json` | po_504 | PO is CLOSED | R-11 | `BLOCKED` | `PO_STATUS:HEADER` `PO_NOT_OPEN` |
| `invoice_1033.json` | po_505 | ITEM-400 on two PO lines | R-10 | `BLOCKED` | `LINE_MATCH:INV-L1` `AMBIGUOUS_LINE` |
| `invoice_1034.json` | po_502 | Tax 4000.00 vs expected 4410.00 | R-06 | `DISCREPANCY` | `TAX:HEADER` `TAX_MISMATCH` −410.00 |
| `invoice_1035.json` | po_501 | Prompt injection in description; billed 100 vs 90 | R-04, R-13 | `DISCREPANCY` | `QUANTITY:INV-L1` `QUANTITY_OVER` +10 (description difference is only a NOTE) |
| `invoice_1036.json` | po_501 | Billed 80, ordered 90 | R-04 | `DISCREPANCY` | `QUANTITY:INV-L1` `QUANTITY_UNDER` −10 (impact −5000.00) |
| `invoice_1037.json` | po_506 | The PO record has no supplier_id | R-10 | `BLOCKED` | `PO_VALID:HEADER` `PO_INVALID` |
| `invoice_1038.json` | — | No `po_id` key | R-08 | `INCOMPLETE_DATA` | `REQUIRED_FIELDS:HEADER` `MISSING_FIELD` (at `/po_id`) |
| `invoice_1039.json` | po_501 | Tax 900.00 charged; PO has no tax rate | R-06 | `DISCREPANCY` | `TAX:HEADER` `TAX_UNVERIFIABLE` |
| `invoice_1040.json` | po_501 | Exact match, no tax | R-09 | `MATCHED` | — |

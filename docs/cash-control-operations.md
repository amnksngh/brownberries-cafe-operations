# Cash control release checks

- Open the current day's cash session first. Opening, spot and closing counts are evidence only; they never refill or withdraw cash.
- Settle orders from Cashier after explicitly choosing the payment method. For Cash, record notes/coins received and change returned. The old Mark Paid shortcut directs users here.
- Expense example: withdraw one 500 note; return one 100 and one 20. The expense is 380. Deposited shows Return from Expenses 120; Withdrawn shows Cafe Expenses 500. Existing expense/purchase links must match 380 and cannot be linked twice.
- Handover and EOD withdrawal accept outgoing cash only. Incoming fields are greyed out and excluded from submission. The server also rejects incoming values for these actions.
- Refill means additional cash physically added, never opening/retained cash. Exchange requires equal incoming/outgoing values.
- Deposited and Withdrawn breakdowns sum to their respective totals for the selected IST period. Corrections, exchanges, reconciliation adjustments and unclassified historical movements are shown separately when present.
- For an old ledger/denomination gap: an admin/owner opens Daily Cash Control, checks the actual drawer, expands Admin adjustment (automatically expanded when a gap exists), enters the full physical count or copies recorded denominations and verifies them, then confirms the signed adjustment and reason. This preserves the original records and sales. A wrong payment method belongs in the separately reviewed payment-correction workflow instead.
- No historical cash is automatically written off or reclassified by this release. Counts alone never settle a gap.

Automated checks cover expense change/net cost, linked expense duplication, forbidden directions, invalid settlement methods/amounts, denomination availability, legacy reconciliation, session gates, correction approval, double submission and KPI classifications. Browser checks verify disabled inputs are not submitted and the expense/reconciliation previews update.

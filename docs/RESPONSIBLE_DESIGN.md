# Responsible-Design Note (NeuraFlow)

## What the platform never does
- It never dispatches a crew automatically. "Assign" only records a proposal for a named human owner.
- It never changes billing or service, and never controls valves.
- It never gives a fraud or theft verdict. Wording stays at "suspected loss", "needs verification", "unusual pattern".
- It never shows high confidence on stale, offline or contradictory data.

## Human review boundaries
- Every ranked item shows a confidence value and a `review_required` flag.
- For each DMA the UI lists: signal agreement, signal disagreement, alternatives considered, and "what humans must decide" (confirm finding, send/hold/escalate, confirm crew, wait for feed or order manual survey, own the case).
- Every case has an owner and a status. Transitions (create, assign, acknowledge, escalate, close) are written to an audit history with timestamp and actor.

## Handling imperfect data
- Stale or offline pressure feed: confidence is lowered, the feed badge is shown per DMA, the last-known reading and its original timestamp are kept, and the hydraulic signal is NOT counted as corroboration (bug found and fixed during development, rule R3_FEED_DEGRADED).
- Report flood with flat meter data: duplicates are clustered, the result is "verify first", and confidence stays low (rule R2_REPORT_ONLY).
- Invalid ingest rows are rejected and logged.

## Honesty about the numbers
- Confidence is an evidence-strength indicator, not a calibrated probability. The UI says so.
- Generated history is labelled `is_generated = 1` and is synthetic.
- Explanations are built from stored metrics. No readings are invented.

## Known false-positive risks
- Billing-cycle spikes can look like loss (artifact signature: apparent loss goes negative).
- Demand surges can look like leaks.
- Duplicate or viral citizen reports can look like many independent problems. We cluster reports to reduce this, but clustering is imperfect, especially for Banglish text.

## Privacy
- Synthetic IDs only. No real customer PII. Case owners in demos are synthetic names (for example `crew_lead_night`).

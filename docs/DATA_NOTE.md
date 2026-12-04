# Data Note (NeuraFlow, NeuraHack 2026 Final)

All data in this project is synthetic. No real customer data or PII is used.

## 1. Original competition data
- `Data_Pack.zip` is untouched. SHA-256: `99130d2d3519fb9639084c9ba8d3fd4ea1bdf6a6272268bff91acb3becb75a9a` (checked before and after development).
- The unzipped copy in `data_pack/` is read-only input. The app never writes to it.
- Real starter metric rows are kept unchanged: 17 rows (4 each for DMA-DHN-003, DMA-GUL-014, DMA-MDP-007; 1 each for the other five DMAs).

## 2. Extended (generated) history
The starter data has too little history for a baseline, so we generated extra history.

| Item | Value |
|---|---|
| Days generated | 28 |
| DMAs | All 8 (BRD-005, DHN-003, GUL-014, JTR-002, MDP-007, MDP-019, MOT-012, UTT-011) |
| Generated rows | 224 (28 per DMA) |
| Label | `dma_metrics.is_generated = 1` (real rows = 0). A `generation_basis` column also marks the method |
| Total metric rows | 241 (17 real + 224 generated) |
| Reproducible | Yes. Global seed 20261201, per-DMA seeds derived from it |

Generator rules (see `src/neuraflow/history.py`):
1. Each DMA gets its own profile from its own real rows: median consumption (billing_batch rows excluded), quietest observed night flow (lowest real night-flow value, used as the pre-onset level; no label is read), median inflow.
2. Weekday factor 0.92, weekend factor 1.04.
3. Random noise: multiplicative, sigma 1.5%.
4. Slow leak drift of 1.2% per day, only where the source data shows an observed onset.
5. Inflow = consumption + a stable apparent-loss offset, so night flow stays below inflow/24. Checked: 0 of 224 generated rows break this rule, 0 have NULL night flow.

Generated rows only give the detectors a baseline window. They are not evidence of real network behaviour and no accuracy claim is made from them.

## 3. Ingest and data quality
- Schema validation on ingest. Invalid rows are rejected and logged, never silently dropped.
- `samples/invalid_ingest.csv` result (reported by the development run): 6 rejected, 0 accepted. Reasons: negative_value, invalid_timestamp, unknown_dma_id, unknown_data_quality_flag, non_numeric_metered_consumption_kl, missing_dma_id. Rejections are stored in the `ingest_log` table. `dma_metrics` stayed at 241 rows.
- Known quirks handled: `data_quality_flags` as single or pipe-separated token, `null` string in assignee_role, duplicate reports without `duplicate_of`, mixed Bangla/English/Banglish text.
- A `billing_batch` row raises metered consumption but not inflow, so apparent loss goes negative. This is treated as a billing artifact signature, not a leak.

## 4. Ground-truth labels
- `ground_truth_tag` is stored in a separate `validation_truth` table at ingest and removed from operational tables.
- Fusion, the four intelligence roles and the history generator do not read that table. A text search of `src/` shows only the write in `ingest.py` and the table definition in `db.py`.
- The history generator finds leak onset from real observed metric rows only (`_observed_onset` in `history.py`). Ranking was identical with and without this change.
- `validation_truth` is for offline validation only. This is a code-search check plus 65 passing tests, not a formal proof.

## 5. Limitations (honest list)
- Generated history is modelled, not observed. It cannot prove real-world accuracy.
- Very small real corpus: 17 real metric rows and 5 baseline reports. We make no accuracy claim beyond the 65 automated tests passing.
- Map polygons exist for only 2 of 8 DMAs. The others use centroids.
- Confidence is an evidence-strength indicator, not a calibrated probability.
- Scenarios A, D and E are implemented in the backend but were not shown in the UI during our checks. Do not present them as demonstrated.
- Docker files were written but never executed (Docker was not installed on the dev machine).
- Load test covered GET endpoints only, with server and load generator on the same laptop. The case write path was not load tested.

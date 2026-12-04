# Data_Pack - conventions

All data is synthetic. IDs, zone codes (for example `GUL`, `MDP`), coordinates and polygons are invented and do not map to real utility assets. Do not read the zone code as an area abbreviation.

## Files

| Folder | File | Purpose |
|--------|------|---------|
| `samples/` | `dma_master.csv`, `dma_metrics.csv`, `citizen_reports.csv`, `work_orders.csv`, `pressure_events.csv`, `critical_sites.csv` | Baseline load |
| `samples/` | `crews.csv` | Crew shifts and availability, for ranking under crew limits |
| `samples/` | `landmark_gazetteer.csv` | Landmark and alias to DMA lookup (Bangla, English, Banglish), for reports with no `dma_id_hint` |
| `samples/` | `dma_boundaries.geojson` | Polygons for 2 of 8 DMAs |
| `samples/` | `invalid_ingest.csv` | Rows that must be rejected and logged |
| `samples/` | `holdout_injection.csv` | Optional offline self-test |
| `scenarios/` | Scenario A-E replay files | See the problem statement, section 9 |
| `schemas/` | One schema per file type above, plus the two scenario JSON files | `crews`, `landmark_gazetteer`, `pressure_feed_status`, `work_order_update` are new |

## Metric conventions (`dma_metrics.csv` and overlays)

- `ts` is UTC. A daily row at `T00:00:00Z` describes the day starting at that time.
- `night_flow_kl_h` is the minimum overnight flow for that day, in kL per hour. It does not change within a day. An overlay with an intraday `ts` (Scenario B at 18:00Z) is a point-in-time check and carries the same day's night-flow value.
- `inflow_kl` is measured DMA inflow per day. `metered_consumption_kl` is billed or metered consumption per day.
- Apparent loss = `inflow_kl - metered_consumption_kl`. It stays small and steady when nothing is wrong, and widens when a leak starts (see `DMA-GUL-014` and `DMA-MDP-007`).
- Night flow stays below average hourly inflow (`inflow_kl / 24`) in every row.
- A `billing_batch` row raises `metered_consumption_kl` only. Inflow does not move, so apparent loss goes negative. That is the artifact signature (`DMA-DHN-003` on 2025-11-30, Scenario A). It is not a leak.
- A demand surge (heat) raises metered consumption and inflow together, with night flow flat. Apparent loss stays about the same.
- Baselines are short. Extend them yourself and label generated rows (problem statement, section 12).

## Crews (`crews.csv`)

On the evening of 2025-12-01 only one night acoustic crew is available (`CREW-N1`). `CREW-N2` is busy. Day crews are off shift. `assignee_role` matches the `assignee_role` values in `work_orders.csv`. Shift times are UTC (local time is UTC+6).

## Landmark gazetteer (`landmark_gazetteer.csv`)

`aliases` is pipe-separated. Matching is a starting point. Text such as `Mirpur` alone, or a landmark with no alias match, should be flagged for review rather than guessed.

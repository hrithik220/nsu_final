# Demo Script (about 6 minutes)

## Before judges arrive
1. Start the server (CMD, in NSU_FINAL):
   ```
   .venv\Scripts\activate
   set PYTHONPATH=C:\Users\Hp\Downloads\NSU_FINAL\src
   python -m uvicorn neuraflow.api:app --host 127.0.0.1 --port 8077
   ```
2. Open http://127.0.0.1:8077/ and click **Live baseline**.
3. Keep a second CMD ready with `.venv\Scripts\activate` and `pytest -q`.
4. Do NOT click Puku's "Commit & Push" during the demo.

## 0. One-line pitch (20 s)
"NeuraFlow helps a coordinator choose the next crew safely. Four intelligence roles (temporal, hydraulic, citizen reports, impact) feed one fusion policy that gives a ranked queue, a confidence value and a review flag. It never dispatches automatically."

## 1. Queue and factors (45 s)
- Show the ranked queue: priority, confidence, feed badge, review badge, next step.
- Click a DMA. Show ranking factors, "Why #1 leads #2", signal agreement/disagreement, alternatives considered, "what humans must decide".
- Say: "Four roles: temporal/NRW, hydraulic/stress, citizen reports, impact/crew. Fusion combines them."

## 2. Scenario B: report flood (60 s)
- Choose B, click **Replay B**, click DMA-DHN-003.
- Point out: 11 reports became 3 independent clusters (8 duplicates suppressed), confidence low (about 16%), next step "Verify first... not a confirmed leak", rule R2_REPORT_ONLY.
- Say: "Reports spiked but meters stayed flat, so we go verification-first. No over-certainty."

## 3. Scenario C: stale pressure (60 s)
- Click **Replay C**. Degraded feed counter becomes 2.
- DMA-GUL-014: feed stale (last live 3.5 h ago), confidence about 35%, review required. DMA-MDP-007: offline, confidence about 20%. DMA-DHN-003: still live.
- Point out: signal agreement is 0, disagreement says hydraulic state is unknown, not confirmed clear. Last-known timestamp is kept.
- Say: "We found a bug where stale data counted as agreement, and fixed it with a test."

## 4. Case workflow (60 s)
- Pick a high-priority DMA (for example DMA-MDP-007), click **Create case**, then **Assign**, **Acknowledge**, **Escalate**.
- Show owner, status and the audit history lines.
- Say: "Assign records a proposal for a named human. The platform never dispatches."

## 5. Resilience, tests, load (60 s)
- Invalid ingest (second CMD):
  ```
  set PYTHONPATH=C:\Users\Hp\Downloads\NSU_FINAL\src
  python -m neuraflow.cli --db C:\Users\Hp\Downloads\NSU_FINAL\var\neuraflow.db ingest-invalid
  ```
  Expected (as reported earlier): 6 rejected with reasons. Run it once before the demo to be sure.
- `pytest -q` should show 65 passed.
- Show `docs/loadtest_results.txt`: /api/queue, 20 concurrent users, 30 s, 1580 requests, 0 errors, p50 341 ms, p95 684 ms, 52 req/s. Say it ran on one laptop with the load generator on the same machine, GET only.

## Honest answers to likely questions
- **Docker?** "Files are written but not executed because Docker is not installed on this machine. The native Python run is the verified path."
- **Confidence?** "An evidence-strength indicator, not a calibrated probability."
- **History data?** "28 synthetic days per DMA, labelled is_generated=1, only used for baselines."
- **Scenarios A, D, E?** Say only what you have actually shown. Do not claim them.
- **Ground truth?** "Stored in a separate validation table. It is not used by the ranking roles." Only say this after the open item in DATA_NOTE section 4 is confirmed.

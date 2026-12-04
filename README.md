# NeuraFlow — Water Loss & Leak Prioritization Command Platform

**NSUCEC NeuraHack 2026 Final** · CPU-only · single-machine deployment

An operator command platform that watches District Metering Area (DMA) signals,
fuses four independent forms of intelligence, ranks investigation work under
crew constraints, and keeps a human in charge of every case.

> **Safety stance.** The platform never dispatches a crew, never changes
> billing, never controls a valve, and never issues a fraud or theft verdict.
> Wording is deliberately cautious: *suspected loss*, *needs verification*,
> *unusual pattern*. Every recommendation is traceable to stored evidence.

---

## 1. Prerequisites

### Without Docker (the verified path)

| Requirement | Version used |
|---|---|
| Python | 3.10.7 (64-bit) |
| pip | 22.2.2 |
| OS | Windows 10/11 (also runs on Linux/macOS) |
| CPU | Any x86-64 CPU — **no GPU required** |
| RAM | ~1 GB is comfortable |
| Disk | ~100 MB |

All Python dependencies are pinned in `requirements.txt`.

### With Docker

| Requirement | Version |
|---|---|
| Docker Engine | 24+ with the Compose V2 plugin |

> **Verification note.** Docker was **not installed** on the machine where this
> platform was developed, so the `Dockerfile` and `docker-compose.yml` are
> **authored but were never executed**. The **native Python path in §3 is the
> verified startup path**. Everything documented below about the Docker path
> is written from the compose/Dockerfile definitions, not from an observed run.

---

## 2. Quick start (Docker)

```bash
git clone <your-repo-url>
cd NSU_FINAL

# Build and start (this is the single documented command).
docker compose up --build

# The API is then on http://127.0.0.1:8077/
```

Useful compose commands:

```bash
docker compose up --build -d      # start in the background
docker compose logs -f neuraflow  # follow structured logs
docker compose ps                 # health status
docker compose down                # stop
```

The Data_Pack is mounted **read-only** (`./data_pack:/app/data_pack:ro`), so the
application can never write to the source data.

---

## 3. Quick start (no Docker — the verified path, Windows)

Open **CMD** (or PowerShell) and run:

```cmd
cd /d C:\Users\Hp\Downloads\NSU_FINAL

:: 1. Create and activate a virtual environment
python -m venv .venv
.venv\Scripts\activate

:: 2. Install pinned dependencies
pip install -r requirements.txt

:: 3. Make the package importable (src/ layout, not pip-installed)
set PYTHONPATH=C:\Users\Hp\Downloads\NSU_FINAL\src

:: 4. Start the operator console
python -m uvicorn neuraflow.api:app --host 127.0.0.1 --port 8077
```

Then open:

```
http://127.0.0.1:8077/
```

PowerShell equivalent for step 3:

```powershell
$env:PYTHONPATH="C:\Users\Hp\Downloads\NSU_FINAL\src"
```

> **First start takes a few seconds.** The application creates its SQLite
> database and loads the baseline Data_Pack plus the labelled 28-day history
> extension automatically (see §5). Watch for
> `baseline + history loaded into ...` in the log.

---

## 4. Loading the Data_Pack

### 4.1 Where the data must be

The application expects the pack at:

```
<repo-root>/data_pack/Data_Pack/
    README.md
    samples/      (11 files)
    scenarios/    (7 files)
    schemas/      (10 files)
```

This is the **extracted** form of `Data_Pack.zip` (29 real data files; the
`__MACOSX/` folder contains only AppleDouble resource forks and is ignored).

**The original `Data_Pack.zip` is never modified, moved or deleted.**

### 4.2 Extracting it (Windows CMD)

```cmd
cd /d C:\Users\Hp\Downloads\NSU_FINAL
powershell -NoProfile -Command "Expand-Archive -Path '.\Data_Pack.zip' -DestinationPath '.\data_pack' -Force"
```

### 4.3 Pointing the app at a different location

```cmd
set NEURAFLOW_DATA_PACK=C:\some\other\Data_Pack
```

The same variable works for Docker (it is already set in `docker-compose.yml`).

### 4.4 Manual (CLI) load

The app loads the baseline automatically on first start, but you can also do it
explicitly:

```cmd
python -m neuraflow.cli ingest
```

This prints a per-file report of accepted/rejected row counts.

---

## 5. Does it build its own database on a clean machine?

**Yes.** On a clean machine with no `var/neuraflow.db`, the application creates
the database, loads every baseline file, and generates the labelled synthetic
history extension — all automatically at startup.

The exact mechanism:

| What | Where |
|---|---|
| Open/create the SQLite file | `src/neuraflow/db.py` → `Database.__init__()` → `self.path.parent.mkdir(parents=True, exist_ok=True)` then `self.init_schema()` |
| **The startup hook that triggers the build** | `src/neuraflow/api.py` → `@app.on_event("startup") def on_startup()` → `bootstrap()` |
| **The build function** | `src/neuraflow/api.py` → `bootstrap()` → `ing.load_baseline()` then `HistoryExtender(db).extend(days=28)` |

The guard in `bootstrap()` is:

```python
def bootstrap(force: bool = False) -> Database:
    db = get_db()
    n = db.query_one("SELECT COUNT(*) c FROM dma_metrics")["c"]
    if force or n == 0:
        ing = Ingestor(db)
        ing.load_baseline()
        HistoryExtender(db).extend(days=28)
```

So the load runs only when the metrics table is empty. Startup log line to
watch for:

```
baseline + history loaded into ...\var\neuraflow.db
```

The SQLite file lives at `var/neuraflow.db` (override with `NEURAFLOW_DB`).
Scenario replays use **separate isolated databases** under `var/scenarios/` so
replays never contaminate one another.

---

## 6. Confirming the platform is healthy

```cmd
curl http://127.0.0.1:8077/health
```

Expected shape:

```json
{
  "status": "ok",
  "app_version": "1.0.0",
  "model_version": "neuraflow-intel-1.0.0",
  "policy_version": "neuraflow-fusion-policy-1.0.0",
  "counts": { "dma_master": 8, "dma_metrics": 241, "citizen_reports": 5, "...": 0 },
  "rejected_rows_logged": 0
}
```

`dma_metrics` = **241** (17 real observations + 224 labelled generated rows).

Other useful endpoints:

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness, versions, row counts, degraded flag |
| `GET /` | The operator console (single HTML page) |
| `GET /api/queue` | Ranked investigation queue with visible factors |
| `GET /api/dma/{dma_id}` | Full evidence, conflicts, alternatives |
| `GET /api/cases` · `GET /api/cases/{id}` | Cases with audit trails |
| `GET /api/map` | DMA centroids, polygons, critical sites |
| `GET /api/alerts` | Bengali + English operational alerts |
| `GET /api/metrics` | Prometheus-style text metrics |
| `GET /api/scenarios` | Which scenarios have been replayed |

---

## 7. Replaying Scenario B and Scenario C

### 7.1 In the operator console (recommended for a live demo)

Open `http://127.0.0.1:8077/` and use the header controls:

| Button | Effect |
|---|---|
| **Replay B** | Loads the complaint burst + flat metric overlay, on a fresh isolated database |
| **Replay C** | Loads the pressure feed-status overlay (stale / offline / live) |
| **Live baseline** | Returns the console to the untouched baseline |

The scenario dropdown does the same thing. After a replay the queue, badges,
confidences and DMA detail panels all reflect the **replayed** state, not the
baseline.

**What the judges should see for Scenario B (report flood):**
- 11 reports received → **3 independent clusters**, **8 duplicates suppressed**
- Hydraulic/meter evidence stays flat (night flow ≈ +2%)
- Action reads *"Verify first — citizen reports indicate a problem but meter and
  hydraulic evidence remain within baseline; **not a confirmed leak**"*
- An explicit **signal disagreement** entry appears
- `review_required` is set — no auto-dispatch

**What the judges should see for Scenario C (stale pressure):**
| DMA | Feed badge | Confidence (live → degraded) | Applied rules | Review |
|---|---|---|---|---|
| DMA-GUL-014 | `stale` (last live 14:32Z) | 0.788 → **0.352** | `R3_FEED_DEGRADED` | required |
| DMA-MDP-007 | `offline` (last live 10:05Z) | 0.863 → **0.204** | `R3_FEED_DEGRADED`, `R5_MULTI_CAUSE` | required |
| DMA-DHN-003 | `live` (18:00Z) | unchanged | `R2_REPORT_ONLY` | — |

A stale or offline pressure feed means the hydraulic state is **UNKNOWN**. It is
therefore an *absence* of evidence and is **never** counted as corroboration:
`R1_AGREEMENT` does not fire for GUL-014 or MDP-007, and the console does not
claim that the physical signals agree. The operator is told one physical signal
is corroborated and the other feed is degraded.

Last-known readings and their **original observation timestamps** are preserved;
the overlay contributes flags only, never invented sensor values.

### 7.2 From the command line

```cmd
cd /d C:\Users\Hp\Downloads\NSU_FINAL
set PYTHONPATH=C:\Users\Hp\Downloads\NSU_FINAL\src

python -m neuraflow.cli scenario B
python -m neuraflow.cli scenario C
```

Each prints a JSON report containing a `checks.passed` boolean and the
per-check evidence. To replay **all five**:

```cmd
python -m neuraflow.cli scenario A
python -m neuraflow.cli scenario B
python -m neuraflow.cli scenario C
python -m neuraflow.cli scenario D
python -m neuraflow.cli scenario E
```

### 7.3 Over HTTP (while the server is running)

```cmd
curl -X POST http://127.0.0.1:8077/api/scenarios/B/replay
curl -X POST http://127.0.0.1:8077/api/scenarios/C/replay
curl -X POST http://127.0.0.1:8077/api/scenarios/reset
```

> The CLI writes to a scenario-isolated database, so replaying from the CLI
> does **not** change what the running server is serving. For a live demo use
> the UI buttons or the HTTP endpoints.

---

## 8. Running the tests

```cmd
cd /d C:\Users\Hp\Downloads\NSU_FINAL
.venv\Scripts\activate
set PYTHONPATH=C:\Users\Hp\Downloads\NSU_FINAL\src
python -m pytest tests/ -v
```

Expected result: **65 passed**.

| Test file | Covers |
|---|---|
| `tests/test_ingest.py` | Schema validation, invalid-row rejection + logging, raw preservation, ground-truth quarantine, deterministic labelled history extension |
| `tests/test_intelligence.py` | Billing-artifact classification, leak vs artifact vs heat surge, landmark resolution, ambiguity flagging, dedup, crew feasibility & capacity |
| `tests/test_api.py` | `/health`, queue ranking & factors, DMA detail, case lifecycle + audit + invalid transitions, Scenario B and C replays, bilingual alert safety wording, absence of any dispatch endpoint |

Run a single group:

```cmd
python -m pytest tests/test_api.py -v
```

---

## 9. Demonstrating invalid-row rejection

```cmd
python -m neuraflow.cli --db C:\Users\Hp\Downloads\NSU_FINAL\var\neuraflow.db ingest-invalid
```

> `--db` is a global option and must come **before** the subcommand.

All six rows of `samples/invalid_ingest.csv` are rejected and logged, each with
a distinct reason (negative value, invalid timestamp, unknown DMA id, unknown
data-quality flag, non-numeric value, missing DMA id). Rejections are
persisted in the `ingest_log` table and never reach the clean tables.

---

## 10. Load test

```cmd
python scripts\loadtest.py --url http://127.0.0.1:8077 --path /api/queue --concurrency 20 --duration 30
```

Results from the recorded run are in `docs/loadtest_results.txt`.

---

## 11. Repository layout

```
src/neuraflow/
  config.py            tunables, weights, thresholds, versions
  db.py                SQLite schema; raw preservation; ground-truth quarantine
  ingest.py            schema validation, normalisation, rejection + logging
  history.py           labelled 28-day synthetic history extension
  pipeline.py          roles -> fusion -> ranking orchestration
  fusion.py            conflict policy (rules R1-R5), confidence, alternatives
  cases.py             case state machine + audit trail
  scenarios.py         A-E replay engine (fresh isolated state per run)
  api.py               FastAPI backend
  web.py               single-page operator console (HTML + vanilla JS)
  intelligence/
    temporal.py        ROLE 1 - temporal / NRW anomaly (CUSUM, artifact classifier)
    hydraulic.py       ROLE 2 - hydraulic / stress
    citizen.py         ROLE 3 - citizen report NLP (bn/en/banglish, dedup)
    impact.py          ROLE 4 - impact & crew priority (hard feasibility)
tests/                 65 automated tests
scripts/loadtest.py    concurrent load test with latency percentiles
docs/loadtest_results.txt   recorded load-test output (see section 10)
Dockerfile             authored, not executed (no Docker on dev machine)
docker-compose.yml     authored, not executed
```

---

## 12. Known limitations

- Docker files are **unverified** (no Docker on the development machine).
- Baseline history in the source pack is only 1–4 days per DMA, so a labelled
  28-day extension is generated; generated rows are marked `is_generated=1`
  and never contribute to anomaly strength or confidence.
- Map polygons exist for only 2 of 8 DMAs; the rest are drawn from centroids.
- Confidence is an **evidence-strength indicator**, not a calibrated
  probability. It is deliberately reduced when any feed is stale, offline,
  missing or contradictory.
- The corpus is tiny (17 real metric rows, 5 baseline reports). No accuracy
  claim is made beyond the automated tests.

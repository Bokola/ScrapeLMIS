# KENYA: consumption from DHIS2 (hiskenya.org)

Pulls Kenya's facility consumption data from the DHIS2 analytics api at
`https://hiskenya.org`. There is no browser: each county group and month is one
`analytics.csv` request. This replaces running
`DISC_DHIS2_KE_Consumption_Local_Extraction_final.py` by hand. The requests are
built from `config_kenya.yaml` and are exactly the urls that script sent, and the
output files and Fabric folders are the same, so the Fabric notebook needs no
change.

hiskenya.org blocks Azure cloud addresses, so this must run from a normal
internet connection, like your laptop, not from Fabric.

## Before your first run

1. Add your DHIS2 login to `.env`:
   ```
   LMIS_KE_username=...
   LMIS_KE_pass=...
   ```
2. `uv sync` (new packages: requests, pyarrow and the two Azure ones).
3. For the Fabric upload, sign in once with `az login` (valid about 90 days).
   If that token has expired, a browser sign in window opens instead
   (`fabric.allow_browser_sign_in`).

## Running

```
uv run python -m lmis_pipeline.kenya_main                               # both pivots, current month and the 2 before
uv run python -m lmis_pipeline.kenya_main --pivots 2                    # one pivot only
uv run python -m lmis_pipeline.kenya_main --periods 202603,202604,202605
uv run python -m lmis_pipeline.kenya_main --backfill-from 202401        # every month from Jan 2024, both pivots
uv run python -m lmis_pipeline.kenya_main --backfill-from 202401 --backfill-pivots 1
uv run python -m lmis_pipeline.kenya_main --no-upload                   # extract only
```

These replace the old `PIVOTS`, `TARGET_PERIODS`, `BACKFILL_FROM`,
`BACKFILL_PIVOTS` and `UPLOAD_TO_FABRIC` environment variables, which are no
longer read. `--periods` and `--backfill-from` cannot be used together. A
backfill always runs both pivots unless `--backfill-pivots` says otherwise.

## What it pulls

| Pivot | Groups | Data elements | File |
|---|---|---|---|
| 1, consumption | 6 county groups | 150 | `ke_consumption_combined.parquet` |
| 2, new elements | 5 county groups | 80 | `ke_consumption_pivot2_combined.parquet` |

Both pivots cover the same 47 counties. Each file adds two columns to what
DHIS2 sends, the same as the script did: `dataset` (the group name) and
`periodid` (the month requested). Every value is kept as text, so codes keep
their leading zeros.

## Where things go

| What | Where |
|---|---|
| Every csv exactly as DHIS2 sent it | `run_data_kenya/landing/<run time>/pivot1/<group>_<month>.csv` |
| Combined files | `run_data_kenya/extracts/YYYY/MM/DD/` (pivot 2 in `pivot2/`) |
| Log | `run_data_kenya/logs/` |
| Fabric, normal run | `Files/supply_data/raw/kenya/<year>/<first month>-<last month>/` |
| Fabric, backfill | pivot 1 `.../kenya/historical_backfill/`, pivot 2 `.../kenya/historical_backfill_202401/` |

## Errors and retries

| What happens | What the run does |
|---|---|
| Server cannot be reached (refused, DNS, connect timeout) or HTTP 502, 503, 504 | Stops at once, **no retry**. Requests not yet sent are not sent. Nothing is uploaded. |
| HTTP 401 or 403 | Stops at once, no retry (check `LMIS_KE_username` / `LMIS_KE_pass`). |
| Slow answer (`timeouts.read_s`), HTTP 429 or 500, connection dropped mid download | Retried, up to `retries.max_attempts` in total, waiting 5s, then 10s. |
| An empty csv | Retried the same way. If still empty, listed as "no data", not a failure (common for the current month). |
| An HTML page instead of a csv | That request fails, no retry. |
| A csv without `organisationunitid` | The run fails before anything is uploaded. |

If any group and month fails, that pivot's file is still written locally but
**not uploaded** (`fabric.upload_incomplete: false`), and the exit code is 1.
A failed Fabric upload also exits with 1 and leaves the files locally.

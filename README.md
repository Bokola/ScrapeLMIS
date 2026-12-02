# SIMAM (LMIS Mozambique) pipeline

Log into SIMAM -> open Analytics Reports -> Requisition Data Report ->
Download results (xlsx) -> stage raw -> validate schema -> upsert into a
master Excel workbook -> (optional) reconcile against a manual baseline.

**This checkout also includes a second, separate pipeline for Malawi's
LMIS** - see `MALAWI.md`, `config_malawi.yaml`, `malawi_scraper.py`, and
`malawi_main.py`. It's a different site (a native OpenLMIS "Generate
Report" form, not a Metabase-embedded dashboard) with its own config file
and entry point, sharing only the common browser/diagnostics
infrastructure in `scraper_base.py` - a Malawi fix can never break this
Mozambique pipeline, and vice versa. Run it with
`uv run python -m lmis_pipeline.malawi_main`. Much less of it is
confirmed against the real site yet than what follows below for SIMAM.

This project was adapted from a similar GFPVAN/e2open scraping pipeline.
The infrastructure (config loading, logging, landing-zone staging, schema
validation, upsert-into-master-workbook, reconciliation) carried over
almost unchanged. `scraper.py` is new - SIMAM is a different platform
(OpenLMIS-based) with a completely different login flow, navigation, and
export mechanism.

 **Run with `headless: false` the
first time** and watch it; when a selector misses, check
`run_data/screenshots/` for the screenshot + per-frame HTML dump and update
the matching list in `config.yaml`. See `SKILL.md` for the full checklist.

## Why the layout matters

Every module uses relative imports like `from .config import Config`. That
only works when the file is executed as part of the installed
`lmis_pipeline` package - e.g. `python -m lmis_pipeline.main`. Running
a file directly always fails with `ImportError: attempted relative import
with no known parent package`. Always invoke through `-m` or the console
script.

## Setup

```bash
# 1. Create the venv and install everything from pyproject.toml
uv venv
uv sync

# 2. Install the actual browser binary Playwright drives
uv run playwright install chromium

# 3. Set credentials (never commit real values)
cp .env.example .env
# edit .env with your real LMIS_username / LMIS_pass
```

## Running

```bash
# Full pipeline - .env is picked up automatically
uv run python -m lmis_pipeline.main
uv run python -m lmis_pipeline.malawi_main
uv run python -m lmis_pipeline.nigeria_main
uv run python -m lmis_pipeline.kenya_main      # DHIS2 api, no browser, see KENYA.md
# HIV
uv run python -m lmis_pipeline.main --program TARV --product-category-file data/LMIS_HIV_category.xlsx
uv run python -m lmis_pipeline.malawi_main --program HIV --product-category-file data/LMIS_HIV_category.xlsx

# Every pipeline, one after another (jobs and order in run_all.yaml)
uv run python -m lmis_pipeline.run_all
uv run python -m lmis_pipeline.run_all --only MZ-FP,KE --no-upload
uv run python -m lmis_pipeline.run_all --list

# Reconcile against a manually-downloaded baseline file
uv run python -m lmis_pipeline.main --baseline path/to/manual_download.xlsx

# Equivalent, via the installed console script
uv run lmis-mz-pipeline
```

Watch it run instead of headless: set `headless: false` in `config.yaml`.

## Uploading to Fabric

After a successful run, every country uploads the files the Main LMIS
notebooks read to the lakehouse (`fabric:` in each config, on by default).

**Signing in.** Each upload uses the first of these that works:

1. **A service principal**, if `LMIS_FABRIC_CLIENT_ID` and
   `LMIS_FABRIC_CLIENT_SECRET` are in `.env`. The only option with no person
   involved, for an unattended server (see below).
2. **Your `az login`**, if the Azure CLI is installed and signed in.
3. **A saved browser sign-in.** After one browser sign-in, the token is kept
   in your Windows account's encrypted cache and reused silently, usually for
   about 90 days (your organisation's sign-in rules can shorten that).
4. **A new browser window**, only if `fabric.allow_browser_sign_in` is true.

Sign in once, ahead of the scheduled runs, and check it works:

```
uv run python -m lmis_pipeline.fabric_upload --sign-in
uv run python -m lmis_pipeline.fabric_upload --check
```

Do this as the same Windows user the scheduled task runs as; the saved
sign-in belongs to that user. When it eventually expires, `--check` fails
and the uploads fail with a message saying to sign in again.

**Unattended server (Nigeria).** `config_nigeria.yaml` has
`allow_browser_sign_in: false`, so a run there never waits on a window
nobody will see. Either sign in with `--sign-in --config config_nigeria.yaml`
over Remote Desktop and repeat when it expires, or use a service principal,
which needs your Fabric admin to:
- create an app registration in the tenant, with a client secret;
- allow service principals to use Fabric APIs (Fabric admin portal,
  developer settings);
- add the app to `disc_dev_workspace` as Contributor.

Then put `LMIS_FABRIC_CLIENT_ID=` and `LMIS_FABRIC_CLIENT_SECRET=` in that
server's `.env`. Treat the secret like a password; it expires on the date set
when it was created.

| Country | Uploaded | To |
|---|---|---|
| MZ | `LMIS_MZ_auto.csv`, `LMIS_MZ_hist_auto.csv`; `--program TARV` files go up as `LMIS_MZ_HIV_auto.csv` / `LMIS_MZ_HIV_hist_auto.csv` | `Files/supply_data/raw/LMIS_data` |
| MW | `LMIS_MW_auto.csv`, `LMIS_MW_hist_auto.csv`, `LMIS_MW_HIV_auto.csv`, `LMIS_MW_HIV_hist_auto.csv` | `Files/supply_data/raw/LMIS_data` |
| NG | each window's extract, `LMIS_NG_yyyy_mm_to_mm.xlsx` | `Files/supply_data/raw/LMIS_data` |
| KE | the two pivot parquet files (see `KENYA.md`) | `Files/supply_data/raw/kenya/...` |

Only the `.csv` masters are uploaded for MZ and MW, never the `.xlsx`, and
never `LMIS_MZ.csv` or the `LMIS_MW_yyyy_mm.csv` archive, which the
notebook manages itself (`fabric.allowed_name_patterns`).

Before replacing a file in Fabric:
- **It refuses if the local file is more than 1% smaller** than the one in
  Fabric (`fabric.max_shrink_pct`), which usually means the local copy is
  behind. Check it, then rerun with `--force-upload` if it's right.
- **It keeps the old one** in `LMIS_data/retired/upload_<run time>/`
  (`fabric.keep_previous`). Clear that folder now and then.

A refused or failed upload exits with code 1 and leaves the local files as
they are. `--no-upload` skips the upload for one run; `fabric.upload: false`
turns it off for a country.

## Project layout

```
config.yaml                          # Mozambique (SIMAM) config - everything hot-swappable
config_malawi.yaml                   # Malawi config - entirely separate from the above
config_nigeria.yaml                  # Nigeria config - also separate
config_kenya.yaml                    # Kenya config - DHIS2 api requests, no browser
run_all.yaml                         # which pipelines run_all runs, in order, with their arguments
.env.example                         # copy to .env, fill in real credentials (both countries)
pyproject.toml                       # dependencies + console script entry points
src/lmis_pipeline/
  config.py         Config.load(path) - config.yaml + env-var credentials (used by both countries)
  logger.py          shared logging setup
  scraper_base.py     shared browser lifecycle, diagnostics, and selector-matching (BaseScraper)
  scraper.py           Mozambique/SIMAM driver: login, open report, download results (LMISScraper)
  malawi_scraper.py     Malawi driver: login, navigate, generate + download report (MalawiScraper)
  nigeria_scraper.py    Nigeria driver: login, pick two month window, export download (NigeriaScraper)
  landing.py           raw downloaded-file staging (shared)
  fabric_upload.py     upload finished outputs to the Fabric lakehouse (shared)
  extract.py            read downloaded file + upsert into master workbook (shared)
  schema_validation.py  pandera structural checks
  reconciliation.py      automated vs. manual-baseline comparison (shared)
  main.py                 Mozambique orchestrator + CLI
  malawi_main.py           Malawi orchestrator + CLI (loops over N months' periods)
  nigeria_main.py          Nigeria orchestrator + CLI (one two month window, lands the xlsx as is)
  kenya_main.py            Kenya orchestrator + CLI (DHIS2 analytics csvs -> parquet -> Fabric, see KENYA.md)
  run_all.py               runs every country's main in turn (jobs in run_all.yaml)
run_data/               gitignored - Mozambique's screenshots, landing zone, extracts, session state
run_data_malawi/        gitignored - same, for Malawi
run_data_nigeria/       gitignored - same, for Nigeria
run_data_kenya/         gitignored - Kenya's landing csvs, parquet extracts, logs
```

## Call graph

```
main.py
 ├─ config.py            Config.load()
 ├─ logger.py             enable_file_logging()
 ├─ scraper.py            open_browser() → LMISScraper:
 │                          ensure_logged_in() → login() → _login_once()
 │                          open_requisition_report() → _wait_for_results_table()
 │                          download_results_xlsx()  (ellipsis icon → Download results → xlsx)
 ├─ landing.py             stage_raw_download(downloaded_path, cfg)
 ├─ extract.py             read_downloaded_file() → pandas DataFrame
 ├─ schema_validation.py   validate_extract(df, schema=LMIS_REQUISITION_SCHEMA)
 ├─ extract.py             upsert_to_excel(df, cfg) → master workbook, deduped on
 │                          Código da instalação + Código do produto + Período de análise
 └─ reconciliation.py      load_baseline(), reconcile(), write_reconciliation_report()
                           (only if --baseline was passed)
```

## Common issues

- **`ImportError: attempted relative import with no known parent package`**
  You ran a file directly instead of through `-m`. See "Why the layout
  matters" above.
- **`ConfigError: Missing required environment variable(s)`**
  `.env` isn't being loaded, or the var names in it don't match
  `credentials.username_env` / `password_env` in `config.yaml`
  (`LMIS_username` / `LMIS_pass` by default).
- **A `first_match()` / `ScraperError` failure on first run**
  Expected the first time.
  Check `run_data/screenshots/<timestamp>_<tag>.png` and the matching
  `_frameN.html` dumps, then update the relevant selector list in
  `config.yaml`.
- **Playwright browser download fails / blocked host**
  Some sandboxed environments block `cdn.playwright.dev`. Run
  `uv run playwright install chromium` from a machine with normal internet
  access.

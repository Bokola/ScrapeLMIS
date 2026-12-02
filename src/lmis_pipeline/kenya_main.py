"""End to end orchestrator for Kenya's consumption data, pulled from the
DHIS2 analytics api at hiskenya.org (no browser):

    work out the months -> for every pivot, group and month request
    analytics.csv -> land each csv untouched -> check its columns ->
    combine each pivot into one parquet file -> upload to the Fabric
    lakehouse (optional)

Moved over from DISC_DHIS2_KE_Consumption_Local_Extraction_final.py. The
requests are built from config_kenya.yaml and match that script's urls
exactly; the output files, their columns and the Fabric folders are the
same, so the Fabric notebook needs no change.

Run with: uv run python -m lmis_pipeline.kenya_main
"""
from __future__ import annotations

import argparse
import re
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import requests
import urllib3

from .config import Config, ConfigError
from .fabric_upload import FabricUploadError, UploadItem, upload_files, upload_wanted
from .logger import enable_file_logging, get_logger
from .periods import month_range, month_window

log = get_logger(__name__)

PERIOD_PATTERN = re.compile(r"^\d{4}(0[1-9]|1[0-2])$")
UNAVAILABLE_STATUS_CODES = {502, 503, 504}
AUTH_STATUS_CODES = {401, 403}
RETRY_STATUS_CODES = {429, 500}


class PipelineError(RuntimeError):
    pass


class AuthenticationError(PipelineError):
    """DHIS2 answered 401 or 403. Never retried, retrying will not fix bad
    credentials and risks a lockout."""


class TransientError(PipelineError):
    """A failure worth retrying: http 429 or 500, or an empty csv."""


class ServerUnavailableError(PipelineError):
    """hiskenya.org could not be reached, or answered 502, 503 or 504.
    Never retried: the run stops instead."""


@dataclass
class TaskResult:
    group: str
    period: str
    rows: int = 0
    path: Path | None = None
    status: str = "not attempted"   # ok, empty, failed, not attempted
    error: str = ""


@dataclass
class PivotRun:
    key: str
    label: str
    results: list[TaskResult] = field(default_factory=list)
    parquet_path: Path | None = None

    @property
    def failed(self) -> list[TaskResult]:
        return [r for r in self.results if r.status in ("failed", "not attempted")]

    @property
    def total_rows(self) -> int:
        return sum(r.rows for r in self.results)


# periods and destinations

def default_periods(cfg: Config) -> list[str]:
    """The current month plus periods.months_back months before it."""
    months_back = int(cfg.get("periods.months_back", 2))
    return [f"{y}{m:02d}" for y, m in month_window(months_back + 1, 0)]


def backfill_periods(start: str) -> list[str]:
    """Every month from start (YYYYMM) to the current month."""
    now = datetime.now()
    start_ym = (int(start[:4]), int(start[4:]))
    if start_ym > (now.year, now.month):
        raise ConfigError(f"--backfill-from {start} is after the current month")
    return [f"{y}{m:02d}" for y, m in month_range(start_ym, (now.year, now.month))]


def check_periods(periods: list[str]) -> list[str]:
    bad = [p for p in periods if not PERIOD_PATTERN.match(p)]
    if bad:
        raise ConfigError(f"Periods must be YYYYMM, got: {', '.join(bad)}")
    if not periods:
        raise ConfigError("No periods to pull")
    return periods


def fabric_dest_dir(cfg: Config, pivot_key: str, periods: list[str], is_backfill: bool) -> str:
    """Same folders as the original script: a fixed folder per pivot for a
    backfill, otherwise <base>/<year of first month>/<first>-<last month>."""
    base = cfg.get("fabric.base_path", "Files/supply_data/raw/kenya").rstrip("/")
    if is_backfill:
        return f"{base}/{cfg.get(f'pivots.{pivot_key}.backfill_dir')}"
    return f"{base}/{periods[0][:4]}/{periods[0][4:6]}-{periods[-1][4:6]}"


# requests

def build_url(cfg: Config, data_elements: list[str], org_units: list[str], period: str) -> str:
    """analytics.csv url for one group and month. Encoded by hand, the same
    way as the original script's urls (: as %3A and ; as %3B), so the
    request is byte for byte the one that script sent."""
    def enc(value: str) -> str:
        return quote(value, safe="-_.~")

    parts = [
        "dimension=" + enc("dx:" + ";".join(data_elements)),
        "dimension=" + enc("ou:" + ";".join(org_units)),
        "dimension=" + enc(f"pe:{period}"),
    ]
    for name, value in (cfg.get("dhis2.params") or {}).items():
        parts.append(f"{name}={enc(str(value))}")
    return f"{cfg.get('dhis2.analytics_url')}?{'&'.join(parts)}"


def fetch_one(
    cfg: Config,
    session: requests.Session,
    url: str,
    dest: Path,
    label: str,
    stop: threading.Event,
) -> int:
    """Download one csv to dest, untouched, and return its number of data
    rows. Retries only what is worth retrying (see config retries:); raises
    ServerUnavailableError or AuthenticationError straight away, without
    retrying, and sets stop so the other requests are not started."""
    attempts = max(1, int(cfg.get("retries.max_attempts", 3)))
    backoff = float(cfg.get("retries.backoff_s", 5))
    timeout = (float(cfg.get("timeouts.connect_s", 10)), float(cfg.get("timeouts.read_s", 120)))
    verify = bool(cfg.get("dhis2.verify_ssl", False))
    last_error = ""

    for attempt in range(1, attempts + 1):
        if stop.is_set():
            raise PipelineError("run stopped before this request was sent")
        try:
            log.info("Requesting %s (attempt %d of %d)", label, attempt, attempts)
            try:
                response = session.get(
                    url, auth=(cfg.username, cfg.password),
                    timeout=timeout, stream=True, verify=verify,
                )
            except requests.exceptions.ConnectionError as e:
                # includes connect timeouts, refused connections, dns and ssl
                # failures: the server is not available, never retried
                stop.set()
                raise ServerUnavailableError(f"{label}: could not reach the server: {e}") from e

            if response.status_code in UNAVAILABLE_STATUS_CODES:
                stop.set()
                raise ServerUnavailableError(f"{label}: server not available (http {response.status_code})")
            if response.status_code in AUTH_STATUS_CODES:
                stop.set()
                raise AuthenticationError(
                    f"{label}: http {response.status_code}, check LMIS_KE_username / LMIS_KE_pass"
                )
            if response.status_code in RETRY_STATUS_CODES:
                raise TransientError(f"http {response.status_code}")
            if response.status_code != 200:
                raise PipelineError(f"{label}: unexpected http {response.status_code}")

            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "wb") as f:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)

            head = dest.read_bytes()[:200].lstrip().lower()
            if head.startswith(b"<"):
                raise PipelineError(
                    f"{label}: got an html page instead of a csv (a login page?), kept at {dest}"
                )
            rows = len(pd.read_csv(dest, dtype=str, keep_default_na=False))
            if rows == 0:
                raise TransientError("the csv has no data rows")
            return rows

        except requests.exceptions.Timeout:
            # the server answered the connection but was too slow, typical for
            # a heavy analytics query, so this is retried
            last_error = f"no response within {timeout[1]:.0f}s"
        except (requests.exceptions.ChunkedEncodingError, requests.exceptions.ConnectionError) as e:
            # the server was reached and started sending, then the connection
            # broke part way through the download
            last_error = f"connection dropped during the download: {e}"
        except TransientError as e:
            last_error = str(e)

        if attempt < attempts:
            wait = backoff * (2 ** (attempt - 1))
            log.warning("%s: %s, trying again in %.0fs", label, last_error, wait)
            stop.wait(wait)

    if last_error == "the csv has no data rows":
        return 0
    raise PipelineError(f"{label}: {last_error} after {attempts} attempts")


def run_pivot(
    cfg: Config,
    session: requests.Session,
    pivot_key: str,
    periods: list[str],
    landing_root: Path,
    stop: threading.Event,
) -> PivotRun:
    """Request every group x month of one pivot. Stops early, leaving the
    rest as not attempted, when the server is unavailable or rejects the
    credentials."""
    pivot = cfg.get(f"pivots.{pivot_key}") or {}
    data_elements: list[str] = pivot.get("data_elements") or []
    groups: dict[str, list[str]] = pivot.get("groups") or {}
    if not data_elements or not groups:
        raise ConfigError(f"pivots.{pivot_key} needs data_elements and groups")

    run = PivotRun(key=pivot_key, label=pivot.get("label", f"pivot {pivot_key}"))
    log.info("=== %s: %d groups x %d months ===", run.label, len(groups), len(periods))

    tasks: dict[Future, TaskResult] = {}
    with ThreadPoolExecutor(max_workers=int(cfg.get("dhis2.max_workers", 3))) as pool:
        for group, org_units in groups.items():
            for period in periods:
                result = TaskResult(group=group, period=period)
                run.results.append(result)
                url = build_url(cfg, data_elements, org_units, period)
                dest = landing_root / f"pivot{pivot_key}" / f"{group}_{period}.csv"
                future = pool.submit(fetch_one, cfg, session, url, dest, f"{group} {period}", stop)
                tasks[future] = result
                result.path = dest

        for future in as_completed(tasks):
            result = tasks[future]
            if future.cancelled():
                continue
            try:
                result.rows = future.result()
                result.status = "ok" if result.rows else "empty"
                if result.rows:
                    log.info("%s %s: %s rows", result.group, result.period, f"{result.rows:,}")
                else:
                    log.warning("%s %s: no data rows", result.group, result.period)
            except (ServerUnavailableError, AuthenticationError) as e:
                result.status, result.error = "failed", str(e)
                log.error("%s", e)
                for other in tasks:
                    other.cancel()
            except PipelineError as e:
                if stop.is_set() and "run stopped" in str(e):
                    result.status, result.error = "not attempted", str(e)
                else:
                    result.status, result.error = "failed", str(e)
                    log.error("%s", e)
            except (requests.RequestException, pd.errors.ParserError, OSError, ValueError) as e:
                # anything else unexpected fails this task only
                result.status, result.error = "failed", f"{type(e).__name__}: {e}"
                log.error("%s %s: %s", result.group, result.period, result.error)

    for future, result in tasks.items():
        if future.cancelled():
            result.status, result.error = "not attempted", "run stopped"
    return run


# combine

def combine_pivot(cfg: Config, run: PivotRun, out_dir: Path) -> Path | None:
    """Combine only the csvs pulled in this run into one parquet file, with
    the same two added columns as the original script: dataset (the group
    name) and periodid (the month requested). The landed csvs are never
    changed."""
    required = cfg.get("validation.required_columns") or []
    frames: list[pd.DataFrame] = []
    for result in run.results:
        if result.status != "ok" or result.path is None:
            continue
        df = pd.read_csv(result.path, dtype=str, keep_default_na=False)
        missing = [c for c in required if c not in df.columns]
        if missing:
            raise PipelineError(
                f"{run.label} {result.group} {result.period}: missing column(s) "
                f"{', '.join(missing)} in {result.path}"
            )
        df["dataset"] = result.group
        df["periodid"] = result.period
        frames.append(df)

    if not frames:
        log.warning("%s: nothing to combine", run.label)
        return None
    combined = pd.concat(frames, ignore_index=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / cfg.get(f"pivots.{run.key}.file_name")
    combined.to_parquet(path, index=False)
    log.info("%s: combined %d csvs into %s (%s rows)", run.label, len(frames), path, f"{len(combined):,}")
    return path


# run

def run(
    cfg: Config,
    periods: list[str],
    pivot_keys: list[str],
    is_backfill: bool,
    upload: bool,
) -> list[PivotRun]:
    now = datetime.now()
    landing_root = Path(cfg.get("output.landing_dir", "./run_data_kenya/landing")) / now.strftime("%Y%m%d_%H%M%S")
    extracts_root = Path(cfg.get("output.extracts_dir", "./run_data_kenya/extracts")) / now.strftime("%Y/%m/%d")

    log.info("Periods: %s", ", ".join(periods))
    log.info("Pivots: %s%s", ", ".join(pivot_keys), " (backfill)" if is_backfill else "")
    if not cfg.get("dhis2.verify_ssl", False):
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    stop = threading.Event()
    runs: list[PivotRun] = []
    with requests.Session() as session:
        for key in pivot_keys:
            if stop.is_set():
                log.error("Skipping pivot %s, the run was stopped", key)
                break
            pivot_run = run_pivot(cfg, session, key, periods, landing_root, stop)
            out_dir = extracts_root / (cfg.get(f"pivots.{key}.local_subdir") or "")
            pivot_run.parquet_path = combine_pivot(cfg, pivot_run, out_dir)
            runs.append(pivot_run)

    if stop.is_set():
        raise PipelineError("Stopped: the server was not available or rejected the login (see above)")

    if upload:
        to_upload: list[UploadItem] = []
        for r in runs:
            if r.parquet_path is None:
                continue
            if r.failed and not cfg.get("fabric.upload_incomplete", False):
                log.error(
                    "Not uploading %s: %d group x month request(s) failed, the file is incomplete "
                    "(kept at %s)", r.label, len(r.failed), r.parquet_path,
                )
                continue
            to_upload.append(UploadItem(r.parquet_path, fabric_dest_dir(cfg, r.key, periods, is_backfill),
                                        r.parquet_path.name))
        if to_upload:
            try:
                upload_files(cfg, to_upload)
            except FabricUploadError as e:
                raise PipelineError(
                    f"Fabric upload failed: {e}. The files are kept locally; "
                    "check that `az login` is still valid"
                ) from e
    return runs


def print_summary(runs: list[PivotRun], periods: list[str]) -> None:
    print("=" * 60)
    print(f"Periods: {', '.join(periods)}")
    for r in runs:
        print(f"[{r.label}] rows: {r.total_rows:,} | failed: {len(r.failed)}")
        print(f"    file: {r.parquet_path or 'none'}")
        for res in r.results:
            if res.status == "empty":
                print(f"    no data: {res.group} {res.period}")
        for res in r.failed:
            print(f"    FAILED: {res.group} {res.period}: {res.error}")
    print("=" * 60)


def parse_pivots(value: str, flag: str) -> list[str]:
    keys = [p.strip() for p in value.split(",") if p.strip()]
    if not keys or set(keys) - {"1", "2"}:
        raise ConfigError(f"{flag} must be 1, 2 or 1,2, got {value!r}")
    return sorted(set(keys))


def main() -> int:
    parser = argparse.ArgumentParser(description="Pull Kenya consumption data from DHIS2 (hiskenya.org)")
    parser.add_argument("--config", default="config_kenya.yaml", type=Path)
    when = parser.add_mutually_exclusive_group()
    when.add_argument("--periods", help="explicit months, e.g. 202603,202604,202605")
    when.add_argument(
        "--backfill-from", metavar="YYYYMM",
        help="every month from YYYYMM to now, both pivots, uploaded to the fixed backfill folders",
    )
    parser.add_argument("--pivots", default="1,2", help="1, 2 or 1,2 (default); ignored for a backfill")
    parser.add_argument("--backfill-pivots", default="1,2", help="restrict a backfill to 1 or 2 (rare)")
    parser.add_argument("--no-upload", action="store_true", help="extract only, do not upload to Fabric")
    args = parser.parse_args()

    try:
        cfg = Config.load(args.config)
    except ConfigError as e:
        log.error("Config error: %s", e)
        return 1

    log_path = enable_file_logging(cfg.get("output.log_dir", "./run_data_kenya/logs"))
    log.info("Logging this run to %s", log_path)

    try:
        is_backfill = bool(args.backfill_from)
        if is_backfill:
            periods = check_periods(backfill_periods(args.backfill_from.strip()))
            pivot_keys = parse_pivots(args.backfill_pivots, "--backfill-pivots")
            if args.pivots != "1,2":
                log.info("--pivots is ignored for a backfill, use --backfill-pivots to restrict it")
            if args.backfill_from.strip() != "202401":
                log.info("The backfill folders keep their fixed names whatever month it starts from")
        elif args.periods:
            periods = check_periods([p.strip() for p in args.periods.split(",") if p.strip()])
            pivot_keys = parse_pivots(args.pivots, "--pivots")
        else:
            periods = default_periods(cfg)
            pivot_keys = parse_pivots(args.pivots, "--pivots")

        upload = upload_wanted(cfg, args.no_upload)
        runs = run(cfg, periods, pivot_keys, is_backfill, upload)
    except (PipelineError, AuthenticationError, ConfigError) as e:
        log.error("Pipeline failed: %s", e)
        return 1

    print_summary(runs, periods)
    return 1 if any(r.failed for r in runs) else 0


if __name__ == "__main__":
    sys.exit(main())

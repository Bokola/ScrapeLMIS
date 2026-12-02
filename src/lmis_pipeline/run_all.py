"""Run every country's pipeline one after another, locally.

The jobs and their order are in run_all.yaml. Each job runs as its own
python process (the same as typing its `uv run python -m ...` command), so
one country's browser, logging or failure can't affect the next. A failed
job is reported and the next one still runs; the exit code is 1 if any job
failed.

    uv run python -m lmis_pipeline.run_all                  # every enabled job
    uv run python -m lmis_pipeline.run_all --only MZ-FP,KE  # just these
    uv run python -m lmis_pipeline.run_all --skip MW-HIV
    uv run python -m lmis_pipeline.run_all --no-upload      # passed on to every job
    uv run python -m lmis_pipeline.run_all --list           # show the jobs, run nothing
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import yaml

from .logger import enable_file_logging, get_logger

log = get_logger(__name__)


class ConfigError(RuntimeError):
    pass


@dataclass
class Job:
    name: str
    module: str
    args: list[str]
    enabled: bool = True


@dataclass
class Outcome:
    job: Job
    exit_code: int | None   # none when not run
    seconds: float = 0.0


def load_jobs(path: Path) -> tuple[list[Job], str]:
    if not path.is_file():
        raise ConfigError(f"{path} not found, run from the project folder")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    jobs: list[Job] = []
    for i, raw in enumerate(data.get("jobs") or []):
        if not raw.get("name") or not raw.get("module"):
            raise ConfigError(f"{path}: job {i + 1} needs a name and a module")
        jobs.append(Job(str(raw["name"]), str(raw["module"]), [str(a) for a in raw.get("args") or []],
                        bool(raw.get("enabled", True))))
    names = [j.name.upper() for j in jobs]
    if len(set(names)) != len(names):
        raise ConfigError(f"{path}: job names must be unique")
    if not jobs:
        raise ConfigError(f"{path}: no jobs")
    return jobs, str(data.get("log_dir", "./run_data/run_all_logs"))


def pick(jobs: list[Job], only: str | None, skip: str | None) -> list[Job]:
    def names(value: str | None) -> set[str]:
        return {n.strip().upper() for n in (value or "").split(",") if n.strip()}

    known = {j.name.upper() for j in jobs}
    wanted, unwanted = names(only), names(skip)
    unknown = (wanted | unwanted) - known
    if unknown:
        raise ConfigError(f"unknown job(s) {', '.join(sorted(unknown))}; jobs are {', '.join(j.name for j in jobs)}")
    if wanted:
        # --only runs the named jobs even if they are disabled in the file
        chosen = [j for j in jobs if j.name.upper() in wanted]
    else:
        chosen = [j for j in jobs if j.enabled]
    return [j for j in chosen if j.name.upper() not in unwanted]


def run_job(job: Job, extra: list[str]) -> Outcome:
    command = [sys.executable, "-m", job.module, *job.args, *extra]
    log.info("=== %s: starting: python %s ===", job.name, " ".join(command[1:]))
    started = time.monotonic()
    code = subprocess.run(command, check=False).returncode
    outcome = Outcome(job, code, time.monotonic() - started)
    if code == 0:
        log.info("=== %s: finished OK in %s ===", job.name, minutes(outcome.seconds))
    else:
        log.error("=== %s: FAILED with exit code %d after %s ===", job.name, code, minutes(outcome.seconds))
    return outcome


def minutes(seconds: float) -> str:
    return f"{int(seconds // 60)}m {int(seconds % 60):02d}s"


def summary(outcomes: list[Outcome]) -> str:
    lines = ["", "Run summary", "-" * 44]
    for o in outcomes:
        if o.exit_code is None:
            status = "not run (stopped)"
        elif o.exit_code == 0:
            status = "OK"
        else:
            status = f"FAILED (exit {o.exit_code})"
        lines.append(f"{o.job.name:<10} {status:<20} {minutes(o.seconds) if o.exit_code is not None else ''}")
    lines.append("-" * 44)
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run every LMIS pipeline one after another")
    parser.add_argument("--jobs", default="run_all.yaml", type=Path, help="job list (default run_all.yaml)")
    parser.add_argument("--only", help="comma separated job names to run, e.g. MZ-FP,KE")
    parser.add_argument("--skip", help="comma separated job names to leave out")
    parser.add_argument("--no-upload", action="store_true", help="pass --no-upload to every job")
    parser.add_argument("--list", action="store_true", help="show the jobs that would run, then stop")
    args = parser.parse_args()

    try:
        jobs, log_dir = load_jobs(args.jobs)
        chosen = pick(jobs, args.only, args.skip)
    except (ConfigError, yaml.YAMLError) as e:
        log.error("%s", e)
        return 1
    if not chosen:
        log.error("No jobs to run")
        return 1

    extra = ["--no-upload"] if args.no_upload else []
    if args.list:
        for j in chosen:
            print(f"{j.name:<10} python -m {' '.join([j.module, *j.args, *extra])}")
        return 0

    log_path = enable_file_logging(log_dir)
    log.info("Logging this run to %s (each job also writes its own log)", log_path)
    log.info("Jobs: %s", ", ".join(j.name for j in chosen))

    outcomes: list[Outcome] = []
    try:
        for job in chosen:
            outcomes.append(run_job(job, extra))
    except KeyboardInterrupt:
        log.error("Stopped with Ctrl+C during %s", chosen[len(outcomes)].name)
        outcomes.append(Outcome(chosen[len(outcomes)], 130))
    outcomes += [Outcome(j, None) for j in chosen[len(outcomes):]]

    log.info("%s", summary(outcomes))
    return 0 if all(o.exit_code == 0 for o in outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())

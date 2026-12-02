"""Upload finished output files to the Fabric lakehouse, shared by every
country's pipeline.

Each pipeline decides WHICH files to upload and where (UploadItem); this
module only does the upload, with the safety checks set in the country's
config under fabric:

    allowed_name_patterns   a file may only be uploaded under a name matching
                            one of these, so a typo in --master-basename can
                            never overwrite a file the notebook manages itself
                            (like LMIS_MZ.csv)
    max_shrink_pct          refuse to replace a file in Fabric with one this
                            much smaller, a sign the local copy is behind
                            (--force-upload overrides it for one run)
    keep_previous           move the file being replaced to
                            <folder>/retired/upload_<run time>/ instead of
                            overwriting it

Sign in, first that works (get_credential):
  1. a service principal, if LMIS_FABRIC_CLIENT_ID and LMIS_FABRIC_CLIENT_SECRET
     are set (.env); the only one meant for an unattended server
  2. your `az login` token
  3. a saved browser sign in: after one browser sign in, the token is kept in
     the Windows user's encrypted cache and reused silently for about 90 days
  4. a new browser sign in window, only if fabric.allow_browser_sign_in is true

Sign in once by hand, or check which one works, with:
    uv run python -m lmis_pipeline.fabric_upload --sign-in
    uv run python -m lmis_pipeline.fabric_upload --check
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import Config, ConfigError
from .logger import get_logger

log = get_logger(__name__)

STORAGE_SCOPE = "https://storage.azure.com/.default"
CACHE_NAME = "lmis_pipeline_fabric"
DEFAULT_RECORD = "~/.lmis_pipeline/fabric_sign_in.json"


class FabricUploadError(RuntimeError):
    """An upload was refused or failed. The local files are untouched."""


@dataclass
class UploadItem:
    local_path: Path
    dest_dir: str        # folder under the lakehouse, e.g. Files/supply_data/raw/LMIS_data
    remote_name: str     # file name in Fabric


def remote_name_for(cfg: Config, local_name: str) -> str:
    """The name a local file gets in Fabric: fabric.remote_names maps a
    local file name to another one (e.g. LMIS_MZ_TARV_auto.csv to the
    LMIS_MZ_HIV_auto.csv the HIV notebook reads), otherwise it keeps its
    name."""
    return (cfg.get("fabric.remote_names") or {}).get(local_name, local_name)


def check_allowed(cfg: Config, items: list[UploadItem]) -> None:
    patterns = cfg.get("fabric.allowed_name_patterns") or []
    if not patterns:
        return
    bad = [i.remote_name for i in items if not any(re.fullmatch(p, i.remote_name) for p in patterns)]
    if bad:
        raise FabricUploadError(
            f"Not uploading {', '.join(bad)}: the name doesn't match fabric.allowed_name_patterns "
            f"{patterns}, so it isn't a file the notebooks read (check --master-basename)"
        )


def _record_path(cfg: Config) -> Path:
    return Path(cfg.get("fabric.sign_in_record", DEFAULT_RECORD)).expanduser()


def _browser_sign_in(cfg: Config):
    """Open a browser sign in window, keep the token in the encrypted cache
    and save which account it was, so later runs can sign in silently."""
    from azure.identity import (
        InteractiveBrowserCredential,
        TokenCachePersistenceOptions,
    )

    credential = InteractiveBrowserCredential(
        tenant_id=cfg.get("fabric.tenant_id"),
        cache_persistence_options=TokenCachePersistenceOptions(name=CACHE_NAME),
    )
    record = credential.authenticate(scopes=[STORAGE_SCOPE])
    path = _record_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record.serialize(), encoding="utf-8")
    log.info("Signed in as %s; later runs reuse this sign in (record at %s)", record.username, path)
    return credential


def get_credential(cfg: Config, allow_prompt: bool | None = None):
    """The first credential that can get a token, trying them in the order
    in the module docstring. Raises FabricUploadError if none can."""
    from azure.core.exceptions import ClientAuthenticationError
    from azure.identity import (
        AuthenticationRecord,
        AzureCliCredential,
        ClientSecretCredential,
        InteractiveBrowserCredential,
        TokenCachePersistenceOptions,
    )

    tenant = cfg.get("fabric.tenant_id")
    if allow_prompt is None:
        allow_prompt = bool(cfg.get("fabric.allow_browser_sign_in", True))
    tried: list[str] = []

    client_id = os.environ.get(cfg.get("fabric.client_id_env", "LMIS_FABRIC_CLIENT_ID"), "")
    secret = os.environ.get(cfg.get("fabric.client_secret_env", "LMIS_FABRIC_CLIENT_SECRET"), "")
    if client_id and secret:
        # when a service principal is set up it is the only method used, so
        # a wrong secret fails clearly instead of falling back to a person
        credential = ClientSecretCredential(tenant, client_id, secret)
        try:
            credential.get_token(STORAGE_SCOPE)
        except ClientAuthenticationError as e:
            raise FabricUploadError(f"service principal sign in failed: {e}") from e
        log.info("Fabric sign in: service principal %s", client_id)
        return credential

    attempts = [("az login", lambda: AzureCliCredential(tenant_id=tenant))]
    path = _record_path(cfg)
    if path.is_file():
        def saved():
            return InteractiveBrowserCredential(
                tenant_id=tenant,
                cache_persistence_options=TokenCachePersistenceOptions(name=CACHE_NAME),
                authentication_record=AuthenticationRecord.deserialize(path.read_text(encoding="utf-8")),
                disable_automatic_authentication=True,   # never opens a window
            )
        attempts.append(("saved browser sign in", saved))

    for label, make in attempts:
        try:
            credential = make()
            credential.get_token(STORAGE_SCOPE)
        except (ClientAuthenticationError, ValueError, OSError) as e:  # this method can't, try the next
            tried.append(f"{label}: {type(e).__name__}")
            continue
        log.info("Fabric sign in: %s", label)
        return credential

    if allow_prompt:
        log.info("No silent Fabric sign in worked (%s), opening a browser window", "; ".join(tried))
        try:
            return _browser_sign_in(cfg)
        except (ClientAuthenticationError, OSError) as e:
            tried.append(f"browser sign in: {type(e).__name__}: {e}")
    raise FabricUploadError(
        "no Fabric sign in worked (" + "; ".join(tried) + "). On this machine run "
        "`uv run python -m lmis_pipeline.fabric_upload --sign-in` once, or set up a service principal"
    )


def _service(cfg: Config):
    from azure.storage.filedatalake import DataLakeServiceClient

    # connection_timeout is also the socket timeout while a request body is
    # being sent; the SDK default (20 s) is too short for a slow link
    return DataLakeServiceClient(
        cfg.get("fabric.account_url"),
        credential=get_credential(cfg),
        connection_timeout=int(cfg.get("fabric.timeout_s", 120)),
        read_timeout=int(cfg.get("fabric.timeout_s", 120)),
    )


def _ensure_dir(file_system, path: str) -> None:
    from azure.core.exceptions import ResourceExistsError

    try:
        file_system.get_directory_client(path).create_directory()
    except ResourceExistsError:
        pass  # already there


def upload_files(cfg: Config, items: list[UploadItem], force: bool = False) -> list[str]:
    """Upload every item with one sign in and return the Fabric paths written.
    Stops at the first refused or failed item and raises FabricUploadError;
    files already uploaded stay uploaded."""
    from azure.core.exceptions import ResourceNotFoundError

    if not items:
        return []
    check_allowed(cfg, items)
    workspace = cfg.get("fabric.workspace")
    lakehouse = cfg.get("fabric.lakehouse")
    max_shrink = cfg.get("fabric.max_shrink_pct")
    keep_previous = bool(cfg.get("fabric.keep_previous", False))
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    # send each file in small pieces, each its own request, instead of the
    # SDK's 100 MB default that sends a whole file in one request
    chunk = int(float(cfg.get("fabric.chunk_mb", 4)) * 1024 * 1024)

    try:
        file_system = _service(cfg).get_file_system_client(workspace)
    except FabricUploadError:
        raise
    except Exception as e:
        raise FabricUploadError(f"could not connect to Fabric: {type(e).__name__}: {e}") from e

    written: list[str] = []
    for item in items:
        folder = f"{lakehouse}/{item.dest_dir.strip('/')}"
        target = f"{folder}/{item.remote_name}"
        local_size = item.local_path.stat().st_size
        try:
            _ensure_dir(file_system, folder)
            existing = file_system.get_file_client(target)
            try:
                remote_size = existing.get_file_properties().size
            except ResourceNotFoundError:
                remote_size = None

            shrinks = (remote_size and max_shrink is not None and not force
                       and local_size < remote_size * (1 - float(max_shrink) / 100))
            if shrinks:
                raise FabricUploadError(
                    f"Not replacing {item.dest_dir}/{item.remote_name}: the local file is "
                    f"{local_size:,} bytes, the one in Fabric {remote_size:,} bytes "
                    f"({(1 - local_size / remote_size) * 100:.1f}% smaller, limit "
                    f"fabric.max_shrink_pct {max_shrink}%). The local copy may be behind; check it, "
                    "then rerun with --force-upload if it's right"
                )

            log.info("Uploading %s (%s bytes) to %s/%s", item.local_path.name, f"{local_size:,}",
                     item.dest_dir, item.remote_name)
            if remote_size is None or not keep_previous:
                with open(item.local_path, "rb") as f:
                    existing.upload_data(f, overwrite=True, chunk_size=chunk, max_concurrency=1)
            else:
                # upload beside it first, so the file in fabric is only
                # replaced once the new one is complete
                _ensure_dir(file_system, f"{folder}/_uploading")
                staged = file_system.get_file_client(f"{folder}/_uploading/{item.remote_name}")
                with open(item.local_path, "rb") as f:
                    staged.upload_data(f, overwrite=True, chunk_size=chunk, max_concurrency=1)
                retired_dir = f"{folder}/retired/upload_{stamp}"
                _ensure_dir(file_system, retired_dir)
                existing.rename_file(f"{workspace}/{retired_dir}/{item.remote_name}")
                try:
                    staged.rename_file(f"{workspace}/{target}")
                except Exception:
                    # put the previous file back before giving up
                    file_system.get_file_client(f"{retired_dir}/{item.remote_name}").rename_file(
                        f"{workspace}/{target}")
                    raise
                log.info("Previous %s kept in %s/retired/upload_%s/", item.remote_name, item.dest_dir, stamp)
        except FabricUploadError:
            raise
        except Exception as e:
            raise FabricUploadError(
                f"uploading {item.local_path.name} to {item.dest_dir}/{item.remote_name} failed: "
                f"{type(e).__name__}: {e}"
            ) from e
        log.info("Uploaded %s/%s", item.dest_dir, item.remote_name)
        written.append(f"{item.dest_dir}/{item.remote_name}")
    return written


def upload_wanted(cfg: Config, no_upload: bool) -> bool:
    if no_upload:
        log.info("Fabric upload skipped (--no-upload)")
        return False
    if not cfg.get("fabric.upload", False):
        log.info("Fabric upload skipped (fabric.upload is false in the config)")
        return False
    return True


def add_upload_arguments(parser) -> None:
    """--no-upload and --force-upload, the same for every country."""
    parser.add_argument("--no-upload", action="store_true", help="don't upload the output to Fabric this run")
    parser.add_argument(
        "--force-upload", action="store_true",
        help="upload even if the file in Fabric is bigger than the local one (fabric.max_shrink_pct)",
    )


def upload_outputs(cfg: Config, paths: list[Path], no_upload: bool, force: bool) -> int:
    """Upload finished output files to fabric.dest_dir under their Fabric
    names. Returns 0 if they were uploaded or the upload is switched off, 1
    if it was refused or failed (the local files are kept either way)."""
    if not paths or not upload_wanted(cfg, no_upload):
        return 0
    dest_dir = cfg.get("fabric.dest_dir")
    if not dest_dir:
        log.error("Fabric upload skipped: fabric.dest_dir is not set in the config")
        return 1
    items = [UploadItem(p, dest_dir, remote_name_for(cfg, p.name)) for p in paths]
    try:
        written = upload_files(cfg, items, force=force)
    except FabricUploadError as e:
        log.error("Fabric upload failed: %s. The local files are kept; check that `az login` is still valid", e)
        return 1
    for path in written:
        print(f"Uploaded to Fabric: {path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Sign in to Fabric for the uploads, or check the sign in")
    parser.add_argument("--config", default="config.yaml", type=Path,
                        help="any country config, for its fabric: block (default config.yaml)")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--sign-in", action="store_true",
                      help="open a browser sign in now and save it, so later runs sign in silently")
    what.add_argument("--check", action="store_true",
                      help="show which sign in method works now, without opening a window")
    args = parser.parse_args()
    from azure.core.exceptions import ClientAuthenticationError

    try:
        cfg = Config.load(args.config)
    except ConfigError as e:
        log.error("Config error: %s", e)
        return 1
    try:
        if args.sign_in:
            _browser_sign_in(cfg)
        else:
            get_credential(cfg, allow_prompt=False)
    except FabricUploadError as e:
        log.error("%s", e)
        return 1
    except (ClientAuthenticationError, OSError) as e:
        log.error("Sign in failed: %s: %s", type(e).__name__, e)
        return 1
    print("Fabric sign in OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())


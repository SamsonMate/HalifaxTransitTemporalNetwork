"""Nightly uploader: raw day tars, parsed days, static snapshots to Azure Blob; local retention.

Idempotent: anything not marked ``.uploaded`` is retried on the next run, and
nothing without ``.uploaded`` is ever deleted.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import shutil
import subprocess
import tarfile
import time
from datetime import date as Date
from datetime import timedelta
from pathlib import Path
from typing import Callable

import requests

from .common import atomic_write, date_dirs, fmt_gb, free_bytes, local_date, truncate_error
from .config import Config
from .heartbeat import ping
from .static import file_sha256, snapshots

log = logging.getLogger(__name__)

UPLOADED = ".uploaded"
STATIC_LEDGER = ".uploaded"  # inside static/: "<name> <sha256>" per uploaded snapshot
TMP_DIR = ".upload-tmp"
LOCK_FILE = ".upload.lock"
AZCOPY_TIMEOUT_S = 4 * 3600
TAR_DISK_MARGIN = 256 * 1024 * 1024


class Uploader:
    def __init__(
        self,
        cfg: Config,
        run: Callable = subprocess.run,
        now: Callable[[], float] = time.time,
        post: Callable = requests.post,
        azcopy_bin: str = "azcopy",
    ):
        self.cfg, self.run, self.now, self.post = cfg, run, now, post
        self.azcopy_bin = azcopy_bin
        self.root = cfg.archive_root
        self.container = cfg.container_url
        self.failures: list[str] = []

    # -- azcopy ------------------------------------------------------------
    def azcopy(self, *args: str) -> tuple[bool, str]:
        cmd = [self.azcopy_bin, "copy", *args]
        try:
            proc = self.run(cmd, capture_output=True, text=True, timeout=AZCOPY_TIMEOUT_S)
        except FileNotFoundError:
            return False, f"{self.azcopy_bin} not found on PATH"
        except subprocess.TimeoutExpired:
            return False, f"azcopy timed out after {AZCOPY_TIMEOUT_S}s"
        if proc.returncode == 0:
            return True, ""
        out = "\n".join(x for x in (proc.stdout or "", proc.stderr or "") if x).strip()
        tail = " | ".join(out.splitlines()[-6:])
        return False, f"azcopy exit {proc.returncode}: {tail}"[:1000]

    def _fail(self, what: str, err: str) -> None:
        msg = f"{what}: {err}"
        log.error("upload failed: %s", msg)
        self.failures.append(msg)

    # -- steps -------------------------------------------------------------
    def upload_raw_days(self, today: str) -> None:
        tmp_dir = self.root / TMP_DIR
        for day in date_dirs(self.root):
            if day.name >= today or (day / UPLOADED).exists():
                continue
            tar = tmp_dir / f"{day.name}.tar"
            try:
                files = _day_files(day)
                need = sum(p.stat().st_size for p in files) + 10 * 1024 * len(files) + TAR_DISK_MARGIN
                free = free_bytes(self.root)
                if free < need:
                    self._fail(f"raw {day.name}", f"not enough disk for tar ({fmt_gb(free)} free, need {fmt_gb(need)})")
                    continue
                tmp_dir.mkdir(exist_ok=True)
                build_tar(day, files, tar)
                sha = file_sha256(tar)
                blob = f"{self.container}/raw/{day.name}.tar"
                log.info("raw %s: uploading %d files, %s", day.name, len(files), fmt_gb(tar.stat().st_size))
                ok, err = self.azcopy(str(tar), blob, "--put-md5", "--overwrite=ifSourceNewer")
                if not ok:
                    self._fail(f"raw {day.name}", err)
                    continue
                atomic_write(day / UPLOADED, f"{blob}\nsha256={sha}\n".encode())
                log.info("raw %s: uploaded (sha256=%s)", day.name, sha)
            except Exception as e:
                self._fail(f"raw {day.name}", truncate_error(e, 500))
            finally:
                with contextlib.suppress(OSError):
                    tar.unlink()

    def upload_parsed_days(self) -> None:
        for day in date_dirs(self.root / "parsed"):
            if (day / UPLOADED).exists() or not (day / "parse_report.json").exists():
                continue
            try:
                dest = f"{self.container}/parsed/"
                log.info("parsed %s: uploading", day.name)
                ok, err = self.azcopy(str(day), dest, "--recursive", "--put-md5", "--exclude-pattern=*.tmp")
                if not ok:
                    self._fail(f"parsed {day.name}", err)
                    continue
                atomic_write(day / UPLOADED, f"{dest}{day.name}/\n".encode())
                log.info("parsed %s: uploaded", day.name)
            except Exception as e:
                self._fail(f"parsed {day.name}", truncate_error(e, 500))

    def upload_static(self) -> None:
        static_dir = self.root / "static"
        ledger_path = static_dir / STATIC_LEDGER
        ledger = _read_ledger(ledger_path)
        for snap in snapshots(static_dir):
            try:
                sha = file_sha256(snap)
                if ledger.get(snap.name) == sha:
                    continue
                # A same-day snapshot whose content changed after upload must replace the blob.
                overwrite = "true" if snap.name in ledger else "false"
                ok, err = self.azcopy(
                    str(snap), f"{self.container}/static/{snap.name}", "--put-md5", f"--overwrite={overwrite}"
                )
                if not ok:
                    self._fail(f"static {snap.name}", err)
                    continue
                ledger[snap.name] = sha
                atomic_write(ledger_path, "".join(f"{n} {s}\n" for n, s in sorted(ledger.items())).encode())
                log.info("static %s: uploaded", snap.name)
            except Exception as e:
                self._fail(f"static {snap.name}", truncate_error(e, 500))

    def apply_retention(self, today: str) -> list[Path]:
        cutoff = (Date.fromisoformat(today) - timedelta(days=self.cfg.retention_days)).isoformat()
        deleted = []
        for parent in (self.root, self.root / "parsed"):
            for day in date_dirs(parent):
                if day.name >= cutoff:
                    continue
                if not (day / UPLOADED).exists():
                    log.warning("retention: keeping %s (not uploaded yet)", day)
                    continue
                try:
                    shutil.rmtree(day)
                    deleted.append(day)
                    log.info("retention: deleted %s", day)
                except OSError as e:
                    self._fail(f"retention {day}", truncate_error(e))
        return deleted

    # -- entry point -------------------------------------------------------
    def run_all(self) -> int:
        if not self.container:
            log.error("upload.container_url is not set")
            return 2
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / LOCK_FILE, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log.warning("another upload is already running; exiting")
                return 0
            shutil.rmtree(self.root / TMP_DIR, ignore_errors=True)
            today = local_date(self.now(), self.cfg.tz)
            for step in (
                lambda: self.upload_raw_days(today),
                self.upload_parsed_days,
                self.upload_static,
                lambda: self.apply_retention(today),
            ):
                try:
                    step()
                except Exception as e:
                    self._fail("upload step", truncate_error(e, 500))
        if self.failures:
            summary = f"upload: {len(self.failures)} failure(s): " + " || ".join(self.failures)
            ping(self.cfg.healthcheck_url, "/fail", summary[:9000], self.post)
            return 1
        log.info("upload: all done")
        return 0


def _day_files(day: Path) -> list[Path]:
    out = []
    for dirpath, dirnames, filenames in os.walk(day):
        dirnames.sort()
        for name in sorted(filenames):
            if name.endswith(".tmp") or name == UPLOADED:
                continue
            out.append(Path(dirpath) / name)
    return out


def build_tar(day: Path, files: list[Path], dest: Path) -> None:
    """Uncompressed tar with members under ``YYYY-MM-DD/``; written via ``.part`` + rename."""
    part = dest.with_name(dest.name + ".part")
    try:
        with tarfile.open(part, "w", format=tarfile.PAX_FORMAT) as tf:
            for p in files:
                tf.add(p, arcname=str(p.relative_to(day.parent)), recursive=False)
        with open(part, "rb+") as f:
            os.fsync(f.fileno())
        os.replace(part, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink()
        raise


def _read_ledger(path: Path) -> dict[str, str]:
    ledger = {}
    with contextlib.suppress(FileNotFoundError):
        for line in path.read_text().splitlines():
            parts = line.split()
            if len(parts) == 2:
                ledger[parts[0]] = parts[1]
    return ledger

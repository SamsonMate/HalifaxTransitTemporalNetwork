# Halifax Transit realtime collector: implementation instructions

You are implementing a long-running collector that archives Halifax Transit's GTFS-Realtime feeds and its static schedule for about one month. A nightly job uploads finished days to Azure Blob Storage. The collector **only saves raw data**; all interpretation happens later in the parser (`PARSER_IMPLEMENTATION.md`). Its output layout is the parser's input contract, so follow it exactly.

## Ground rules

- **Gaps are unrecoverable.** Missed data cannot be fetched later, so the collector must keep running through any single failure: network errors, bad responses, a full disk, an unparseable feed. Record every failure. Never crash the loop.
- Python ≥ 3.11. Dependencies: `requests`, `gtfs-realtime-bindings>=3.0.0` (used only to check that a response is a valid feed), `pytest`; stdlib `tomllib`, `zoneinfo`, `hashlib`, `gzip`, `tarfile`, `threading`. Uploads use the `azcopy` v10 binary.
- Target: a Linux Azure B1s VM (1 vCPU, 1 GiB RAM) under systemd. The owner provisions the VM, storage account and managed identity. You provide code, config and systemd units.
- All timestamps are UTC epoch seconds. Folder dates are the **local `America/Halifax` date of the fetch time**. DST ends 2026-11-01, so that folder covers 25 hours. That is expected and correct.
- Every file a reader can see is complete: write to `*.tmp` in the same directory, `fsync`, then `os.replace`.

## Sources

| Feed | URL | Interval |
|---|---|---|
| `vehicles` | `https://gtfs.halifax.ca/realtime/Vehicle/VehiclePositions.pb` | 15 s |
| `tripupdates` | `https://gtfs.halifax.ca/realtime/TripUpdate/TripUpdates.pb` | 45 s |
| `alerts` | `https://gtfs.halifax.ca/realtime/Alert/Alerts.pb` | 45 s |
| static | `https://gtfs.halifax.ca/static/google_transit.zip` (catalogued as `http://`; if HTTPS fails, retry once over HTTP and log it) | daily check at 03:30 local, and at startup |

Use a `User-Agent` such as `halifax-transit-delay-research/1.0`. Do not add an email address. Typical sizes, measured on 8 Oct 2026, raw/gzipped: trip updates ~1.1 MB/0.21 MB, vehicles ~16 KB/7 KB, alerts ~100 KB/13 KB.

## Output layout (the parser's input contract)

```
<archive_root>/
  YYYY-MM-DD/
    vehicles/vehicles_<fetch_epoch>.pb.gz
    tripupdates/tripupdates_<fetch_epoch>.pb.gz
    alerts/alerts_<fetch_epoch>.pb.gz
    manifest.csv
    .uploaded                      # written by the uploader after a verified upload
  static/
    YYYY-MM-DD_google_transit.zip  # date of download; saved only when its content changed
  parsed/YYYY-MM-DD/...            # written by the parser, uploaded by the uploader
```

`manifest.csv`: one row per fetch attempt, appended and flushed immediately. All three feed threads write through one lock-protected writer.

`fetch_utc, feed, status, http_status, bytes_raw, bytes_gz, header_ts, entities, elapsed_ms, error`

`status` ∈ {`saved`, `unchanged`, `http_error`, `timeout`, `invalid`, `error`}. `error` holds the exception text, truncated to 200 characters.

## Fetch loop (`fetch.py`)

Run one thread per realtime feed, each with its own `requests.Session`. Per tick:

1. `GET` with `timeout=(5, 20)`.
2. Non-200 → `http_error`. Exception → `timeout` or `error`. Record the row, then wait for the next tick. Never retry within a tick, because the next tick comes soon.
3. Parse the body as `FeedMessage`. If parsing fails or `header.timestamp` is 0 → `invalid`, not saved. This catches HTML error pages.
4. If the body's SHA-256 equals the last saved body for this feed → `unchanged`, not saved. Most 15 s vehicle fetches will land here.
5. Otherwise gzip it (level 6), write it atomically to `YYYY-MM-DD/<feed>/<feed>_<fetch_epoch>.pb.gz`, and record `saved` with `header_ts` and the entity count.

**Cadence:** schedule ticks at `t0 + k·interval` on `time.monotonic()`. If a tick overruns, skip the missed slots instead of firing a burst. Do not adjust the interval for failures. The feed host has handled 1 request per 15 s plus 2 per 45 s without issue.

**Shutdown:** on SIGTERM, set a stop event, let each in-flight write finish, then exit 0.

## Static snapshots (`static.py`)

Check at startup and daily at 03:30 local, in a fourth thread. Download to `.tmp` and verify it is a zip containing `feed_info.txt`, `stop_times.txt`, `trips.txt` and `shapes.txt`. Save it as `static/YYYY-MM-DD_google_transit.zip` only if its SHA-256 differs from the newest saved snapshot. Log `feed_version`, `feed_start_date` and `feed_end_date`. The current schedule (version `2026_08_August_20260806`) ends **2026-11-29**. The parser picks the newest snapshot dated on or before each service date, so checking daily also catches a schedule that changes mid-week.

## Monitoring (`heartbeat.py`)

- **Healthchecks.io.** The ping URL lives in the config and must never be logged. Every 5 minutes:
  - If each realtime feed recorded at least one `saved` or `unchanged` fetch in the last 5 minutes, no feed's `header_ts` is older than its `max_unchanged_s`, and free disk is ≥ 2 GB, `POST <url>` with a one-line status.
  - Otherwise, `POST <url>/fail` with the reason: which feed is stale (no successful fetch) or frozen (it answers, but keeps sending the same snapshot), or the free space.

  The owner sets the check to period 5 min, grace 10 min.
- **Daily log line** at local midnight, for the day just ended: per feed, the count of each `status`, bytes saved, and free disk space.
- Log to stdout, which goes to the journal. No separate log files.

## Uploader (`upload.py`, nightly systemd timer at 06:00 local)

The uploader runs after the parser's 05:00 job and is idempotent. Each run:

1. **Raw days:** for each `YYYY-MM-DD/` folder strictly before today (local) with no `.uploaded`:
   - Build an uncompressed `YYYY-MM-DD.tar` in a temp directory on the same disk. The files inside are already gzipped.
   - `azcopy copy <tar> <container_url>/raw/YYYY-MM-DD.tar --put-md5 --overwrite=ifSourceNewer`.
   - On exit code 0, write `.uploaded` (containing the blob URL and the tar's SHA-256), then delete the tar.
2. **Parsed days:** for each `parsed/YYYY-MM-DD/` that has `parse_report.json` and no `.uploaded`: `azcopy copy <dir> <container_url>/parsed/ --recursive --put-md5`, then write `.uploaded`.
3. **Static:** `azcopy copy` each snapshot to `<container_url>/static/`. azcopy skips files that already exist when `--overwrite=false` is set.
4. **Retention:** delete raw day folders and parsed day folders **older than `retention_days` (7) that have `.uploaded`**. Never delete a folder without `.uploaded`. Keep static snapshots locally forever, since they total a few MB.

Authenticate with the VM's managed identity: set `AZCOPY_AUTO_LOGIN_TYPE=MSI` in the unit's environment. No secrets on disk. If an upload fails, ping `<hc_url>/fail` with the azcopy error and exit non-zero. The next night retries, since nothing was marked uploaded.

## Config (`/etc/halifax/collector.toml`)

```toml
archive_root = "/data/archive"
timezone = "America/Halifax"
user_agent = "halifax-transit-delay-research/1.0"

[feeds.vehicles]
url = "https://gtfs.halifax.ca/realtime/Vehicle/VehiclePositions.pb"
interval_s = 15
max_unchanged_s = 900      # alert if the feed's own timestamp is older than this

[feeds.tripupdates]
url = "https://gtfs.halifax.ca/realtime/TripUpdate/TripUpdates.pb"
interval_s = 45
max_unchanged_s = 900

[feeds.alerts]
url = "https://gtfs.halifax.ca/realtime/Alert/Alerts.pb"
interval_s = 45
max_unchanged_s = 259200   # 3 days: alerts can stay the same over a long weekend

[static]
url = "https://gtfs.halifax.ca/static/google_transit.zip"
check_at = "03:30"

[monitor]
healthcheck_url = ""   # https://hc-ping.com/<uuid>; empty disables pinging
period_s = 300
min_free_gb = 2

[upload]
container_url = ""     # https://<account>.blob.core.windows.net/<container>
retention_days = 7
```

## Code layout, CLI, deployment

```
collector/  fetch.py static.py manifest.py heartbeat.py upload.py cli.py
tests/
deploy/     halifax-collector.service  halifax-upload.service  halifax-upload.timer
```

- `python -m collector run --config PATH` starts all collector threads (the main service).
- `python -m collector static-once --config PATH`
- `python -m collector upload --config PATH`
- `python -m collector status --config PATH` prints the last success per feed from today's manifest, plus free disk space.

**`halifax-collector.service`:** `Restart=always`, `RestartSec=5`, `StartLimitIntervalSec=0`, a dedicated non-root user, `ExecStart` from a venv in `/opt/halifax/venv`.

**`halifax-upload.timer`:** `OnCalendar=*-*-* 06:00:00 America/Halifax`, `Persistent=true`.

The parser's timer (05:00) is defined in the parser spec. Also include a short `deploy/README.md`:

1. Venv install.
2. Copy the config.
3. Enable the units.
4. Install azcopy.
5. Grant the VM's identity **Storage Blob Data Contributor** on the container.
6. Confirm `timedatectl` shows the clock as synchronised.

## Tests

**Unit tests** use a local `http.server` fixture serving canned bytes, plus a fake clock where timing matters.

1. A valid feed is saved atomically: no `.tmp` is left, and the gzip round-trips to identical bytes.
2. Identical consecutive bodies → second fetch is `unchanged`, no new file.
3. An HTML body with status 200 → `invalid`, nothing saved. A 503 → `http_error`. A server that never responds → `timeout` within the read timeout.
4. Folder date: fetch at `2026-11-01T05:30:00Z` → `2026-11-01/`. Fetch at `2026-10-16T02:30:00Z` → `2026-10-15/` (local date, not UTC date).
5. Cadence: after a simulated 50 s stall on a 15 s feed, the next fetch lands on the next slot, with no burst.
6. Static: an unchanged zip is not saved again; a zip missing `feed_info.txt` is rejected.
7. Retention never deletes a folder lacking `.uploaded`. The uploader marks a day only on azcopy exit code 0. Mock `subprocess.run`.
8. Heartbeat calls `/fail` when one feed has no success for 5 minutes, or when free disk is below the limit.

**Smoke test (owner runs it before the month starts):** run the collector for 10 minutes, then `status`, then run the parser's `run` on that day's folder. This confirms the layout is exactly what the parser expects.

## Expected volume

About 0.5 GB/day gzipped (trip updates dominate), about 15 GB for the month in Blob. Local disk holds about 7 days ≈ 3.5 GB, plus one day's tar during upload.

## Out of scope

VM and storage provisioning (done by the owner), parsing or interpreting feed contents beyond the validity check, and the Transit app API.

Data is Halifax Regional Municipality open data. Keep attribution in any published results, and don't use the Halifax Transit logo or system map.

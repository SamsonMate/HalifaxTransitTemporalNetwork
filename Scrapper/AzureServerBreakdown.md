# Halifax Transit Collector: Azure Infrastructure Reference

Oct 15, 2026 · @Samson

## Summary

A single Azure virtual machine, **CNProjectVM**, records Halifax Transit's public realtime feeds around the clock. It saves the raw snapshots for later analysis of bus delays across the network. It began collecting on the afternoon of **15 October 2026**, for a planned run of about one month.

- **What it collects:** every bus position every 15 seconds, and every predicted arrival and service alert every 45 seconds. It also takes a daily copy of the published timetable. Data comes from Halifax Regional Municipality's open GTFS and GTFS-Realtime feeds, so no API key or request quota is involved.
- **What it produces:** compressed daily archives of raw snapshots, about 0.5 GB a day. A separate parser turns them into per-stop delays and a stop-to-stop edge list for a temporal graph.
- **Where the data goes:** each finished day is uploaded overnight to Azure Blob Storage (`<storage-account>/transit-archive`), then downloaded to a local 8 TB drive for analysis.
- **Monitoring:** Healthchecks.io emails an alert if collection stops or the disk runs low.

No data is interpreted on the server. Saving raw snapshots means any bug found later in the analysis can be fixed and the whole month re-processed. A gap in collection, by contrast, can never be filled, so the server is built to keep running through any single failure.

## Architecture

```
Halifax Transit feeds ──► CNProjectVM: collector ──► /data/archive (last 7 days)
                              │                            │ upload timer, 06:00 (azcopy, managed identity)
                              ▼                            ▼
                        Healthchecks.io             Blob Storage (raw/, parsed/, static/) ──► home 8 TB drive
```

Data only ever flows one way: from Halifax's feeds, through the VM, to Blob Storage, and then home. The collector also sends a heartbeat to Healthchecks.io, which emails you if it stops.

## Azure resources

Everything lives in one resource group, **CNPROJECT**, in the **North Central US** region, under an Azure for Students subscription. That subscription only permits a short list of regions, so the storage account has to be in the same region as the VM.

| Resource | Name | Key settings |
| --- | --- | --- |
| Virtual machine | `CNProjectVM` | Linux, managed by systemd. Admin user `<admin-user>`. Allow SSH-key login only (see Security). System-assigned managed identity **on**. Size and OS image: confirm on the VM's Overview page (planned: B1s, 1 vCPU, 1 GiB RAM). |
| Public IP | (attached to the VM) | Standard SKU, static: the address survives stops and restarts and is released only if the IP resource is deleted |
| Network security group | (created with the VM) | Inbound SSH (port 22). Restrict the source to your own IP address. |
| Storage account | `<storage-account>` | StorageV2, Standard\_LRS (locally redundant), Hot tier, TLS 1.2 minimum, public blob access disabled. Created 15 Oct 2026, 16:28 ADT. |
| Blob container | `transit-archive` | Holds the uploaded raw days, parsed outputs and timetable snapshots |
| Role assignment | Storage Blob Data Contributor | Granted to the VM's managed identity (principal `<identity-principal-id>`), scoped to the `transit-archive` container only |

Outside Azure, there is one **Healthchecks.io** check, with a 5-minute period and 10-minute grace, that receives the collector's heartbeat.

## Data collection

The collector is a Python program running as the systemd service `halifax-collector`. It runs under its own non-root user, `halifax`, from `/opt/halifax`, and reads its settings from `/etc/halifax/collector.toml`. Each feed is downloaded on its own fixed schedule.

| Feed | Source | Every | What it contains |
| --- | --- | --- | --- |
| Vehicle positions | `gtfs.halifax.ca/realtime/Vehicle/VehiclePositions.pb` | 15 s | Each bus's GPS position, trip and report time |
| Trip updates | `gtfs.halifax.ca/realtime/TripUpdate/TripUpdates.pb` | 45 s | Predicted and scheduled time for every upcoming stop on every trip |
| Service alerts | `gtfs.halifax.ca/realtime/Alert/Alerts.pb` | 45 s | Detours, stop closures, construction notices |
| Published timetable | `gtfs.halifax.ca/static/google_transit.zip` | daily, 03:30 | Stops, routes, route shapes, scheduled times |

The 15-second position interval is about half the roughly 30-second interval at which buses report, so nearly every position report is captured. Trip updates change more slowly and are much larger, so 45 seconds balances detail against storage.

**Each download is:**

1. **Validated.** The response must parse as a real GTFS-Realtime message with a timestamp. An HTML error page is logged as `invalid` and not saved.
2. **Deduplicated.** If it is byte-for-byte identical to the last saved copy, it is logged as `unchanged` and not saved. Most 15-second position downloads end here.
3. **Saved.** It is gzip-compressed and written atomically: to a temporary file, then renamed. A crash can never leave a half-written file.
4. **Logged.** Every attempt, including failures, gets a row in that day's `manifest.csv`, giving a complete record of any gaps.

**On-disk layout.** Folders are named by the **local Halifax date** of the download:

```
/data/archive/
  2026-10-16/
    vehicles/vehicles_<epoch>.pb.gz
    tripupdates/tripupdates_<epoch>.pb.gz
    alerts/alerts_<epoch>.pb.gz
    manifest.csv
  static/2026-10-15_google_transit.zip
```

The timetable is saved only when it changes. The current version (`2026_08_August_20260806`) is valid until **29 November 2026**.

## Daily schedule

| Time | Job | What it does |
| --- | --- | --- |
| Continuous | Collector | Downloads positions every 15 s; trip updates and alerts every 45 s |
| Every 5 min | Heartbeat | Pings Healthchecks.io: OK, or failure with a reason |
| 00:00 | Day rollover | New downloads go to a new date folder. The previous day is now complete. |
| 03:30 | Timetable check | Downloads the published schedule and saves it only if it changed |
| 05:00 | Parser | Processes the previous service day. It waits until 05:00 because some trips run past midnight. |
| 06:00 | Upload and cleanup | Uploads finished days and parsed outputs, then deletes local days older than 7 days that were uploaded |

All times are Halifax local time, which systemd handles across the daylight-saving change on 1 November 2026. That date's folder covers 25 hours.

## Storage, transfer and retention

The VM keeps only the last week of data. Every finished day is copied to Blob Storage overnight, and from there to the home drive.

**Nightly upload.** The `halifax-upload` timer runs at 06:00 Halifax time. For each finished day not yet uploaded, it packs the day's folder into one uncompressed `.tar` (the files inside are already gzipped) and uploads it with `azcopy` using an MD5 checksum. It writes a `.uploaded` marker only after the upload succeeds. A failed upload sends a Healthchecks.io alert and is retried the next night.

**Container layout:**

| Blob path | Contents |
| --- | --- |
| `raw/YYYY-MM-DD.tar` | One day of raw snapshots plus its `manifest.csv` |
| `parsed/YYYY-MM-DD/` | Parser outputs for that day |
| `static/YYYY-MM-DD_google_transit.zip` | Each distinct timetable version |

**Authentication.** The VM signs in to storage with its **managed identity**: Azure issues it short-lived tokens automatically, so no password, key or token is stored on the server. The identity can read, write and delete blobs, but only in `transit-archive`.

**Protecting the archive.** Because the identity can delete blobs, someone who took over the VM could wipe the uploaded data. Turn on **blob soft delete** so deleted blobs can be restored: storage account → **Data management → Data protection → Enable soft delete for blobs**, keeping them for 14 days. Also download to the home drive regularly, not only at the end.

**Local retention.** Day folders older than **7 days** are deleted, but only if they carry the `.uploaded` marker. A day that failed to upload is never deleted. Seven days covers the parser's needs (each run reads a day and the morning after it) plus room to re-run a bad day. Timetable snapshots are kept locally for good.

**Downloading to the home drive.** Your own Azure account needs read access to the data first. Owning the subscription does not by itself grant it. Give yourself **Storage Blob Data Reader** on the container (the same steps used for the VM, choosing *User* instead of *Managed identity*), then from a home computer with azcopy:

```
azcopy login
azcopy copy "https://<storage-account>.blob.core.windows.net/transit-archive/raw/*" "/path/to/8TB/halifax/raw/"
```

The Azure Portal's container view can also download individual files, which is fine for a few days but slow for the whole month.

## Monitoring and reliability

The design goal is that no single failure stops collection, and any gap is both reported and recorded.

| Failure | What happens |
| --- | --- |
| A download fails: timeout, HTTP error, bad response | Logged in `manifest.csv`. The next download proceeds on schedule. |
| The collector crashes | systemd restarts it after 5 seconds, with no limit on restarts |
| The VM reboots | The service and upload timer start automatically on boot |
| A feed goes stale for 5+ minutes, a feed keeps returning the same snapshot past its limit, or free disk drops below 2 GB | The heartbeat pings Healthchecks.io's `/fail` URL and you get an email |
| The whole VM or network goes down | No pings arrive. After the 5-minute period plus 10-minute grace, Healthchecks.io emails you. |
| A nightly upload fails | Alert sent. The day is not marked uploaded or deleted, and the upload retries the next night. |

**Heartbeat.** Every 5 minutes the collector checks that each feed had at least one successful download in the last 5 minutes, that each feed's snapshot isn't older than its `max_unchanged_s` limit, and that the disk has room. It then pings Healthchecks.io: a normal ping if all is well, `/fail` with the reason if not. The ping URL is kept only in the config file and is never logged.

**Logs.** The collector writes to the systemd journal (`journalctl -u halifax-collector`). It logs one summary line per day with each feed's download counts by status and the free disk space.

**Gap accounting.** Because every attempt is logged, the per-day `manifest.csv` files give an exact record of coverage. Cite it in the report: successful downloads per feed per day, and the longest gap.

## Security

The server holds only public data, so the main risks are someone taking over the VM or deleting the archive, not data exposure.

- **Least-privilege service.** The collector runs as the non-root `halifax` user, which has no login shell. The config file is readable only by root and that user.
- **No stored storage credentials.** Uploads use the VM's managed identity, which can read, write and delete blobs in one container. It cannot delete the storage account or touch other resources, but it could delete the uploaded data. Turn on blob soft delete (see Storage, transfer and retention) and keep home copies current.
- **Private storage.** Public blob access is disabled and TLS 1.2 is required.
- **Secrets.** The Healthchecks.io ping URL is the only secret. It lives in `/etc/halifax/collector.toml` and is never logged.
- **SSH: keys only, from your own IP only.** An open port 22 draws constant automated login attempts, so don't use password login:
  1. On your own computer, create a key with `ssh-keygen -t ed25519`, then install it with `ssh-copy-id <admin-user>@<vm-public-ip>` (or the VM's **Help → Reset password → Add SSH public key** page).
  2. Check that key login works in a second terminal before you close the first.
  3. On the VM, create `/etc/ssh/sshd_config.d/00-keys-only.conf` containing `PasswordAuthentication no` and `KbdInteractiveAuthentication no`. Then run `sudo sshd -t && sudo systemctl reload ssh`.
  4. On the VM's Networking page, set the port 22 rule's **Source** to **My IP address**. Update it if your home IP changes.

  The collector itself never needs SSH.

## Data volumes and cost

The archive grows by about **0.5 GB a day**, roughly **15 GB for the month**, almost all of it trip updates. Sizes below were measured during the 8 October 2026 test capture.

| Feed | One snapshot, raw / gzipped | Saved per day (upper bound) |
| --- | --- | --- |
| Trip updates | \~1.1 MB / \~0.21 MB | \~400 MB (1,920 snapshots) |
| Vehicle positions | \~16 KB / \~7 KB | \~40 MB, and less in practice because unchanged snapshots aren't saved |
| Service alerts | \~100 KB / \~13 KB | \~25 MB, and less in practice |

The VM holds at most about 7 days, around 3.5 GB, plus one day's `.tar` while uploading.

**Cost (approximate, from general Azure pricing; check Cost Management for actual figures):**

- **Storage:** 15 GB in Hot locally redundant storage is well under US$1 a month.
- **VM:** the VM is the main cost. A B1s is several US dollars a month at list price, and may be covered by the student free-service allowance. Both are drawn from the Azure for Students credit.
- **Downloads:** pulling 15 GB to the home drive falls within Azure's free monthly allowance for outbound data.

Nothing here comes near the student credit for a one-month run. Stop (deallocate) or delete the VM when collection ends so it stops accruing charges. Stopping the VM leaves its static IP and the storage account in place, and both keep billing small amounts until deleted. Delete the IP once collection is over, and keep the storage until the data is safely home.

## Setup history

Deployment took place on 15 October 2026. These problems came up, and are worth a line in the report's limitations or lessons-learned section.

| Problem | Cause | Fix |
| --- | --- | --- |
| VM deployment refused with `RequestDisallowedByAzure` | Azure for Students permits only about five regions per account, and East US was not one of them | Redeployed in an allowed region, North Central US. Allowed regions are listed under Policy → Assignments → *Allowed resource deployment regions*. |
| First SSH login warned that the host's authenticity can't be established | Normal on first contact with any new server | Accepted the fingerprint, which is saved for later logins |
| `azcopy list` appeared to hang | The VM had no working identity, so azcopy kept retrying sign-in | Diagnosed with the instance metadata token check, which returned `Identity not found` |
| `az: command not found` | Azure CLI commands were run on the VM instead of in Cloud Shell | Ran them in Azure Cloud Shell |
| Cloud Shell rejected `VM=...` lines | Cloud Shell had opened in PowerShell, and the commands were Bash | Typed `bash` first |
| Identity and role not created; storage account "not found" | The setup script assumed the VM was named `ComplexNetworksProject`, but it is `CNProjectVM`. Every later step failed, yet the script still printed a container URL. | Turned on the identity for `CNProjectVM`, created the storage account and container, and granted the role. A test upload, listing and deletion all succeeded. |

The lesson for the report is that setup scripts should stop at the first failed step instead of printing a success-looking result.

## Operations cheat sheet

Log in with `ssh <admin-user>@<vm-public-ip>`, using your SSH key. Commands marked with `$SVC_USER` need this first: `cd ~/Scrapper && SVC_USER=$(grep -h '^User=' deploy/halifax-collector.service | cut -d= -f2)`.

| Task | Command |
| --- | --- |
| Is it running? | `systemctl status halifax-collector --no-pager` |
| Live log | `journalctl -u halifax-collector -f` |
| Last hour of errors | `journalctl -u halifax-collector --since "1 hour ago" \| grep -i error` |
| Per-feed status | `sudo -u "$SVC_USER" /opt/halifax/venv/bin/python -m collector status --config /etc/halifax/collector.toml` |
| Newest files today | `ls /data/archive/$(TZ=America/Halifax date +%F)/tripupdates \| tail -3` |
| Disk space | `df -h /data/archive` |
| Restart after a config change | `sudo systemctl restart halifax-collector` |
| Edit config | `sudo nano /etc/halifax/collector.toml` |
| Next upload time | `systemctl list-timers \| grep halifax` |
| Run the upload now | `sudo systemctl start halifax-upload.service`, then `journalctl -u halifax-upload --no-pager \| tail` |
| Which days are uploaded | `ls /data/archive/*/.uploaded` |
| Test storage access | `sudo -u "$SVC_USER" env AZCOPY_AUTO_LOGIN_TYPE=MSI azcopy list "https://<storage-account>.blob.core.windows.net/transit-archive"` |
| Stop collecting (end of project) | `sudo systemctl disable --now halifax-collector`, then after midnight run the upload (it only uploads finished days), check that the last day has its .uploaded marker, and stop the VM in the portal |

After changing code in `~/Scrapper`, copy it into place, **reinstall the package**, and restart. The collector was installed from `pyproject.toml` as a regular package, so the service may run the installed copy rather than the files in `/opt/halifax`:

```
sudo rsync -a --exclude venv --exclude .venv ~/Scrapper/ /opt/halifax/
sudo /opt/halifax/venv/bin/pip install /opt/halifax
sudo systemctl restart halifax-collector
```

## For the project report

**Draft methods paragraph** (adapt as needed):

> Realtime data were collected from Halifax Transit's public GTFS-Realtime feeds, published by Halifax Regional Municipality as open data, between 15 October 2026 and \[end date\]. A Python collector ran as a system service on a Microsoft Azure virtual machine (CNProjectVM, North Central US). Vehicle positions were requested every 15 seconds; trip updates and service alerts every 45 seconds. The published GTFS schedule was checked daily and saved whenever it changed. Each response was validated as a GTFS-Realtime message, compressed and stored unmodified; responses identical to the previous one were not stored again, and every request, successful or not, was logged. Completed days were uploaded nightly to Azure Blob Storage using the virtual machine's managed identity, and collection health was monitored with a five-minute external heartbeat. Raw snapshots were processed offline after collection, so that all derived measures can be regenerated from the original data.

**Facts to cite, and where to get them:**

| Fact | Source |
| --- | --- |
| Exact start time | The first row after the gap that follows the 2-minute test run, in `/data/archive/2026-10-15/manifest.csv` (or in the uploaded `raw/2026-10-15.tar`) |
| Coverage per day and longest gap | The daily `manifest.csv` files |
| Total volume collected | Container size in the portal, or the sum of the `raw/` tar sizes |
| Timetable version(s) used | `feed_version` in each saved `static/*.zip` |
| Data licence | HRM open data licence. Attribute Halifax Regional Municipality, and don't use the Halifax Transit logo or system map. |

**To confirm before the report is final:**

- [ ] VM size and OS image (VM Overview page)
- [ ] The collector code behaves as specified: intervals, deduplication, validation. These sections describe the design spec, and the code was written separately.
- [ ] The Healthchecks.io check is green and the test alert email arrived
- [ ] The first nightly upload (`raw/2026-10-15.tar`) appeared on 16 October after 06:00
- [ ] SSH limited to keys and to your IP, and blob soft delete turned on
- [x] The parser is deployed and its 05:00 timer enabled
- [ ] Collection end date, and that the VM was stopped afterwards

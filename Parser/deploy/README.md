# Deploying the parser on CNProjectVM

The parser runs nightly at 05:00 local on the same VM as the collector. It reads
`/data/archive`, writes `/data/archive/parsed/YYYY-MM-DD/`, and finishes each day by
writing `parse_report.json`. The collector's 06:00 uploader ships every parsed day that
has a report, then applies 7-day retention. The parser never uploads or deletes anything.

Measured on a real weekday (2026-10-16, ~4,100 runs, 144k stop rows): about 2.5 minutes
and about 300 MB peak RSS. `MemoryMax=1200M` caps it, so the collector is never starved.

## Install

Run these commands as root. The collector's service user is `halifax`.

1. **Code and venv:**

   ```sh
   mkdir -p /opt/halifax-parser
   cp -r <this repo> /opt/halifax-parser/src
   python3 -m venv /opt/halifax-parser/venv
   /opt/halifax-parser/venv/bin/pip install /opt/halifax-parser/src
   ```

   Python must be 3.11 or newer. On Ubuntu, check `python3 --version`: 24.04 ships
   3.12, but 22.04 ships 3.10, which is too old. In that case use the same interpreter
   as the collector's venv (`/opt/halifax/venv/bin/python -V`). Creating a venv needs
   the `python3-venv` package (`apt install python3-venv`, or `python3.12-venv`). The
   dependencies (pandas, numpy, gtfs-realtime-bindings, requests, tzdata) come from
   `pyproject.toml`.

2. **Config** (it holds the secret healthcheck URL):

   ```sh
   install -m 640 -o root -g halifax /opt/halifax-parser/src/config.toml /etc/halifax/parser.toml
   ```

3. **Health alerts:** in Healthchecks.io, create a separate check for the parser. Do not
   reuse the collector's check, or parser problems would mark the collector as down. Set
   **period 1 day, grace 3 hours**, then put its ping URL in
   `/etc/halifax/parser.toml` under `[monitor] healthcheck_url`. The parser never logs
   the URL. After each nightly run it sends:
   - a success ping with one line per parsed day: date, passages by source, edges
     written, and acceptance PASS or FAIL with the failed metrics named. A day that fails
     an acceptance metric still counts as success.
   - `<url>/fail` if any day raised an error. The other days are still parsed, and the
     unit exits non-zero.
   - `<url>/fail` from `ExecStopPost` if systemd killed the parser (`oom-kill`,
     `timeout` or a signal), because the process could not ping by then.

4. **Units:**

   ```sh
   cp /opt/halifax-parser/src/deploy/halifax-parser.service /etc/systemd/system/
   cp /opt/halifax-parser/src/deploy/halifax-parser.timer /etc/systemd/system/
   systemctl daemon-reload
   systemctl enable --now halifax-parser.timer
   ```

5. **Catch up the days already on disk** (the first deployment):

   ```sh
   systemctl start halifax-parser
   journalctl -u halifax-parser -f
   ```

   `run --pending` parses, oldest first, every day `D` that has a raw folder and no
   `parse_report.json`, once it is past 05:00 local on `D+1`. With `Persistent=true`,
   a run missed while the VM was off happens at the next boot.

## Checking a day

```sh
/opt/halifax-parser/venv/bin/python -m parser check --date 2026-10-16 --archive /data/archive
```

This prints the acceptance metrics. To re-parse a day, use
`run --date D --archive /data/archive --config /etc/halifax/parser.toml --force`.
To build multi-day files in `parsed/combined/`, use
`combine --from D1 --to D2 --archive /data/archive`.

## Notes

- Parsing `D` reads raw folders `D` and `D+1`, because trips scheduled up to 26:xx run
  past midnight. If `D+1` is missing, the day is still parsed and the report carries a
  warning. Retention removes raw folders after 7 days, so a backlog older than that
  can't be re-parsed on the VM. Re-parse it elsewhere instead (below).
- The static schedule used for `D` is the newest `static/*.zip` dated on or before `D`
  whose `feed_info` covers `D`. If none does, that day fails with a clear error.

## Using the parsed output on the Windows machine

The uploader puts each finished day in Blob under `parsed/YYYY-MM-DD/`, which you
download to the Windows machine. The CSVs are plain UTF-8 with `\n` line endings, and
all times are UTC epoch seconds. Load them with pandas, or in Excel with
**Data → From Text/CSV** (UTF-8). Opening a file directly in Excel can garble non-ASCII
text, although the data seen so far is all ASCII. To build multi-day files on Windows,
put the downloaded days under `<root>\parsed\` and run
`python -m parser combine --from D1 --to D2 --archive <root>`.

## Re-parsing on another machine (e.g. the Windows 10 PC)

1. Install Python 3.11+, then run `python -m venv venv` and
   `venv\Scripts\pip install <repo>`.
2. Download `raw/YYYY-MM-DD.tar` and the next day's tar from the blob container, plus
   the `static/` snapshots. Extract both tars into one local archive root, so the
   layout is `<root>\YYYY-MM-DD\{vehicles,tripupdates,alerts}\...` and
   `<root>\static\*.zip`.
3. Run:

   ```
   venv\Scripts\python -m parser run --date YYYY-MM-DD --archive <root> --force
   ```

   Without `--config`, the built-in defaults are used. They are identical to
   `config.toml`.

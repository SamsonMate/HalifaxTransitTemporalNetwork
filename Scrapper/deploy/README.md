# Deploying the collector on the Azure B1s VM

Everything below runs as root (`sudo -i`) on the VM. Paths match the units: code in `/opt/halifax/src`, venv in `/opt/halifax/venv`, config in `/etc/halifax/collector.toml`, data in `/data/archive`.

## 0. User, directories, swap

```sh
useradd --system --home-dir /var/lib/halifax --shell /usr/sbin/nologin halifax
mkdir -p /data/archive /opt/halifax
chown halifax:halifax /data/archive
```

1 GiB of RAM is tight while azcopy runs. A 1 GiB swap file is cheap insurance:

```sh
fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
```

## 1. Python venv and install

The collector needs Python ≥ 3.11.

| Image | Python setup |
|---|---|
| Ubuntu 24.04 (3.12) | `apt install -y python3-venv` |
| Debian 12 (3.11) | `apt install -y python3-venv` |
| Ubuntu 22.04 (3.10) | `add-apt-repository -y ppa:deadsnakes/ppa && apt install -y python3.12 python3.12-venv`, then use `python3.12` below |

```sh
cp -r <this repo> /opt/halifax/src
python3 -m venv /opt/halifax/venv
/opt/halifax/venv/bin/pip install --upgrade pip
/opt/halifax/venv/bin/pip install /opt/halifax/src
/opt/halifax/venv/bin/python -m collector --version
```

To upgrade later, copy the new code over and run `pip install /opt/halifax/src` again, then `systemctl restart halifax-collector`.

## 2. Config

```sh
install -D -m 0640 -o root -g halifax /opt/halifax/src/deploy/collector.toml /etc/halifax/collector.toml
```

Edit it and set `monitor.healthcheck_url` (`https://hc-ping.com/<uuid>`) and `upload.container_url` (`https://<account>.blob.core.windows.net/<container>`). The file is readable by `halifax` only, because the ping URL is a secret. The collector never logs it. In Healthchecks.io, set the check to **period 5 min, grace 10 min**.

If you change `archive_root`, change `ReadWritePaths=` in both `.service` files to match.

## 3. Enable the units

```sh
cp /opt/halifax/src/deploy/halifax-collector.service \
   /opt/halifax/src/deploy/halifax-upload.service \
   /opt/halifax/src/deploy/halifax-upload.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now halifax-collector.service
systemctl enable --now halifax-upload.timer
systemctl list-timers halifax-upload.timer   # next run 06:00 America/Halifax
journalctl -u halifax-collector -f           # live log
```

The parser's 05:00 timer is installed separately, per the parser spec.

## 4. Install azcopy v10

```sh
cd /tmp && curl -sSL https://aka.ms/downloadazcopy-v10-linux -o azcopy.tgz
tar -xzf azcopy.tgz && install -m 0755 azcopy_linux_amd64_*/azcopy /usr/local/bin/azcopy
azcopy --version
```

## 5. Grant the VM identity access to the container

Give the VM's managed identity **Storage Blob Data Contributor**, scoped to the container:

```sh
az role assignment create \
  --assignee <vm-identity-principal-id> \
  --role "Storage Blob Data Contributor" \
  --scope "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Storage/storageAccounts/<account>/blobServices/default/containers/<container>"
```

The upload unit sets `AZCOPY_AUTO_LOGIN_TYPE=MSI`, so no secrets are stored on disk. If the identity is user-assigned rather than system-assigned, add `Environment=AZCOPY_MSI_CLIENT_ID=<client id>` to `halifax-upload.service`. Role assignments can take a few minutes to apply. To test the upload by hand:

```sh
systemctl start halifax-upload.service && journalctl -u halifax-upload -n 50
```

## 6. Check the clock

```sh
timedatectl    # must show "System clock synchronized: yes"
```

Folder dates and filenames come from the system clock. Azure VMs sync it via chrony or systemd-timesyncd by default. If it says `no`, run `timedatectl set-ntp true` and check again.

## Smoke test (before the month starts)

```sh
systemctl start halifax-collector && sleep 600
sudo -u halifax /opt/halifax/venv/bin/python -m collector status --config /etc/halifax/collector.toml
```

Then run the parser's `run` on today's folder. `status` exits 1 if any feed has had no success within the last `period_s`, or keeps returning a snapshot older than its `max_unchanged_s`.

## Day-to-day

- Check health with `python -m collector status --config ...` and `journalctl -u halifax-collector`. Each local midnight the log gets a line starting `daily YYYY-MM-DD |` with per-feed status counts, bytes saved and free disk.
- If an upload fails, nothing is marked `.uploaded`, Healthchecks gets a `/fail` ping, and the next night retries. A day folder without `.uploaded` is never deleted.
- Run `python -m collector static-once --config ...` to force a schedule check.

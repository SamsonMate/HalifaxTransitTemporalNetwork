from __future__ import annotations

import subprocess
import tarfile

from collector.upload import Uploader

TODAY = 1791913600  # 2026-10-13 14:46 local


class FakeRun:
    def __init__(self, rc=0, fail_on=None):
        self.calls = []
        self.rc, self.fail_on = rc, fail_on

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        rc = self.rc
        if self.fail_on and any(self.fail_on in c for c in cmd):
            rc = 1
        if rc == 0 and cmd[2].endswith(".tar"):  # capture tar contents before it is deleted
            with tarfile.open(cmd[2]) as tf:
                self.last_tar = sorted(tf.getnames())
        return subprocess.CompletedProcess(cmd, rc, stdout="Final Job Status: Failed\nauth error" if rc else "", stderr="")


class FakePost:
    def __init__(self):
        self.calls = []

    def __call__(self, url, data=None, timeout=None):
        self.calls.append((url, data))

        class R:
            status_code = 200

        return R()


def make_day(root, day, uploaded=False):
    d = root / day
    (d / "vehicles").mkdir(parents=True)
    (d / "vehicles" / "vehicles_1.pb.gz").write_bytes(b"x" * 10)
    (d / "vehicles" / "vehicles_2.pb.gz.tmp").write_bytes(b"partial")
    (d / "manifest.csv").write_text("fetch_utc,feed\n")
    if uploaded:
        (d / ".uploaded").write_text("done\n")
    return d


def uploader(cfg, run, post=None):
    return Uploader(cfg, run=run, now=lambda: TODAY, post=post or FakePost())


# 7
def test_marks_uploaded_only_on_exit_code_zero(make_cfg):
    cfg = make_cfg()
    day = make_day(cfg.archive_root, "2026-10-12")
    post = FakePost()
    run = FakeRun(rc=1)
    assert uploader(cfg, run, post).run_all() == 1
    assert not (day / ".uploaded").exists()
    assert not list((cfg.archive_root / ".upload-tmp").glob("*.tar"))
    assert post.calls and post.calls[0][0].endswith("/fail") and b"auth error" in post.calls[0][1]

    run = FakeRun(rc=0)
    assert uploader(cfg, run).run_all() == 0
    marker = (day / ".uploaded").read_text()
    assert "https://acct.blob.core.windows.net/cont/raw/2026-10-12.tar" in marker and "sha256=" in marker
    cmd = run.calls[0]
    assert cmd[:2] == ["azcopy", "copy"]
    assert cmd[3] == "https://acct.blob.core.windows.net/cont/raw/2026-10-12.tar"
    assert "--put-md5" in cmd and "--overwrite=ifSourceNewer" in cmd
    assert run.last_tar == ["2026-10-12/manifest.csv", "2026-10-12/vehicles/vehicles_1.pb.gz"]
    assert not list((cfg.archive_root / ".upload-tmp").glob("*.tar"))


def test_skips_today_and_already_uploaded(make_cfg):
    cfg = make_cfg()
    make_day(cfg.archive_root, "2026-10-13")  # today
    make_day(cfg.archive_root, "2026-10-11", uploaded=True)
    run = FakeRun()
    assert uploader(cfg, run).run_all() == 0
    assert run.calls == []


def test_retention_never_deletes_folder_without_uploaded(make_cfg):
    cfg = make_cfg()
    root = cfg.archive_root
    old_uploaded = make_day(root, "2026-10-01", uploaded=True)
    old_pending = make_day(root, "2026-10-02")
    recent = make_day(root, "2026-10-10", uploaded=True)
    p_old = root / "parsed" / "2026-10-01"
    p_old.mkdir(parents=True)
    (p_old / ".uploaded").write_text("x")
    p_pending = root / "parsed" / "2026-10-03"
    p_pending.mkdir(parents=True)  # no parse_report.json yet -> not uploaded, never deleted

    run = FakeRun(fail_on="2026-10-02")  # the pending day's upload fails
    u = uploader(cfg, run)
    assert u.run_all() == 1
    assert not old_uploaded.exists() and not p_old.exists()
    assert old_pending.exists() and p_pending.exists() and recent.exists()


def test_parsed_and_static_uploads(make_cfg):
    cfg = make_cfg()
    root = cfg.archive_root
    p = root / "parsed" / "2026-10-12"
    p.mkdir(parents=True)
    (p / "parse_report.json").write_text("{}")
    static = root / "static"
    static.mkdir()
    (static / "2026-10-01_google_transit.zip").write_bytes(b"zip1")
    run = FakeRun()
    assert uploader(cfg, run).run_all() == 0
    parsed_cmd = next(c for c in run.calls if "/cont/parsed/" in c[3])
    assert parsed_cmd[3] == "https://acct.blob.core.windows.net/cont/parsed/" and "--recursive" in parsed_cmd
    assert (p / ".uploaded").exists()
    static_cmd = next(c for c in run.calls if "/cont/static/" in c[3])
    assert static_cmd[3].endswith("/static/2026-10-01_google_transit.zip") and "--overwrite=false" in static_cmd

    run2 = FakeRun()
    assert uploader(cfg, run2).run_all() == 0
    assert run2.calls == []  # nothing new: idempotent

    (static / "2026-10-01_google_transit.zip").write_bytes(b"zip1-changed")
    run3 = FakeRun()
    uploader(cfg, run3).run_all()
    assert len(run3.calls) == 1 and "--overwrite=true" in run3.calls[0]


def test_missing_azcopy_is_a_failure(make_cfg):
    cfg = make_cfg()
    day = make_day(cfg.archive_root, "2026-10-12")

    def run(cmd, **kw):
        raise FileNotFoundError(cmd[0])

    assert uploader(cfg, run).run_all() == 1
    assert not (day / ".uploaded").exists()

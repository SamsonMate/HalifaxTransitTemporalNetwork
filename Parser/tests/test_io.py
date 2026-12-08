import gzip
from collections import Counter

import pytest

from conftest import feed, write_pb
from parser.io import (
    Config,
    ConfigError,
    CsvWriter,
    Snapshot,
    iter_feeds,
    list_snapshots,
    load_config,
    parse_config,
    read_header_ts,
)


def test_snapshots_ordered_by_header_not_filename_and_duplicates_and_corrupt_skipped(tmp_path):
    d = tmp_path / "2026-10-16" / "tripupdates"
    write_pb(d / "tripupdates_100.pb.gz", feed(300))  # filename order disagrees with headers
    write_pb(d / "tripupdates_200.pb.gz", feed(200))
    write_pb(d / "tripupdates_300.pb.gz", feed(200))  # same header as previous: skipped
    (d / "tripupdates_400.pb.gz").write_bytes(b"\x1f\x8bnot really gzip")
    write_pb(tmp_path / "2026-10-17" / "tripupdates" / "tripupdates_500.pb.gz", feed(500))
    st = Counter()
    snaps = list_snapshots(tmp_path, ["2026-10-16", "2026-10-17"], "tripupdates", st)
    assert [s.header_ts for s in snaps] == [200, 300, 500]
    assert [s.path.name for s in snaps] == ["tripupdates_200.pb.gz", "tripupdates_100.pb.gz", "tripupdates_500.pb.gz"]
    assert st["tripupdates_files"] == 5
    assert st["tripupdates_corrupt"] == 1
    assert st["tripupdates_duplicate_header"] == 1


def test_corrupt_body_skipped_while_decoding(tmp_path):
    good = write_pb(tmp_path / "v" / "vehicles_1.pb.gz", feed(10))
    bad = tmp_path / "v" / "vehicles_2.pb.gz"
    # Valid header, truncated entity: the header read succeeds, the full parse fails.
    raw = feed(20).SerializeToString() + b"\x12\x05\x0a"
    bad.write_bytes(gzip.compress(raw))
    st = Counter()
    out = list(iter_feeds([Snapshot(10, good, "x"), Snapshot(20, bad, "x")], "vehicles", st))
    assert [s.header_ts for s, _ in out] == [10]
    assert st["vehicles_corrupt"] == 1
    assert read_header_ts(bad) == 20


def test_config_defaults_and_validation(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[match]\nlookback = 4\n[monitor]\nhealthcheck_url = \"https://hc-ping.com/secret\"\n")
    cfg = load_config(p)
    assert cfg.match.lookback == 4 and cfg.match.fix_radius_m == 150
    assert cfg.resolved()["monitor"]["healthcheck_url"] == "<set>"  # never written out
    with pytest.raises(ConfigError):
        parse_config({"match": {"typo_key": 1}})
    with pytest.raises(ConfigError):
        parse_config({"nope": {}})
    with pytest.raises(ConfigError):
        parse_config({"match": {"lookback": 2.5}})


def test_repo_config_matches_defaults_where_spec_fixed_them():
    from pathlib import Path

    cfg = load_config(Path(__file__).resolve().parents[1] / "config.toml")
    want = Config()
    assert cfg == want


def test_csv_writer_empty_cells_and_atomic(tmp_path):
    p = tmp_path / "out.csv"
    with CsvWriter(p, ["a", "b", "c", "d"]) as w:
        w.write({"a": None, "b": float("nan"), "c": True, "d": 3.0})
        assert not p.exists()  # only the .tmp exists until close
    text = p.read_bytes().decode("utf-8")
    assert text == "a,b,c,d\n,,true,3\n"
    assert "nan" not in text.lower()

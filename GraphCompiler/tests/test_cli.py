import json
from datetime import date

from conftest import trip, utc, write_day
from transitnet.cli import main
from transitnet.store import partition_path


def _compile(cfg, *args):
    return main(["compile", "--config", str(cfg), *args])


def _days(network):
    return sorted(json.loads((network / "manifest.json").read_text(encoding="utf-8"))["days"])


def _write(parsed, day, stops=("A", "B", "C")):
    t0 = utc(int(day[:4]), int(day[5:7]), int(day[8:]), 12)
    return write_day(parsed / day, trip("T1", list(stops), t0, day=day))


def test_default_range_explicit_dates_persist_and_remove(roots):
    parsed, network, cfg = roots
    for d in ("2026-10-20", "2026-10-21", "2026-10-22"):
        _write(parsed, d)

    assert _compile(cfg) == 0
    assert _days(network) == ["2026-10-21", "2026-10-22"]  # 10-20 is before start_date

    assert _compile(cfg, "--dates", "2026-10-20") == 0
    assert _days(network) == ["2026-10-20", "2026-10-21", "2026-10-22"]

    assert _compile(cfg) == 0  # explicit day persists
    assert _days(network) == ["2026-10-20", "2026-10-21", "2026-10-22"]

    assert main(["remove", "--config", str(cfg), "--dates", "2026-10-20,2026-10-22"]) == 0
    assert _days(network) == ["2026-10-21"]
    assert not partition_path(network, date(2026, 10, 20)).exists()

    assert _compile(cfg) == 0  # removed default-range day stays out
    assert _days(network) == ["2026-10-21"]

    assert _compile(cfg, "--dates", "2026-10-22") == 0  # until added back explicitly
    assert _days(network) == ["2026-10-21", "2026-10-22"]


def test_from_to_replace_the_range(roots):
    parsed, network, cfg = roots
    for d in ("2026-10-21", "2026-10-22", "2026-10-23"):
        _write(parsed, d)
    assert _compile(cfg, "--from", "2026-10-22", "--to", "2026-10-22") == 0
    assert _days(network) == ["2026-10-22"]


def test_day_dir_uses_parse_report_date(roots, tmp_path):
    parsed, network, cfg = roots
    folder = write_day(tmp_path / "elsewhere" / "some_test", trip("T1", ["A", "B"], utc(2026, 9, 1, 12)),
                       service_date="2026-09-01")
    assert _compile(cfg, "--day-dir", str(folder)) == 0
    assert _days(network) == ["2026-09-01"]
    assert _compile(cfg) == 0
    assert _days(network) == ["2026-09-01"]


def test_skip_unchanged_recompile_changed_and_byte_identical(roots, capsys):
    parsed, network, cfg = roots
    _write(parsed, "2026-10-21")
    assert _compile(cfg) == 0
    files = [network / "manifest.json", network / "nodes.parquet",
             partition_path(network, date(2026, 10, 21))]
    before = {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in files}

    capsys.readouterr()
    assert _compile(cfg) == 0
    assert "compiled 0, skipped 1" in capsys.readouterr().out
    assert {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in files} == before

    assert _compile(cfg, "--force") == 0  # recompiled: data bytes identical
    assert files[2].read_bytes() == before[files[2]][0]
    assert files[1].read_bytes() == before[files[1]][0]

    _write(parsed, "2026-10-21", stops=("A", "B", "C", "D"))  # changed edges file
    capsys.readouterr()
    assert _compile(cfg) == 0
    assert "compiled 1, skipped 0" in capsys.readouterr().out
    assert files[2].read_bytes() != before[files[2]][0]


def test_missing_column_fails_that_day_only(roots, caplog):
    parsed, network, cfg = roots
    _write(parsed, "2026-10-21")
    t0 = utc(2026, 10, 22, 12)
    write_day(parsed / "2026-10-22", trip("T1", ["A", "B"], t0, day="2026-10-22"), drop=("quality",))
    assert _compile(cfg) == 1
    assert _days(network) == ["2026-10-21"]
    assert any("edges_traversals.csv" in r.message and "quality" in r.message for r in caplog.records)
    report = json.loads((network / "compile_report.json").read_text(encoding="utf-8"))
    assert list(report["days_failed"]) == ["2026-10-22"]


def test_failed_recompile_keeps_previous_partition(roots):
    parsed, network, cfg = roots
    _write(parsed, "2026-10-21")
    assert _compile(cfg) == 0
    part = partition_path(network, date(2026, 10, 21))
    old = part.read_bytes()
    write_day(parsed / "2026-10-21", trip("T1", ["A", "B"], utc(2026, 10, 21, 12), day="2026-10-21"),
              drop=("quality",))
    assert _compile(cfg) == 1
    assert part.read_bytes() == old


def test_info_runs(roots, capsys):
    parsed, network, cfg = roots
    _write(parsed, "2026-10-21")
    _compile(cfg)
    capsys.readouterr()
    assert main(["info", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "events:     2" in out and "nodes:      3" in out

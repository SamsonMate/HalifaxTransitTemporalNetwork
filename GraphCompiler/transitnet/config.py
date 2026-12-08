"""``compiler.toml`` loading."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import date
from pathlib import Path

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "compiler.toml"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    parsed_root: Path = Path("/home/samson/School/ComplexNetworks/Project/Data/parsed")
    network_root: Path = Path("/home/samson/School/ComplexNetworks/Project/Data/network")
    start_date: date = date(2026, 10, 21)
    timezone: str = "America/Halifax"
    holidays: tuple[date, ...] = (date(2026, 11, 11),)
    extreme_weight_s: float = 1800.0


def _date(key: str, value) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ConfigError(f"{key}: expected YYYY-MM-DD, got {value!r}") from exc


def load_config(path: str | Path | None = None) -> Config:
    """Read ``path`` (default: ``compiler.toml`` beside the package); missing keys keep defaults."""
    if path is None:
        path = DEFAULT_CONFIG_PATH
        if not path.is_file():
            return Config()
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")
    with path.open("rb") as f:
        raw = tomllib.load(f)

    known = set(Config.__dataclass_fields__)
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(f"{path}: unknown key(s) {', '.join(unknown)}")

    kw: dict = {}
    for key in ("parsed_root", "network_root"):
        if key in raw:
            kw[key] = Path(raw[key]).expanduser()
    if "start_date" in raw:
        kw["start_date"] = _date("start_date", raw["start_date"])
    if "timezone" in raw:
        kw["timezone"] = str(raw["timezone"])
    if "holidays" in raw:
        kw["holidays"] = tuple(sorted(_date("holidays", h) for h in raw["holidays"]))
    if "extreme_weight_s" in raw:
        kw["extreme_weight_s"] = float(raw["extreme_weight_s"])
    return Config(**kw)

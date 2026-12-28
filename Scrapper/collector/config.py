"""Load and validate ``collector.toml``."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_CONFIG_PATH = "/etc/halifax/collector.toml"
# How old a feed's own header timestamp may get while downloads still succeed. Buses report about
# every 30 s, but service alerts can stand unchanged over a long weekend.
MAX_UNCHANGED_S = {"alerts": 72 * 3600.0}
DEFAULT_MAX_UNCHANGED_S = 900.0
FEED_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class FeedConfig:
    name: str
    url: str
    interval_s: float
    max_unchanged_s: float = DEFAULT_MAX_UNCHANGED_S


@dataclass(frozen=True)
class Config:
    archive_root: Path
    timezone: str
    user_agent: str
    feeds: dict[str, FeedConfig]
    static_url: str
    static_check_at: tuple[int, int]
    healthcheck_url: str = ""
    monitor_period_s: float = 300
    min_free_gb: float = 2
    container_url: str = ""
    retention_days: int = 7
    tz: ZoneInfo = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tz", ZoneInfo(self.timezone))

    @property
    def min_free_bytes(self) -> int:
        return int(self.min_free_gb * 1e9)


def _parse_hhmm(value: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise ConfigError(f"static.check_at must be HH:MM, got {value!r}")
    return int(m[1]), int(m[2])


def parse_config(data: dict) -> Config:
    try:
        feeds_raw = data["feeds"]
        if not feeds_raw:
            raise ConfigError("no [feeds.*] configured")
        feeds = {}
        for name, f in feeds_raw.items():
            if not FEED_NAME_RE.match(name):
                raise ConfigError(f"bad feed name {name!r}")
            interval = float(f["interval_s"])
            if interval <= 0:
                raise ConfigError(f"feeds.{name}.interval_s must be > 0")
            max_unchanged = float(f.get("max_unchanged_s", MAX_UNCHANGED_S.get(name, DEFAULT_MAX_UNCHANGED_S)))
            if not max_unchanged > 0:
                raise ConfigError(f"feeds.{name}.max_unchanged_s must be > 0")
            feeds[name] = FeedConfig(name, str(f["url"]), interval, max_unchanged)

        static = data.get("static", {})
        monitor = data.get("monitor", {})
        upload = data.get("upload", {})
        cfg = Config(
            archive_root=Path(data["archive_root"]),
            timezone=data.get("timezone", "America/Halifax"),
            user_agent=data.get("user_agent", "halifax-transit-delay-research/1.0"),
            feeds=feeds,
            static_url=static.get("url", "https://gtfs.halifax.ca/static/google_transit.zip"),
            static_check_at=_parse_hhmm(static.get("check_at", "03:30")),
            healthcheck_url=str(monitor.get("healthcheck_url", "")).strip(),
            monitor_period_s=float(monitor.get("period_s", 300)),
            min_free_gb=float(monitor.get("min_free_gb", 2)),
            container_url=str(upload.get("container_url", "")).strip().rstrip("/"),
            retention_days=int(upload.get("retention_days", 7)),
        )
    except KeyError as e:
        raise ConfigError(f"missing config key: {e}") from None
    except ConfigError:
        raise
    except Exception as e:
        raise ConfigError(f"invalid config: {e}") from None
    if cfg.retention_days < 1:
        raise ConfigError("upload.retention_days must be >= 1")
    if cfg.monitor_period_s <= 0:
        raise ConfigError("monitor.period_s must be > 0")
    return cfg


def load_config(path: str | Path) -> Config:
    with open(path, "rb") as f:
        return parse_config(tomllib.load(f))

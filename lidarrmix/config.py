"""Reads /config/extended.conf (bash KEY="value" format) and Lidarr's config.xml.

The file format is kept as-is so existing configs keep working and ARLChecker
can still rewrite it in place. Unknown keys (e.g. leftover Tidal/Video options)
are ignored.
"""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_ROOT = Path(os.environ.get("LIDARRMIX_CONFIG_ROOT", "/config"))
EXTENDED_CONF = CONFIG_ROOT / "extended.conf"
EXTENDED_DIR = CONFIG_ROOT / "extended"
LOG_DIR = CONFIG_ROOT / "logs"
DB_PATH = EXTENDED_DIR / "lidarrmix.db"
XDG_DIR = CONFIG_ROOT / "xdg"

_KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_INTERVAL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$")


class ConfigError(Exception):
    """Invalid user configuration; the service logs it and retries later."""


def _parse_value(raw: str) -> str:
    """Parse a bash assignment value: quotes, escapes, ends at unquoted whitespace."""
    out: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        c = raw[i]
        if c in " \t":
            break
        if c == "'":
            end = raw.find("'", i + 1)
            end = n if end == -1 else end
            out.append(raw[i + 1:end])
            i = end + 1
        elif c == '"':
            i += 1
            while i < n and raw[i] != '"':
                if raw[i] == "\\" and i + 1 < n and raw[i + 1] in '"\\$`':
                    i += 1
                out.append(raw[i])
                i += 1
            i += 1
        elif c == "\\" and i + 1 < n:
            out.append(raw[i + 1])
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def parse_conf_text(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.replace("\r\n", "\n").split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _KEY_RE.match(line)
        if m:
            values[m.group(1)] = _parse_value(m.group(2))
    return values


def parse_interval(value: str | None, default: str) -> float:
    """'15m' -> 900.0 ; supports s/m/h/d suffix like coreutils sleep."""
    for candidate in (value, default):
        if candidate:
            m = _INTERVAL_RE.match(candidate)
            if m:
                mult = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
                return float(m.group(1)) * mult
    raise ConfigError(f"invalid interval {value!r}")


@dataclass
class Settings:
    raw: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path = EXTENDED_CONF) -> "Settings":
        if not path.is_file():
            raise ConfigError(f"{path} is missing; copy the default extended.conf into /config")
        values = parse_conf_text(path.read_text(encoding="utf-8", errors="replace"))
        if "enableAudio" not in values and "enableAutoConfig" not in values:
            raise ConfigError(f"{path} is unreadable (wrong line endings or not a lidarrmix config?)")
        return cls(values)

    # Empty string counts as unset, mirroring the old `[ -z "$var" ]` checks.
    def str(self, key: str, default: str = "") -> str:
        v = self.raw.get(key, "")
        return v if v != "" else default

    def bool(self, key: str, default: bool = False) -> bool:
        v = self.raw.get(key, "")
        return default if v == "" else v.strip().lower() == "true"

    def int(self, key: str, default: int) -> int:
        v = self.raw.get(key, "").strip()
        if v == "":
            return default
        try:
            return int(v)
        except ValueError as e:
            raise ConfigError(f"{key} must be a number, got {v!r}") from e

    def interval(self, key: str, default: str) -> float:
        return parse_interval(self.raw.get(key), default)


@dataclass
class ArrApp:
    url: str
    api_key: str
    name: str = "Lidarr"


def arr_app(settings: Settings, config_xml: Path = CONFIG_ROOT / "config.xml") -> ArrApp:
    """arrUrl/arrApiKey from extended.conf win, otherwise read Lidarr's config.xml."""
    url, key = settings.str("arrUrl"), settings.str("arrApiKey")
    if url and key:
        return ArrApp(url.rstrip("/"), key)
    root = ET.parse(config_xml).getroot()

    def get(tag: str) -> str:
        el = root.find(tag)
        return (el.text or "").strip() if el is not None else ""

    base = get("UrlBase").strip("/")
    port = get("Port") or "8686"
    url = f"http://127.0.0.1:{port}" + (f"/{base}" if base else "")
    return ArrApp(url, get("ApiKey"), get("InstanceName") or "Lidarr")

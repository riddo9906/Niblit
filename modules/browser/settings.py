"""Browser workspace settings owned by Core.

Settings are portable: they live under the shared Niblit data directory
(``NIBLIT_DATA_DIR`` when set), never in a fixed machine path. The renderer
reads them through ``GET /browser/settings`` and writes them through
``PUT /browser/settings``; the desktop host applies the values when it builds
or restarts a WebView2 child view.
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Mapping

from modules.data_paths import data_directory

DEFAULTS: dict[str, Any] = {
    "profile": "default",
    "homepage": "https://en.wikipedia.org/wiki/Steel",
    "search_engine": "https://duckduckgo.com/?q=",
    "default_zoom": 1.0,
    "adblock_enabled": True,
    "adblock_allowlist": [],
    "downloads_enabled": False,
    "gpu_mode": "default",
    "clear_on_exit": False,
    "send_do_not_track": False,
    "save_passwords": True,
}

GPU_MODES = ("default", "disabled", "low_power")
_LOCK = threading.RLock()


class BrowserSettingsError(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _browser_dir() -> Path:
    path = data_directory() / "browser"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _web_url(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 2048:
        raise BrowserSettingsError("invalid_url", f"{field} must be an http(s) URL")
    parts = urllib.parse.urlsplit(text)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise BrowserSettingsError("invalid_url", f"{field} must be an http(s) URL")
    return text


def _host(value: Any) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"^https?://", "", text).split("/")[0]
    if not text or len(text) > 253 or any(c in text for c in " \t\r\n"):
        raise BrowserSettingsError("invalid_domain", "allowlist entries must be domain names")
    if not re.fullmatch(r"[a-z0-9.-]+", text):
        raise BrowserSettingsError("invalid_domain", "allowlist entries must be domain names")
    return text


def validate_settings(payload: Mapping[str, Any], current: Mapping[str, Any] | None = None) -> dict[str, Any]:
    merged = {**DEFAULTS, **(current or {})}
    for key, value in payload.items():
        if key not in DEFAULTS:
            raise BrowserSettingsError("unknown_setting", f"{key} is not a browser setting")
        merged[key] = value
    profile = re.sub(r"[^a-z0-9_-]", "", str(merged.get("profile") or "default").lower())[:32]
    merged["profile"] = profile or "default"
    merged["homepage"] = _web_url(merged.get("homepage"), "homepage")
    merged["search_engine"] = _web_url(merged.get("search_engine"), "search_engine")
    try:
        zoom = float(merged.get("default_zoom", 1.0))
    except (TypeError, ValueError) as exc:
        raise BrowserSettingsError("invalid_zoom", "default_zoom must be a number") from exc
    if not (0.25 <= zoom <= 3.0):
        raise BrowserSettingsError("invalid_zoom", "default_zoom must be between 0.25 and 3.0")
    merged["default_zoom"] = round(zoom, 3)
    if str(merged.get("gpu_mode")) not in GPU_MODES:
        raise BrowserSettingsError("invalid_gpu_mode", f"gpu_mode must be one of {', '.join(GPU_MODES)}")
    allowlist = merged.get("adblock_allowlist") or []
    if not isinstance(allowlist, list) or len(allowlist) > 500:
        raise BrowserSettingsError("invalid_allowlist", "adblock_allowlist must be a list of at most 500 domains")
    merged["adblock_allowlist"] = sorted({_host(item) for item in allowlist})
    for flag in ("adblock_enabled", "downloads_enabled", "clear_on_exit", "send_do_not_track", "save_passwords"):
        value = merged.get(flag)
        if not isinstance(value, bool):
            raise BrowserSettingsError("invalid_flag", f"{flag} must be true or false")
    return merged


class BrowserSettingsStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else _browser_dir() / "settings.json"

    def load(self) -> dict[str, Any]:
        with _LOCK:
            data: dict[str, Any] = {}
            if self.path.is_file():
                try:
                    loaded = json.loads(self.path.read_text("utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except (OSError, ValueError):
                    data = {}
            return validate_settings({}, {**DEFAULTS, **data})

    def update(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        with _LOCK:
            current = self.load()
            merged = validate_settings(dict(payload), current)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(merged, indent=2, sort_keys=True), "utf-8")
            os.replace(tmp, self.path)
            return merged


_STORE: BrowserSettingsStore | None = None


def get_browser_settings() -> BrowserSettingsStore:
    global _STORE
    if _STORE is None or Path(os.environ.get("NIBLIT_DATA_DIR") or "") != getattr(_STORE, "_env_dir", None):
        _STORE = BrowserSettingsStore()
        _STORE._env_dir = Path(os.environ.get("NIBLIT_DATA_DIR") or "")  # type: ignore[attr-defined]
    return _STORE

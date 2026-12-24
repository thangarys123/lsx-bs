# SPDX-License-Identifier: GPL-2.0-only
"""Runtime configuration for all LSX-BS components.

Configuration is read from /etc/lsxbs/lsxbs.conf (JSON). Every key has a safe
default so a missing or partial file never prevents the services from starting.
Set LSXBS_DEV=1 to run from a source checkout (state kept under ./var).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

DEV = os.environ.get("LSXBS_DEV") == "1"

if DEV:
    _root = Path(os.environ.get("LSXBS_DEV_ROOT", Path(__file__).resolve().parents[3] / "var"))
    ETC_DIR = _root / "etc"
    STATE_DIR = _root / "lib"
    RUN_DIR = _root / "run"
    LOG_DIR = _root / "log"
else:
    ETC_DIR = Path("/etc/lsxbs")
    STATE_DIR = Path("/var/lib/lsxbs")
    RUN_DIR = Path("/run/lsxbs")
    LOG_DIR = Path("/var/log/lsxbs")

CONFIG_FILE = ETC_DIR / "lsxbs.conf"
TLS_DIR = ETC_DIR / "tls"
DB_FILE = STATE_DIR / "lsxbs.db"
AGENT_SOCKET = RUN_DIR / "agent.sock"
SUPPORT_DIR = STATE_DIR / "support"
DATASTORE_ROOT = _root / "datastores" if DEV else Path("/lsxbs/datastores")    # one directory (mount point) each
LOCKDOWN_FILE = STATE_DIR / "lockdown.json"
WEB_ROOT = Path(os.environ.get("LSXBS_WEB_ROOT", "/usr/share/lsxbs/web"))
if DEV and not WEB_ROOT.exists():
    WEB_ROOT = Path(__file__).resolve().parents[3] / "web" / "dist"

DEFAULTS = {
    "listen_address": "0.0.0.0",
    "https_port": 443,
    "http_redirect_port": 80,
    "session_idle_timeout": 1800,       # seconds
    "session_absolute_timeout": 43200,  # seconds
    "login_max_failures": 5,
    "login_lockout_seconds": 300,
    "api_rate_per_minute": 1200,
    "metrics_interval": 3,
    "metrics_history": 1200,            # samples kept in memory (1h @ 3s)
    "lbtp_port": 8471,                    # LSX Backup Transfer Protocol (service lsxbs-lbtp)
    "max_upload_bytes": 64 * 1024 ** 3,
    "trusted_origins": [],
    "update_url": "",                     # "" = the GitHub releases branch (host/update.py), "off" = no updates
    "console_blank_minutes": -1,          # DCUI screen + backlight off after N idle minutes; -1 = 10 on laptops, 0 = never
}


def load() -> dict:
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            for k, v in data.items():
                if k in DEFAULTS and isinstance(v, type(DEFAULTS[k])):
                    cfg[k] = v
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:  # pragma: no cover - logged by caller
        cfg["_config_error"] = str(exc)
    if DEV:
        cfg["https_port"] = int(os.environ.get("LSXBS_DEV_PORT", "8445"))
        cfg["lbtp_port"] = int(os.environ.get("LSXBS_DEV_LBTP_PORT", "8471"))
        cfg["http_redirect_port"] = 0
        cfg["listen_address"] = os.environ.get("LSXBS_DEV_LISTEN", "127.0.0.1")
    return cfg


def ensure_dirs() -> None:
    for d in (ETC_DIR, TLS_DIR, STATE_DIR, RUN_DIR, LOG_DIR) + ((DATASTORE_ROOT,) if DEV else ()):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            pass

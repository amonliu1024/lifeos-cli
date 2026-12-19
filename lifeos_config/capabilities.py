"""Side-effect-free capability probes for built-in LifeOS modules."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .core import LifeOSConfig, SUPPORTED_PROJECT_SOURCES, SUPPORTED_SESSION_SOURCES
from lifeos_sessions.adapters import source_roots


def _status(status: str, reason: str) -> dict[str, str]:
    return {"status": status, "reason": reason}


# Sources whose sessions are stored zstd-compressed, read through the local
# ``zstd`` binary: DeepSeek always, Codex once a rollout is finished.
_ZSTD_ONLY_SOURCES = {"deepseek"}
_ZSTD_PARTLY_SOURCES = {"codex"}


def capability_report(config: LifeOSConfig) -> dict[str, Any]:
    sessions: dict[str, dict[str, str]] = {}
    zstd_ready = shutil.which("zstd") is not None
    for source in SUPPORTED_SESSION_SOURCES:
        if source not in config.session_sources:
            sessions[source] = _status("disabled", "not_enabled")
        elif not any(path.is_dir() for path in source_roots(source)):
            sessions[source] = _status("unavailable", "source_directory_missing")
        elif not zstd_ready and source in _ZSTD_ONLY_SOURCES:
            sessions[source] = _status("unavailable", "zstd_missing")
        elif not zstd_ready and source in _ZSTD_PARTLY_SOURCES:
            sessions[source] = _status("ready", "compressed_sessions_unreadable_zstd_missing")
        else:
            sessions[source] = _status("ready", "source_directory_available")

    project_sources = {
        source: _status(
            "ready" if source in config.project_sources else "disabled",
            "enabled" if source in config.project_sources else "not_enabled",
        )
        for source in SUPPORTED_PROJECT_SOURCES
    }

    if not config.dchat.enabled:
        dchat = _status("disabled", "not_enabled")
    elif config.dchat.dws_wrapper and Path(config.dchat.dws_wrapper).is_file():
        dchat = _status("ready", "configured")
    else:
        dchat = _status("unavailable", "dws_wrapper_missing")

    if not config.calendar.enabled:
        calendar = _status("disabled", "not_enabled")
    elif config.dchat.dws_wrapper and Path(config.dchat.dws_wrapper).is_file():
        calendar = _status("ready", "configured")
    else:
        calendar = _status("unavailable", "dws_wrapper_missing")

    missing_project_roots = [
        root for root in config.project_roots if not Path(root).is_dir()
    ]
    if not config.project_roots:
        projects = {
            **_status("unconfigured", "no_discovery_roots"),
            "roots": [],
            "missing_roots": [],
        }
    elif missing_project_roots:
        projects = {
            **_status("unavailable", "discovery_root_missing"),
            "roots": list(config.project_roots),
            "missing_roots": missing_project_roots,
        }
    else:
        projects = {
            **_status("ready", "discovery_roots_available"),
            "roots": list(config.project_roots),
            "missing_roots": [],
        }

    if config.mirror_target is None:
        mirror = _status("disabled", "not_configured")
    elif shutil.which("rsync"):
        mirror = _status("ready", "configured")
    else:
        mirror = _status("unavailable", "rsync_missing")

    return {
        "config": {
            "path": str(config.path),
            "status": "ready" if config.exists else "unconfigured",
        },
        "modules": {
            "work": _status("ready", "built_in"),
            "company_time": _status("ready", "built_in"),
            "project": projects,
            "reports": _status("ready", "built_in"),
            "git": _status(
                "ready" if shutil.which("git") else "unavailable",
                "git_available" if shutil.which("git") else "git_missing",
            ),
            "sessions": {
                "status": "ready" if any(
                    item["status"] == "ready" for item in sessions.values()
                ) else "unavailable",
                "sources": sessions,
            },
            "dchat": dchat,
            "calendar": calendar,
            "project_sources": project_sources,
            "mirror": mirror,
        },
    }


__all__ = ["capability_report"]

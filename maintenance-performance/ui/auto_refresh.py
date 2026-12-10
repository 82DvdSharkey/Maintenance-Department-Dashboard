"""Background source scanning and browser-side data-version refresh."""
from __future__ import annotations

import threading
import time
from datetime import datetime

import streamlit as st
from sqlalchemy.engine import Engine

from database.database import get_app_settings, get_data_version, load_settings
from ingestion.daily_reports import refresh_daily_sources
from ingestion.file_manager import SOURCES, refresh_weekly_data, source_scan_warning

CHECK_SECONDS = 60
_THREAD_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None
_STATE = {"last_scan": 0.0, "last_result": "pending", "last_error": ""}


def _scan_loop(engine: Engine) -> None:
    while True:
        settings = get_app_settings(engine)
        interval = int(settings.get("auto_refresh_minutes", 15) or 0)
        now = time.monotonic()
        if interval and now - _STATE["last_scan"] >= interval * 60:
            _STATE["last_scan"] = now
            try:
                configured_sources = load_settings()
                weekly = refresh_weekly_data(engine, configured_sources)
                daily = refresh_daily_sources(engine, configured_sources)
                failed = sum(item.status == "failed" for item in weekly) + sum(
                    item.get("status") == "failed" for item in daily)
                changed = sum(item.status == "success" for item in weekly) + sum(
                    item.get("status") == "success" for item in daily)
                _STATE["last_result"] = (
                    f"{datetime.now():%Y-%m-%d %H:%M} · {changed} file(s) imported"
                    + (f", {failed} failed" if failed else "")
                )
                _STATE["last_error"] = ""
            except Exception as exc:
                _STATE["last_error"] = f"{type(exc).__name__}: {exc}"
                _STATE["last_result"] = f"{datetime.now():%Y-%m-%d %H:%M} · scan failed"
        time.sleep(5 if not interval else min(60, max(5, interval * 60 - (time.monotonic() - _STATE["last_scan"]))))


def ensure_background_importer(engine: Engine) -> None:
    """Start one server-process worker; imports continue when no browser is connected."""
    global _THREAD
    with _THREAD_LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return
        _THREAD = threading.Thread(
            target=_scan_loop,
            args=(engine,),
            name="maintenance-report-importer",
            daemon=True,
        )
        _THREAD.start()


@st.fragment(run_every=CHECK_SECONDS)
def auto_refresh(engine: Engine, settings: dict, loaded_version: int) -> None:
    interval = int(get_app_settings(engine).get("auto_refresh_minutes", 15) or 0)
    if _STATE["last_error"]:
        st.warning(f"Background import error: {_STATE['last_error']}")
    for spec in SOURCES.values():
        if warning := source_scan_warning(spec, settings):
            st.warning(warning)
    if get_data_version(engine) != loaded_version:
        st.rerun(scope="app")
    if interval:
        st.caption(f":material/schedule: Background scan every {interval} min · Last: {_STATE['last_result']}")
    else:
        st.caption(":material/schedule: Background scanning is off (Administration → Data Sources)")

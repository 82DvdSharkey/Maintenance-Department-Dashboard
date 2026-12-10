import os
from datetime import datetime

import pandas as pd
import pytest
from sqlalchemy import insert, inspect, text

from database.database import create_db_engine, init_db
from database.models import FileImportHistory
from database.repository import (
    create_technician,
    load_dayforce,
    load_fiix,
    load_pm_status,
    save_dayforce_week,
    save_pm_status_week,
)
from ingestion.file_manager import (
    SOURCES, SourceSpec, _already_imported, _file_identity, import_file, scan_source_files, source_scan_warning,
)
from kpi.labor_efficiency import qualifying_labor_rows
from utils.validation import LoadResult, to_hours


def test_source_warnings_distinguish_missing_and_nonmatching_folders(tmp_path):
    spec = SOURCES["fiix"]
    settings = {"fiix_source_dir": "", "fiix_file_patterns": ["*/*.csv"]}
    assert "not configured" in source_scan_warning(spec, settings)

    settings["fiix_source_dir"] = str(tmp_path / "missing")
    assert "not found" in source_scan_warning(spec, settings)

    settings["fiix_source_dir"] = str(tmp_path)
    (tmp_path / "FiixCW49.csv").write_text("data")
    assert "No files match" in source_scan_warning(spec, settings)

    settings["fiix_file_patterns"] = ["*.csv", "*/*.csv"]
    assert source_scan_warning(spec, settings) is None


def test_source_warning_reports_inaccessible_folder(tmp_path, monkeypatch):
    def deny_access(_path):
        raise PermissionError("access denied")

    monkeypatch.setattr("ingestion.file_manager.os.scandir", deny_access)
    settings = {"fiix_source_dir": str(tmp_path), "fiix_file_patterns": ["*.csv"]}
    assert "access denied" in source_scan_warning(SOURCES["fiix"], settings)


def test_parent_folder_finds_reports_across_year_rollover(tmp_path):
    for year in ("2026", "2027"):
        folder = tmp_path / year
        folder.mkdir()
        (folder / f"Fiix{year}CW01.csv").write_text("data")

    settings = {"fiix_source_dir": str(tmp_path), "fiix_file_patterns": ["*.csv", "*/*.csv"]}
    assert {path.parent.name for path in scan_source_files(SOURCES["fiix"], settings)} == {"2026", "2027"}
    assert source_scan_warning(SOURCES["fiix"], settings) is None


def test_source_warnings_are_visible_in_sidebar(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest
    import ui.auto_refresh as refresh_ui

    monkeypatch.setattr(refresh_ui, "get_app_settings", lambda _engine: {"auto_refresh_minutes": 0})
    monkeypatch.setattr(refresh_ui, "get_data_version", lambda _engine: 0)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from ui.auto_refresh import auto_refresh\n"
        "with st.sidebar:\n"
        "    auto_refresh(None, st.session_state['settings'], 0)\n"
    )
    app.session_state["settings"] = {
        "fiix_source_dir": str(tmp_path),
        "fiix_file_patterns": ["*.csv"],
        "ignition_source_dir": "",
        "dayforce_source_dir": str(tmp_path / "missing"),
    }

    app.run()

    assert not app.exception
    warnings = [item.value for item in app.sidebar.warning]
    assert any("Fiix: No files match" in item for item in warnings)
    assert any("Ignition: source folder is not configured" in item for item in warnings)
    assert any("Dayforce: source folder not found" in item for item in warnings)

    (tmp_path / "FiixCW49.csv").write_text("data")
    app.run()
    assert not any("Fiix:" in item.value for item in app.sidebar.warning)


def test_invalid_dayforce_number_does_not_delete_saved_hours(tmp_path):
    engine = create_db_engine(tmp_path / "dayforce.db")
    init_db(engine)
    try:
        technician_id = create_technician(engine, "Audit Technician", dayforce_id="AUDIT-1")
        save_dayforce_week(engine, 2026, 40, [{"technician_id": technician_id, "regular_hours": 40}])

        with pytest.raises(ValueError, match="Invalid numeric value"):
            save_dayforce_week(engine, 2026, 40, [
                {"technician_id": technician_id, "regular_hours": "not-a-number"},
            ])

        saved = load_dayforce(engine)
        assert len(saved) == 1
        assert saved.iloc[0]["regular_hours"] == pytest.approx(40)
    finally:
        engine.dispose()


def test_invalid_pm_number_does_not_delete_saved_counts(tmp_path):
    engine = create_db_engine(tmp_path / "pm.db")
    init_db(engine)
    try:
        save_pm_status_week(engine, 2026, 40, [{"area": "Audit", "pm_open": 12, "pm_closed": 8}])

        with pytest.raises(ValueError, match="Invalid numeric value"):
            save_pm_status_week(engine, 2026, 40, [
                {"area": "Audit", "pm_open": "not-a-number", "pm_closed": None},
            ])

        saved = load_pm_status(engine)
        assert len(saved) == 1
        assert saved.iloc[0]["pm_open"] == pytest.approx(12)
        assert saved.iloc[0]["pm_closed"] == pytest.approx(8)
    finally:
        engine.dispose()


def test_fractional_pm_count_does_not_overwrite_saved_counts(tmp_path):
    engine = create_db_engine(tmp_path / "fractional-pm.db")
    init_db(engine)
    try:
        save_pm_status_week(engine, 2026, 40, [{"area": "Audit", "pm_open": 12, "pm_closed": 8}])

        with pytest.raises(ValueError, match="whole number"):
            save_pm_status_week(engine, 2026, 40, [
                {"area": "Audit", "pm_open": 12.5, "pm_closed": 8},
            ])

        saved = load_pm_status(engine)
        assert len(saved) == 1
        assert saved.iloc[0]["pm_open"] == pytest.approx(12)
        assert saved.iloc[0]["pm_closed"] == pytest.approx(8)
    finally:
        engine.dispose()


def test_fiix_hhmm_rejects_minutes_outside_range():
    parsed = to_hours(pd.Series(["1:59", "1:60", "1:90"]))

    assert parsed.iloc[0] == pytest.approx(1 + 59 / 60)
    assert pd.isna(parsed.iloc[1])
    assert pd.isna(parsed.iloc[2])


def test_negative_fiix_time_is_not_eligible_for_labor():
    fiix = pd.DataFrame({
        "wo": ["valid", "negative"],
        "counts_toward_labor": [True, True],
        "technician_id": pd.array([1, 1], dtype="Int64"),
        "time_spent_hours": [2.0, -1.0],
    })

    assert qualifying_labor_rows(fiix)["wo"].tolist() == ["valid"]


def test_changed_same_size_file_is_pending_even_with_same_timestamp(tmp_path):
    path = tmp_path / "FiixCW40.csv"
    path.write_bytes(b"AAAA")
    modified, size, file_hash = _file_identity(path)
    engine = create_db_engine(tmp_path / "imports.db")
    init_db(engine)
    try:
        with engine.begin() as conn:
            conn.execute(insert(FileImportHistory).values(
                source="fiix",
                filename=path.name,
                full_path=str(path.resolve()),
                file_modified=modified,
                file_size=size,
                file_hash=file_hash,
                import_datetime=datetime.now(),
                status="success",
            ))

        with engine.connect() as conn:
            assert _already_imported(conn, path)

        path.write_bytes(b"BBBB")
        os.utime(path, (path.stat().st_atime, modified.timestamp()))

        with engine.connect() as conn:
            assert not _already_imported(conn, path)
    finally:
        engine.dispose()


def test_updated_file_can_import_new_work_orders_with_unchanged_stat_identity(tmp_path):
    path = tmp_path / "FiixCW40.csv"
    path.write_bytes(b"WO01")
    engine = create_db_engine(tmp_path / "updated-file.db")
    init_db(engine)

    def loader(source, _settings):
        return LoadResult(
            frame=pd.DataFrame({"wo": [source.read_text()], "wo_type": ["Reactive"], "week_key": [202640]}),
            source_rows=1,
        )

    spec = SourceSpec("fiix", "Fiix", "fiix_work_orders", "wo", "", "", loader=loader)
    try:
        assert import_file(engine, spec, path, {}).inserted == 1
        modified = path.stat().st_mtime
        path.write_bytes(b"WO02")
        os.utime(path, (path.stat().st_atime, modified))

        outcome = import_file(engine, spec, path, {})

        assert outcome.status == "success"
        assert outcome.inserted == 1
        assert set(load_fiix(engine)["wo"]) == {"WO01", "WO02"}
    finally:
        engine.dispose()


def test_existing_import_history_schema_adds_file_hash_column(tmp_path):
    engine = create_db_engine(tmp_path / "old-schema.db")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE file_import_history (import_id INTEGER PRIMARY KEY)"))

        init_db(engine)

        columns = {column["name"] for column in inspect(engine).get_columns("file_import_history")}
        assert "file_hash" in columns
    finally:
        engine.dispose()

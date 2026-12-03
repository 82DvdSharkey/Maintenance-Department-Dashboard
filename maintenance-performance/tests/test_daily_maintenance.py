import json
from datetime import date, datetime, timedelta
from io import BytesIO

import pandas as pd
import pytest
from openpyxl import Workbook
from sqlalchemy import select

from database.daily_repository import (
    load_daily_actions,
    load_daily_fld,
    load_daily_mappings,
    load_manual_shift_availability,
)
from database.database import PROJECT_ROOT, create_db_engine, init_db, load_settings
from database.models import DailyActionHistory, DailyIgnitionCall, DailySourceImport, DailyWorkOrder
from ingestion.daily_reports import (
    assign_shift,
    import_daily_file,
    normalize_percent,
    reporting_date,
    refresh_daily_sources,
    scan_daily_files,
    save_asset_mappings,
    save_daily_actions,
    save_manual_shift_availability,
    _ignition_payload,
    _fiix_payload,
    _fld_payload,
)
from pages.daily_dashboard import (
    NO_MATCH,
    _action_impact_row,
    _asset_activity,
    _asset_trend_table,
    _filter_shift,
    _four_week_table,
    _is_designated,
    _area_key,
    _line_metrics,
    _mapped_area_keys,
    _shift_category_chart,
    _trend_status,
)
from reporting.daily_dashboard_pdf import DailyDashboardPdf, build_daily_dashboard_pdf

SHIFT_WINDOWS = {
    "1st": ["07:00", "15:00"],
    "2nd": ["15:00", "23:00"],
    "3rd": ["23:00", "07:00"],
}


@pytest.mark.parametrize(("stamp", "expected"), [
    (datetime(2026, 11, 20, 6, 59), "3rd"),
    (datetime(2026, 11, 20, 7, 0), "1st"),
    (datetime(2026, 11, 20, 14, 59), "1st"),
    (datetime(2026, 11, 20, 15, 0), "2nd"),
    (datetime(2026, 11, 20, 22, 59), "2nd"),
    (datetime(2026, 11, 20, 23, 0), "3rd"),
])
def test_shift_boundaries_include_start_and_exclude_end(stamp, expected):
    assert assign_shift(stamp, SHIFT_WINDOWS) == expected


def test_reporting_date_assigns_third_shift_to_the_day_it_ends_on():
    assert reporting_date(datetime(2026, 11, 18, 23, 0), "23:00") == date(2026, 11, 19)
    assert reporting_date(datetime(2026, 11, 19, 6, 59), "23:00") == date(2026, 11, 19)
    assert reporting_date(datetime(2026, 11, 19, 13, 0), "23:00") == date(2026, 11, 19)
    assert reporting_date(datetime(2026, 11, 19, 22, 59), "23:00") == date(2026, 11, 19)


def test_manual_shift_availability_saves_overwrites_clears_and_validates():
    engine = create_db_engine(":memory:")
    init_db(engine)
    day = date(2026, 11, 19)
    assert save_manual_shift_availability(engine, "FA", day, [
        {"shift": "1st", "availability_pct": 80.0, "comments": "first"},
        {"shift": "2nd", "availability_pct": None, "comments": ""},
    ]) == 1
    save_manual_shift_availability(engine, "FA", day, [{"shift": "1st", "availability_pct": 85.5, "comments": "fixed"}])
    saved = load_manual_shift_availability(engine, "FA", day, day)
    assert saved.set_index("shift")["availability_pct"].to_dict() == {"1st": 85.5}

    save_manual_shift_availability(engine, "FA", day, [{"shift": "1st", "availability_pct": None, "comments": ""}])
    assert load_manual_shift_availability(engine, "FA", day, day).empty

    with pytest.raises(ValueError):
        save_manual_shift_availability(engine, "FA", day, [{"shift": "1st", "availability_pct": 101.0}])
    with pytest.raises(ValueError):
        save_manual_shift_availability(engine, "FA", day, [{"shift": "4th", "availability_pct": 50.0}])


def test_manual_shift_availability_is_scoped_to_department_and_date():
    engine = create_db_engine(":memory:")
    init_db(engine)
    save_manual_shift_availability(engine, "SMT", date(2026, 11, 19), [{"shift": "3rd", "availability_pct": 60.0}])
    assert load_manual_shift_availability(engine, "FA", date(2026, 11, 19), date(2026, 11, 19)).empty
    assert load_manual_shift_availability(engine, "SMT", date(2026, 11, 18), date(2026, 11, 18)).empty
    assert len(load_manual_shift_availability(engine, "SMT", date(2026, 11, 19), date(2026, 11, 19))) == 1


def test_shift_chart_excludes_other_work_order_types():
    orders = pd.DataFrame([
        {"wo": "1", "wo_type": "Reactive-ENG", "shift": "1st"},
        {"wo": "2", "wo_type": "Unrecognized type", "shift": "1st"},
        {"wo": "3", "wo_type": "Other", "shift": "2nd"},
    ])
    figure = _shift_category_chart(orders)
    assert [trace.name for trace in figure.data] == ["Reactive-ENG"]
    assert _shift_category_chart(orders[orders["wo_type"] == "Other"]) is None


def test_daily_dashboard_pdf_is_two_landscape_pages_and_survives_missing_data():
    pypdf = pytest.importorskip("pypdf")
    populated = DailyDashboardPdf(
        department="FA", report_day=date(2026, 11, 19), shift="All shifts", parent="All parent assets",
        availability={"1st": 91.2, "2nd": 78.0, "3rd": None}, target=80.0, green_target=88.5,
        status_colors={"red": "#dc2626", "yellow": "#f59e0b", "green": "#16a34a"},
        shift_counts=pd.DataFrame({"Reactive": [2, 1, 0]}, index=["1st", "2nd", "3rd"]),
        category_colors={"Reactive": "#e07b39"},
        lines=pd.DataFrame({"parent_asset": ["Line $1", "Line 2"], "availability_pct": [91.0, 79.0],
                            "unplanned_downtime_hours": [1.5, 4.0]}),
        reactive=pd.DataFrame({"parent_asset": ["Line $1", "Line $1"], "sub_asset": ["Robot", None],
                               "wo": ["1", "2"]}),
        top_assets=["Line $1", "Line 2"], trend_window="Rolling 28 days: 2026-10-23 through 2026-11-19.",
        trend_table=pd.DataFrame({"Parent asset": ["Line $1", "Line 2"], "Availability (%)": [91.0, None],
                                  "Reactive work orders": [3, 0]}),
        trend_colors=pd.DataFrame({"Availability (%)": ["green", None], "Reactive work orders": ["red", None]}),
        actions=pd.DataFrame({"parent_asset": ["Line $1"], "action": ["Replace robot gripper"], "owner": ["J. Doe"],
                              "due_date": [date(2026, 11, 25)], "status": ["Open"],
                              "follow_up_notes": [None]}),
        notes=["Availability method: test."],
    )
    pdf_bytes = build_daily_dashboard_pdf(populated)
    assert pdf_bytes.startswith(b"%PDF")
    reader = pypdf.PdfReader(BytesIO(pdf_bytes))
    assert len(reader.pages) == 2
    for page in reader.pages:
        assert float(page.mediabox.width) > float(page.mediabox.height)

    empty = DailyDashboardPdf(
        department="SMT", report_day=date(2026, 11, 19), shift="1st", parent="All parent assets",
        availability={"1st": None, "2nd": None, "3rd": None}, target=80.0, green_target=88.5,
        status_colors={"red": "#dc2626", "yellow": "#f59e0b", "green": "#16a34a"},
        shift_counts=pd.DataFrame(), category_colors={}, lines=pd.DataFrame(columns=[
            "parent_asset", "availability_pct", "unplanned_downtime_hours"]),
        reactive=pd.DataFrame(columns=["parent_asset", "sub_asset", "wo"]), top_assets=[],
    )
    assert build_daily_dashboard_pdf(empty).startswith(b"%PDF")


def test_designated_filter_keeps_chart_categories_such_as_consumables():
    reactive_prefixes, pm_terms = ["Reactive"], ["PM"]
    assert _is_designated("Consumables", reactive_prefixes, pm_terms)
    assert _is_designated("Changeover", reactive_prefixes, pm_terms)
    assert _is_designated("Reactive-ENG", reactive_prefixes, pm_terms)
    assert not _is_designated("Unrecognized type", reactive_prefixes, pm_terms)


def test_line_without_downtime_events_is_zero_when_downtime_table_has_data():
    metrics = pd.DataFrame([
        {"line_name": "smt_3", "shift": None, "availability_pct": 24.0, "planned_hours": None,
         "unplanned_downtime_hours": None, "oee_pct": 30.0, "performance_pct": None, "fld_ftt_pct": 100.0},
        {"line_name": "smt_7", "shift": None, "availability_pct": 14.0, "planned_hours": None,
         "unplanned_downtime_hours": None, "oee_pct": 13.0, "performance_pct": None, "fld_ftt_pct": 97.0},
    ])
    downtime = pd.DataFrame([{"line_name": "smt_3", "shift": None, "duration_hours": 6.5}])
    mappings = pd.DataFrame([
        {"fld_line_name": "smt_3", "parent_asset": "SMT3", "included": 1},
        {"fld_line_name": "smt_7", "parent_asset": "SMT7", "included": 1},
    ])
    lines = _line_metrics(metrics, downtime, mappings).set_index("parent_asset")
    assert lines.loc["SMT3", "unplanned_downtime_hours"] == pytest.approx(6.5)
    assert lines.loc["SMT7", "unplanned_downtime_hours"] == pytest.approx(0.0)


@pytest.mark.parametrize(("raw", "expected"), [
    (0.85, 85.0),
    ("85%", 85.0),
    (85, 85.0),
    (None, None),
    (-2, None),
    (101, None),
])
def test_percentage_conversion_and_validation(raw, expected):
    assert normalize_percent(raw) == expected


def _settings():
    fields = {
        "line_name": "Line Name",
        "shift": "Shift",
        "availability": "Availability",
        "planned_hours": "Planned Hours",
        "downtime_hours": "Unplanned Downtime",
        "oee": "OEE",
        "performance": "Performance",
        "ftt": "FTT",
        "report_date": "Report Date",
    }
    return {
        "daily_sources": {"FA": {"fld": {
            "directory": "",
            "patterns": ["*.csv"],
            "sheet": "",
            "metrics_columns": fields,
            "downtime_columns": {
                "line_name": "Line Name",
                "shift": "Shift",
                "station": "Station",
                "category": "Category",
                "duration_hours": "Duration Hours",
                "report_date": "Report Date",
            },
        }}},
        "daily_reporting_day_start": {"FA": "07:00"},
    }


def _fld_csv(path, availability, line="Line A"):
    path.write_text(
        "Report Date,Line Name,Shift,Availability,Planned Hours,Unplanned Downtime,OEE,Performance,FTT\n"
        f"2026-11-20,{line},1st,{availability},8,1,80,85,90\n",
        encoding="utf-8",
    )
    return path


def test_reimport_replaces_corrected_rows_and_keeps_action_history(tmp_path):
    engine = create_db_engine(":memory:")
    init_db(engine)
    source = _fld_csv(tmp_path / "FLD_2026-11-20.csv", "85%")
    config = _settings()["daily_sources"]["FA"]["fld"]

    first = import_daily_file(engine, "FA", "fld", source, config, _settings(), settle_seconds=0)
    same = import_daily_file(engine, "FA", "fld", source, config, _settings(), settle_seconds=0)
    assert first["status"] == "success"
    assert same["status"] == "unchanged"

    save_daily_actions(engine, [{
        "department": "FA",
        "report_date": date(2026, 11, 20),
        "parent_asset": "Line A Press",
        "action": "Inspect guard",
        "owner": "Team lead",
    }])
    _fld_csv(source, "72%", line="Line A")
    corrected = import_daily_file(engine, "FA", "fld", source, config, _settings(), settle_seconds=0)
    assert corrected["status"] == "success"
    metrics, _ = load_daily_fld(engine, "FA", date(2026, 11, 20), date(2026, 11, 20))
    assert metrics["availability_pct"].tolist() == [72.0]
    actions = load_daily_actions(engine, "FA", date(2026, 11, 20), date(2026, 11, 20))
    assert actions.iloc[0]["action"] == "Inspect guard"
    with engine.connect() as conn:
        statuses = conn.execute(select(DailySourceImport.status)).scalars().all()
        history_count = conn.execute(select(DailyActionHistory.history_id)).scalars().all()
    assert statuses.count("superseded") == 1
    assert len(history_count) == 1

    source.write_text("not,a,valid,report\n1,2,3,4\n", encoding="utf-8")
    failed = import_daily_file(engine, "FA", "fld", source, config, _settings(), settle_seconds=0)
    assert failed["status"] == "failed"
    metrics, _ = load_daily_fld(engine, "FA", date(2026, 11, 20), date(2026, 11, 20))
    assert metrics["availability_pct"].tolist() == [72.0]


def test_fld_import_reports_lines_without_asset_mapping(tmp_path):
    engine = create_db_engine(":memory:")
    init_db(engine)
    config = _settings()["daily_sources"]["FA"]["fld"]

    first = import_daily_file(engine, "FA", "fld", _fld_csv(tmp_path / "FLD_2026-11-20.csv", "85%"),
                              config, _settings(), settle_seconds=0)
    assert first["new_lines"] == ["Line A"]

    save_asset_mappings(engine, "FA", [{"fld_line_name": "Line A", "parent_asset": "Press 1"}])
    second = import_daily_file(engine, "FA", "fld",
                               _fld_csv(tmp_path / "FLD_2026-11-21.csv", "86%", line="Line A"),
                               config, _settings(), settle_seconds=0)
    assert second["new_lines"] == []

    engine = create_db_engine(":memory:")
    init_db(engine)
    save_asset_mappings(engine, "FA", [
        {"fld_line_name": "Line A", "parent_asset": "Press 1", "aliases": "A1\nLineA"},
        {"fld_line_name": "Line A", "parent_asset": "Press 2", "aliases": "A1"},
    ])
    mappings = load_daily_mappings(engine, "FA")
    assert len(mappings) == 2
    assert set(mappings["parent_asset"]) == {"Press 1", "Press 2"}
    assert "A1" in mappings.iloc[0]["aliases"]


def test_fiix_corrected_export_replaces_matching_labor_detail_without_double_counting(tmp_path):
    settings = load_settings()
    engine = create_db_engine(":memory:")
    init_db(engine)
    header = ("WO,WO Type,FF Group,TL,Parent Asset,Asset,Task Description,Task Notes Completion,"
              "Completed By,Time Spent,Date Created,Date Completed,Status\n")
    first = tmp_path / "Fiix_original.csv"
    first.write_text(
        header + "0007,Reactive,FA,0012,Press 1,Feeder,Feed fault,Initial note,Tech A,0.5,"
        "11/20/2026 08:00,11/20/2026 09:00,Closed\n",
        encoding="utf-8",
    )
    config = settings["daily_sources"]["FA"]["fiix"]
    assert import_daily_file(engine, "FA", "fiix", first, config, settings, settle_seconds=0)["status"] == "success"

    corrected = tmp_path / "Fiix_corrected.csv"
    corrected.write_text(
        header + "0007,Reactive,FA,0012,Press 1,Feeder,Feed fault,Corrected note,Tech A,0.5,"
        "11/20/2026 08:00,11/20/2026 09:00,Closed\n",
        encoding="utf-8",
    )
    assert import_daily_file(
        engine, "FA", "fiix", corrected, config, settings, settle_seconds=0,
    )["status"] == "success"

    with engine.connect() as conn:
        rows = conn.execute(select(DailyWorkOrder.wo, DailyWorkOrder.completion_notes)).all()
    assert rows == [("0007", "Corrected note")]


def test_ignition_counts_only_maintenance_calls(tmp_path):
    source = tmp_path / "Ignition_2026-11-20.csv"
    source.write_text(
        "ID,IgnMachineName,EventDescription,TechName,CallType,CallTime,RawCallDuration\n"
        "1,Line A,Maintenance alarm,Tech A,Maintenance,2026-11-20 08:00,600\n"
        "2,Line A,Team leader call,Tech B,Team Leader,2026-11-20 09:00,300\n"
        "3,Line B,Other line alarm,Tech C,Maintenance,2026-11-20 10:00,120\n",
        encoding="utf-8",
    )
    config = {"columns": {
        "call_id": "ID",
        "line_name": "IgnMachineName",
        "event_description": "EventDescription",
        "technician": "TechName",
        "call_type": "CallType",
        "call_time": "CallTime",
        "call_duration_seconds": "RawCallDuration",
    }}

    calls, report_day = _ignition_payload(source, config, "23:00")

    assert report_day == date(2026, 11, 20)
    assert [call["call_id"] for call in calls] == ["1", "3"]
    assert all(call["call_type"] == "Maintenance" for call in calls)
    assert calls[0]["call_duration_min"] == 10.0


def test_department_filters_keep_only_configured_fiix_groups_and_ignition_factories(tmp_path):
    fiix = tmp_path / "Fiix.csv"
    fiix.write_text(
        "WO,FF Group,Parent Asset\n"
        "1,FA,Line A\n"
        "2,POST SMT,Line B\n"
        "3,FACILITY,Line C\n",
        encoding="utf-8",
    )
    ignition = tmp_path / "Ignition.csv"
    ignition.write_text(
        "ID,FocusFactory,CallType,CallTime\n"
        "1,DAS1,Maintenance,2026-11-20 08:00\n"
        "2,Post-SMT,Maintenance,2026-11-20 09:00\n"
        "3,DAS1,Team Leader,2026-11-20 10:00\n",
        encoding="utf-8",
    )

    fiix_orders, _ = _fiix_payload(fiix, {"columns": {"wo": "WO", "ff_group": "FF Group", "parent_asset": "Parent Asset"}, "ff_groups": ["SMT", "POST SMT"]})
    ignition_calls, _ = _ignition_payload(ignition, {"columns": {"call_id": "ID", "focus_factory": "FocusFactory", "call_type": "CallType", "call_time": "CallTime"}, "focus_factories": ["DAS1"]}, "07:00")

    assert [order["wo"] for order in fiix_orders] == ["2"]
    assert [call["call_id"] for call in ignition_calls] == ["1"]


def test_four_week_averages_use_valid_days_and_report_coverage():
    start = date(2026, 10, 24)
    metrics = pd.DataFrame({
        "report_date": pd.to_datetime([start, start + timedelta(days=1)]),
        "availability_pct": [70.0, 90.0],
        "planned_hours": [8.0, 8.0],
        "unplanned_downtime_hours": [2.0, 0.0],
    })
    empty_downtime = pd.DataFrame(columns=["report_date", "duration_hours"])
    work_orders = pd.DataFrame({
        "report_date": [start, start],
        "category": ["Reactive", "PM"],
        "wo": ["0001", "0002"],
        "time_spent_hours": [1.0, 2.0],
    })
    calls = pd.DataFrame(columns=["report_date", "record_id", "ack_duration_min",
                                  "response_duration_min", "repair_duration_min", "call_duration_min"])
    coverage = {
        "fiix": {start, start + timedelta(days=1)},
        "ignition": set(),
    }
    table, averages = _four_week_table(
        metrics, empty_downtime, work_orders, calls, coverage, start + timedelta(days=27))
    assert averages["Availability (%)"] == pytest.approx((80.0, 2))
    assert averages["Reactive work orders"] == pytest.approx((0.5, 2))
    assert table.loc[0, "Reactive work orders"] == 1
    assert pd.isna(table.loc[2, "Reactive work orders"])


def test_asset_trend_applies_window_and_shift_to_parent_asset_records():
    mappings = pd.DataFrame([{"parent_asset": "Oven 1", "fld_line_name": "FA L1", "aliases": "Oven1", "included": True}])
    metrics = pd.DataFrame({
        "line_name": ["FA L1", "FA L1", "FA L1", "FA L2"],
        "report_date": pd.to_datetime(["2026-11-01", "2026-11-02", "2026-11-10", "2026-11-02"]),
        "availability_pct": [90.0, 80.0, 70.0, 10.0],
        "unplanned_downtime_hours": [1.0, 2.0, 3.0, 50.0],
    })
    downtime = pd.DataFrame(columns=["line_name", "report_date", "duration_hours", "shift"])
    orders = pd.DataFrame({
        "wo": ["1", "2", "3", "4", "5"],
        "parent_asset": ["Oven 1", "Oven 1", "Oven 1", "Oven 1", "Other asset"],
        "category": ["Reactive", "Reactive", "PM", "Reactive", "Reactive"],
        "report_date": [date(2026, 11, 2), date(2026, 11, 2), date(2026, 11, 2), date(2026, 11, 20),
                        date(2026, 11, 2)],
        "time_spent_hours": [2.0, 1.0, 0.5, 4.0, 4.0],
        "shift": ["2nd", "3rd", "2nd", "2nd", "2nd"],
    })
    calls = pd.DataFrame({
        "line_name": ["FA L1", "FA L1"], "area_name": ["Oven 1", "Oven 1"], "record_id": ["10", "11"],
        "report_date": [date(2026, 11, 2), date(2026, 11, 2)], "shift": ["2nd", "3rd"],
    })

    table = _asset_trend_table(
        ["Oven 1"], mappings, metrics, downtime, _filter_shift(orders, "2nd"), _filter_shift(calls, "2nd"),
        pd.DataFrame(), date(2026, 11, 1), date(2026, 11, 10)).iloc[0]

    assert table["Reactive work orders"] == 1
    assert table["Completed PM work orders"] == 1
    assert table["Maintenance calls"] == 1
    assert table["Unplanned downtime (h)"] == pytest.approx(6.0)
    assert table["Availability (%)"] == pytest.approx(80.0)
    assert table["FLD days"] == 3


def test_trend_status_respects_direction_and_tolerance():
    assert _trend_status(90.0, 85.0, 1, 0.5) == "green"
    assert _trend_status(80.0, 85.0, 1, 0.5) == "red"
    assert _trend_status(85.3, 85.0, 1, 0.5) == "yellow"
    assert _trend_status(3, 5, -1, 0) == "green"
    assert _trend_status(5, 3, -1, 0) == "red"
    assert _trend_status(None, 5, -1, 0) is None


def test_action_impact_uses_covered_days_and_stops_at_report_date():
    mappings = pd.DataFrame([{"parent_asset": "Oven 1", "fld_line_name": "FA L1", "aliases": "", "included": True}])
    metrics = pd.DataFrame({
        "line_name": ["FA L1", "FA L1", "FA L1", "FA L1"],
        "report_date": pd.to_datetime(["2026-11-01", "2026-11-02", "2026-11-10", "2026-11-20"]),
        "availability_pct": [90.0, 80.0, 70.0, 5.0],
        "unplanned_downtime_hours": [1.0, 2.0, 3.0, 100.0],
    })
    downtime = pd.DataFrame(columns=["line_name", "report_date", "duration_hours", "shift"])
    orders = pd.DataFrame({
        "wo": ["1", "2", "3"],
        "parent_asset": ["Oven 1", "Oven 1", "Oven 1"],
        "category": ["Reactive", "Reactive", "Reactive"],
        "report_date": [date(2026, 11, 2), date(2026, 11, 2), date(2026, 11, 6)],
        "time_spent_hours": [1.0, 1.0, 1.0],
        "shift": ["2nd", "2nd", "2nd"],
    })
    calls = pd.DataFrame(columns=["line_name", "area_name", "record_id", "report_date", "shift"])
    coverage = {"fiix": {date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 6), date(2026, 11, 7)},
                "ignition": set()}

    row = _action_impact_row(
        "Oven 1", date(2026, 11, 5), date(2026, 11, 12), mappings, metrics, downtime, orders, calls, coverage)

    assert row["Availability before (%)"] == pytest.approx(85.0)
    assert row["Availability after (%)"] == pytest.approx(70.0)
    assert row["Downtime/day before (h)"] == pytest.approx(1.5)
    assert row["Downtime/day after (h)"] == pytest.approx(3.0)
    assert row["Reactive WO/day before"] == pytest.approx(1.0)
    assert row["Reactive WO/day after"] == pytest.approx(0.5)
    assert row["FLD days after"] == 1


def test_missing_area_name_never_matches_asset_without_aliases():
    mappings = pd.DataFrame([
        {"fld_line_name": "cvpm", "parent_asset": "CVPM", "aliases": None, "included": True},
        {"fld_line_name": "u5", "parent_asset": "Universal5", "aliases": "U5, Ultra 5", "included": True},
    ])
    assert _area_key(None) == ""
    assert _area_key(float("nan")) == ""
    assert _mapped_area_keys(mappings, "CVPM") == set()
    assert _mapped_area_keys(mappings, "Universal5") == {"u5", "ultra5"}


def test_action_summary_matches_only_configured_parent_and_alias_records():
    mappings = pd.DataFrame([{
        "fld_line_name": "Line A", "parent_asset": "Press 1", "aliases": "A-ONE", "included": True,
    }])
    work_orders = pd.DataFrame([{
        "wo": "0001", "parent_asset": "Press 1", "task_description": "Replace sensor",
        "completion_notes": "Verified cycle", "sub_asset": "Sensor 3",
    }, {
        "wo": "0002", "parent_asset": "Other Press", "task_description": "Unrelated",
        "completion_notes": "", "sub_asset": "",
    }])
    calls = pd.DataFrame([{
        "record_id": 1, "line_name": "A-ONE", "area_name": "A-ONE", "event_description": "sensor alarm",
    }, {
        "record_id": 2, "line_name": "Unknown", "area_name": "Unknown", "event_description": "unmatched",
    }, {
        "record_id": 3, "line_name": "A-ONE", "area_name": "Other Area", "event_description": "line name only",
    }])
    downtime = pd.DataFrame([{"line_name": "Line A", "station": "Station 1"}])
    summary, matched_wos, matched_calls = _asset_activity(
        "Press 1", mappings, work_orders, calls, downtime)
    assert "1 unique work order" in summary
    assert "Verified cycle" in summary
    assert "Station 1" in summary
    assert len(matched_wos) == 1 and len(matched_calls) == 1
    assert list(matched_calls["record_id"]) == [1]
    no_match, _, _ = _asset_activity("Missing", mappings, work_orders, calls, downtime)
    assert no_match == NO_MATCH


def test_missing_reports_are_not_silently_discovered_as_activity():
    settings = {"daily_sources": {"FA": {"fld": {"directory": "", "patterns": ["*.csv"]}}}}
    from ingestion.daily_reports import scan_daily_files

    assert scan_daily_files(settings) == []


def test_inaccessible_source_folder_is_recorded_as_a_failure(tmp_path):
    settings = {
        "daily_sources": {
            "FA": {"fld": {"directory": str(tmp_path / "unavailable"), "patterns": ["*.csv"]}},
        },
    }
    engine = create_db_engine(":memory:")
    init_db(engine)

    outcomes = refresh_daily_sources(engine, settings, settle_seconds=0)

    assert len(outcomes) == 1
    assert outcomes[0]["status"] == "failed"
    assert "not accessible" in outcomes[0]["error"]


def test_fld_adjacent_tables_are_parsed_independently(tmp_path):
    path = tmp_path / "SAMPLE_ONLY_FLD_2026-11-20.xlsx"
    workbook = Workbook()
    performance = workbook.active
    performance.title = "FLD Daily Report"
    performance.append([
        "Report Date", "Line Name", "Shift", "Availability", "Planned Operating Hours",
        "Unplanned Downtime", "OEE", "Performance", "FTT", None,
        "Report Date", "Line Name", "Shift", "Station", "Downtime Category", "Duration (Hours)",
    ])
    performance.append([
        "2026-11-20", "Line A", "1st", "81%", 8, 1.1, "75%", "90%", "95%", None,
        "2026-11-20", "Line B", "2nd", "Station B", "Sample stop", 0.4,
    ])
    performance.append([
        "2026-11-20", "Line B", "2nd", "92%", 8, 0.4, "86%", "95%", "98%",
    ])
    daily = workbook.create_sheet("Daily Performance")
    daily.append(["Report Date", "Line Name", "Shift", "Availability", "Planned Operating Hours"])
    daily.append(["2026-11-20", "Line C", "3rd", "88%", 7])
    workbook.save(path)

    config = _settings()["daily_sources"]["FA"]["fld"]
    config["sheet"] = "FLD Daily Report, Daily Performance"
    config["line_names"] = ["line b", "LINE C"]
    metrics, downtime, report_day = _fld_payload(path, config)
    assert report_day == date(2026, 11, 20)
    assert [row["line_name"] for row in metrics] == ["Line B", "Line C"]
    assert len(downtime) == 1
    assert downtime[0]["line_name"] == "Line B"
    assert downtime[0]["duration_hours"] == 0.4


def test_fld_scans_recursive_availability_and_downtime_folders(tmp_path):
    availability = tmp_path / "2026" / "November" / "Availability"
    downtime = tmp_path / "2026" / "November" / "DT"
    availability.mkdir(parents=True)
    downtime.mkdir(parents=True)
    availability_report = availability / "availability.csv"
    downtime_report = downtime / "downtime.csv"
    availability_report.write_text("data", encoding="utf-8")
    downtime_report.write_text("data", encoding="utf-8")
    settings = _settings()
    settings["daily_sources"]["FA"]["fld"].update(
        directory=str(tmp_path),
        patterns=[r"**\Availability\*.csv", r"**\DT\*.csv"],
    )

    files = scan_daily_files(settings)

    assert {item[2] for item in files} == {availability_report, downtime_report}


def test_load_settings_merges_department_fld_config_with_default_sources(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "daily_sources": {
            "FA": {"fld": {
                "directory": r"G:\Maintenance\FLD",
                "line_names": ["Line A"],
            }},
        },
    }), encoding="utf-8")

    settings = load_settings(path)

    assert settings["daily_sources"]["FA"]["fld"]["directory"] == r"G:\Maintenance\FLD"
    assert settings["daily_sources"]["FA"]["fld"]["line_names"] == ["Line A"]
    assert settings["daily_sources"]["FA"]["fld"]["metrics_columns"]
    assert settings["daily_sources"]["FA"]["fiix"]["columns"]
    assert settings["daily_sources"]["SMT"]["fld"]["directory"] == ""


def test_builtin_sample_data_imports_for_both_departments():
    settings = load_settings()
    for department in ("FA", "SMT"):
        for source in ("fld", "fiix", "ignition"):
            settings["daily_sources"][department][source]["directory"] = str(
                PROJECT_ROOT / "sample-data" / department / source)
            settings["daily_sources"][department][source]["patterns"] = ["*.csv", "*/*.csv"]
        sample_lines = [
            f"Sample {department} Line 1",
            f"Sample {department} Line 2",
        ]
        settings["daily_sources"][department]["fld"]["line_names"] = sample_lines
        settings["daily_sources"][department]["ignition"]["line_names"] = sample_lines
    engine = create_db_engine(":memory:")
    init_db(engine)

    outcomes = refresh_daily_sources(engine, settings, settle_seconds=0)

    assert len(outcomes) == 8
    assert all(outcome["status"] == "success" for outcome in outcomes)
    fa_metrics, _ = load_daily_fld(engine, "FA", date(2026, 11, 20), date(2026, 11, 20))
    assert len(fa_metrics) == 2
    with engine.connect() as conn:
        identifiers = conn.execute(
            select(DailyWorkOrder.tl).where(DailyWorkOrder.department == "FA")
        ).scalars().all()
        work_order_count = conn.execute(
            select(DailyWorkOrder.wo).where(DailyWorkOrder.department == "FA")
        ).scalars().all()
        durations = conn.execute(
            select(DailyIgnitionCall.call_duration_min).where(DailyIgnitionCall.department == "FA")
        ).scalars().all()
    assert "0001" in identifiers
    assert len(work_order_count) == 3
    assert durations == [15.0]

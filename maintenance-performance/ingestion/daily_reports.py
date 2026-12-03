"""Import the configurable daily FLD, Fiix and Ignition report sources."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from openpyxl import load_workbook
from sqlalchemy import delete, select, update
from sqlalchemy.engine import Engine

from database.database import bump_data_version
from database.models import (
    DailyAction,
    DailyAssetMapping,
    DailyFLDDowntime,
    DailyFLDMetric,
    DailyIgnitionCall,
    DailyActionHistory,
    DailyManualShiftAvailability,
    DailySourceImport,
    DailyWorkOrder,
)
from utils.validation import ValidationError, to_hours

DAILY_SOURCES = ("fld", "fiix", "ignition")
DEPARTMENTS = ("FA", "SMT")
DAILY_SHIFTS = ("1st", "2nd", "3rd")
IMPORT_LOCK = threading.Lock()


def _clean(value: Any) -> str | None:
    if value is None or pd.isna(value):
        return None
    result = str(value).strip()
    return result or None


def _number(value: Any) -> float | None:
    text = _clean(value)
    if text is None:
        return None
    parsed = pd.to_numeric(text.replace(",", "").replace("%", "").strip(), errors="coerce")
    return float(parsed) if pd.notna(parsed) else None


def _nonnegative(value: Any) -> float | None:
    parsed = _number(value)
    return parsed if parsed is not None and parsed >= 0 else None


def normalize_percent(value: Any) -> float | None:
    result = _number(value)
    if result is None:
        return None
    if "%" not in str(value) and 0 <= result <= 1:
        result *= 100
    return result if 0 <= result <= 100 else None


def _datetime(value: Any) -> datetime | None:
    if value is None or pd.isna(value):
        return None
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.to_pydatetime().replace(tzinfo=None)


def _date(value: Any) -> date | None:
    parsed = _datetime(value)
    return parsed.date() if parsed else None


def report_date_from_filename(filename: str) -> date | None:
    stem = Path(filename).stem
    patterns = (
        (r"(?<!\d)(20\d{2})[-_ ]?([01]\d)[-_ ]?([0-3]\d)(?!\d)", "%Y%m%d"),
        (r"(?<!\d)([01]?\d)[-_ ]([0-3]?\d)[-_ ](20\d{2})(?!\d)", "%m-%d-%Y"),
    )
    for pattern, fmt in patterns:
        match = re.search(pattern, stem)
        if match:
            candidate = "".join(match.groups()) if fmt == "%Y%m%d" else "-".join(match.groups())
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    return None


def reporting_date(timestamp: datetime, day_start: str) -> date:
    # day_start is the cut-off on the prior calendar day (23:00 starts the 3rd shift of the next report date).
    start = datetime.strptime(day_start, "%H:%M").time()
    return timestamp.date() + timedelta(days=1) if timestamp.time() >= start else timestamp.date()


def assign_shift(timestamp: datetime, windows: dict[str, list[str]]) -> str | None:
    value = timestamp.time()
    for name in ("1st", "2nd", "3rd"):
        start, end = (datetime.strptime(part, "%H:%M").time() for part in windows[name])
        if start < end and start <= value < end:
            return name
        if start > end and (value >= start or value < end):
            return name
    return None


def _identifier(value: Any) -> str | None:
    raw = _clean(value)
    if raw is None:
        return None
    if re.fullmatch(r"\d+\.0", raw):
        return raw[:-2]
    return raw


def _fingerprint(row: dict[str, Any]) -> str:
    value = json.dumps(row, sort_keys=True, default=str, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _excel_value(cell) -> Any:
    value = cell.value
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number_format = cell.number_format or ""
        if re.fullmatch(r"0+", number_format) and float(value).is_integer():
            return f"{int(value):0{len(number_format)}d}"
        if float(value).is_integer():
            return str(int(value))
    return value


def read_sheets(path: Path, sheet_name: str | None = None) -> list[tuple[str, list[list[Any]]]]:
    suffix = path.suffix.casefold()
    if suffix == ".csv":
        try:
            frame = pd.read_csv(path, header=None, dtype=str, keep_default_na=False, encoding="utf-8-sig")
        except UnicodeDecodeError:
            frame = pd.read_csv(path, header=None, dtype=str, keep_default_na=False, encoding="cp1252")
        return [(path.name, frame.values.tolist())]
    if suffix in {".xlsx", ".xlsm"}:
        # read_only mode trusts the sheet's stored dimensions, which some exports set incorrectly (max_column=1).
        workbook = load_workbook(path, data_only=True)
        try:
            names = [name.strip() for name in sheet_name.split(",") if name.strip()] if sheet_name else workbook.sheetnames
            missing = [name for name in names if name not in workbook.sheetnames]
            if missing:
                raise ValidationError(f"Worksheet not found: {', '.join(missing)}")
            return [
                (name, [[_excel_value(cell) for cell in row] for row in workbook[name].iter_rows()])
                for name in names
            ]
        finally:
            workbook.close()
    if suffix == ".xls":
        names = pd.ExcelFile(path, engine="xlrd").sheet_names
        selected = [name.strip() for name in sheet_name.split(",") if name.strip()] if sheet_name else names
        if any(name not in names for name in selected):
            raise ValidationError(f"Worksheet not found: {sheet_name}")
        return [(name, pd.read_excel(path, sheet_name=name, header=None, dtype=str, engine="xlrd").values.tolist())
                for name in selected]
    raise ValidationError("Supported report formats are CSV, XLS and XLSX.")


def _normalized(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())


def _table_rows(
    grid: list[list[Any]],
    columns: dict[str, str],
    required: set[str],
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for header_index, header in enumerate(grid):
        header_positions: dict[str, list[int]] = {}
        for index, value in enumerate(header):
            if _clean(value):
                header_positions.setdefault(_normalized(value), []).append(index)
        candidates = {
            field: header_positions.get(_normalized(source_name), [])
            for field, source_name in columns.items()
            if source_name
        }
        candidate_indices = sorted({index for positions in candidates.values() for index in positions})
        best_score = None
        positions = {}
        for left in candidate_indices:
            for right in candidate_indices:
                if right < left:
                    continue
                current = {
                    field: next((index for index in field_positions if left <= index <= right), None)
                    for field, field_positions in candidates.items()
                }
                current = {field: index for field, index in current.items() if index is not None}
                if not required.issubset(current):
                    continue
                span = right - left
                score = (len(current), -span, -left)
                if best_score is None or score > best_score:
                    best_score, positions = score, current
        if not required.issubset(positions):
            continue
        relevant = list(positions.values())
        last_report_date = None
        for row in grid[header_index + 1:]:
            if any(
                _normalized(row[index] if index < len(row) else "") == _normalized(columns[field])
                for field, index in positions.items()
            ):
                break
            selected = {
                field: row[index] if index < len(row) else None
                for field, index in positions.items()
            }
            if not any(_clean(selected.get(field)) for field in required):
                break
            if selected.get("report_date"):
                last_report_date = selected["report_date"]
            elif last_report_date is not None:
                selected["report_date"] = last_report_date
            records.append(selected)
        if records:
            break
    return records


def _has_header(grid: list[list[Any]], columns: dict[str, str], required: set[str]) -> bool:
    for header in grid:
        normalized_header = {_normalized(value) for value in header if _clean(value)}
        mapped = {field for field, source_name in columns.items()
                  if source_name and _normalized(source_name) in normalized_header}
        if required.issubset(mapped):
            return True
    return False


def report_date_from_applied_filters(tables: list[tuple[str, list[list[Any]]]]) -> date | None:
    pattern = re.compile(r"production_date is on or after \w+, ([A-Za-z]+ \d{1,2}, \d{4})")
    for _, grid in tables:
        for row in grid[:5]:
            match = pattern.search(str(row[0] if row else ""))
            if match:
                try:
                    return datetime.strptime(match.group(1), "%B %d, %Y").date()
                except ValueError:
                    continue
    return None


def _file_date(records: list[dict[str, Any]], filename: str, tables: list[tuple[str, list[list[Any]]]]) -> date | None:
    for row in records:
        found = _date(row.get("report_date"))
        if found:
            return found
    return report_date_from_applied_filters(tables) or report_date_from_filename(filename)


def _fld_payload(path: Path, config: dict) -> tuple[list[dict], list[dict], date | None]:
    tables = read_sheets(path, config.get("sheet") or None)
    metrics: list[dict] = []
    downtime: list[dict] = []
    for _, grid in tables:
        metric_columns = config.get("metrics_columns") or {}
        metric_value_fields = {"availability", "planned_hours", "downtime_hours", "oee", "performance", "ftt"}
        has_metric_header = any(
            _has_header(grid, metric_columns, {"line_name", field}) for field in metric_value_fields
        )
        if has_metric_header:
            metrics.extend(_table_rows(grid, metric_columns, {"line_name"}))
        downtime.extend(_table_rows(
            grid, config.get("downtime_columns") or {},
            {"line_name", "duration_hours"},
        ))
    if not metrics and not downtime:
        raise ValidationError("No FLD metrics or downtime table matched the configured column names.")
    fallback_date = _file_date(metrics + downtime, path.name, tables)
    configured_lines = {
        line.strip().casefold()
        for line in config.get("line_names", [])
        if isinstance(line, str) and line.strip()
    }
    if configured_lines:
        metrics = [
            row for row in metrics
            if _clean(row.get("line_name"))
            and _clean(row["line_name"]).casefold() in configured_lines
        ]
        downtime = [
            row for row in downtime
            if _clean(row.get("line_name"))
            and _clean(row["line_name"]).casefold() in configured_lines
        ]
    if fallback_date is None:
        raise ValidationError("No reporting date found in the rows or filename; map a report-date column or use a dated filename.")

    metric_rows = []
    for row in metrics:
        report_day = _date(row.get("report_date")) or fallback_date
        line = _clean(row.get("line_name"))
        if not line:
            continue
        metric_rows.append({
            "report_date": report_day,
            "line_name": line,
            "shift": _clean(row.get("shift")),
            "availability_pct": normalize_percent(row.get("availability")),
            "planned_hours": _nonnegative(row.get("planned_hours")),
            "unplanned_downtime_hours": _nonnegative(row.get("downtime_hours")),
            "oee_pct": normalize_percent(row.get("oee")),
            "performance_pct": normalize_percent(row.get("performance")),
            "fld_ftt_pct": normalize_percent(row.get("ftt")),
        })
    downtime_rows = []
    for row in downtime:
        line = _clean(row.get("line_name"))
        if not line:
            continue
        duration = _nonnegative(row.get("duration_hours"))
        downtime_rows.append({
            "report_date": _date(row.get("report_date")) or fallback_date,
            "line_name": line,
            "shift": _clean(row.get("shift")),
            "station": _clean(row.get("station")),
            "category": _clean(row.get("category")),
            "duration_hours": duration,
        })
    return metric_rows, downtime_rows, fallback_date


def _records_from_config(grid: list[list[Any]], columns: dict[str, str], required: set[str]) -> list[dict[str, Any]]:
    return _table_rows(grid, columns, required)


def _match_key(value: Any) -> str:
    return "".join(char for char in str(value or "").casefold() if char.isalnum())


def _allowed_values(values: list[str] | None) -> set[str] | None:
    return {_match_key(value) for value in values} if values else None


def _fiix_payload(path: Path, config: dict) -> tuple[list[dict], date | None]:
    records = []
    columns = config.get("columns") or {}
    allowed_groups = _allowed_values(config.get("ff_groups"))
    sheets = read_sheets(path, config.get("sheet") or None)
    has_header = False
    for _, grid in sheets:
        has_header |= _has_header(grid, columns, {"wo"})
        for row in _records_from_config(grid, columns, {"wo"}):
            wo = _identifier(row.get("wo"))
            if not wo:
                continue
            if allowed_groups is not None and _match_key(row.get("ff_group")) not in allowed_groups:
                continue
            created = _datetime(row.get("date_created"))
            completed = _datetime(row.get("date_completed"))
            raw_hours = _clean(row.get("time_spent"))
            hours = to_hours(pd.Series([raw_hours], dtype="string")).iloc[0] if raw_hours else None
            record = {
                "wo": wo,
                "wo_type": _clean(row.get("wo_type")),
                "ff_group": _clean(row.get("ff_group")),
                "tl": _identifier(row.get("tl")),
                "parent_asset": _clean(row.get("parent_asset")),
                "sub_asset": _clean(row.get("sub_asset")),
                "task_description": _clean(row.get("task_description")),
                "completion_notes": _clean(row.get("completion_notes")),
                "technician": _clean(row.get("technician")),
                "time_spent_hours": float(hours) if pd.notna(hours) and hours >= 0 else None,
                "date_created": created,
                "date_completed": completed,
                "status": _clean(row.get("status")),
            }
            record["row_fingerprint"] = _fingerprint(record)
            identity = {key: record[key] for key in (
                "wo", "tl", "parent_asset", "sub_asset", "technician", "time_spent_hours",
                "date_created", "date_completed", "task_description",
            )}
            record["row_identity"] = (
                _fingerprint(identity) if any(value is not None for key, value in identity.items() if key != "wo")
                else record["row_fingerprint"]
            )
            records.append(record)
    if not records:
        if not has_header:
            raise ValidationError("No Fiix work-order table matched the configured columns.")
        return [], report_date_from_filename(path.name)
    dates = {record["date_completed"].date() for record in records if record["date_completed"]}
    return records, next(iter(dates)) if len(dates) == 1 else None


def _ignition_payload(path: Path, config: dict, day_start: str) -> tuple[list[dict], date | None]:
    records = []
    columns = config.get("columns") or {}
    required = {"call_time", "call_type"}
    allowed_factories = _allowed_values(config.get("focus_factories"))
    sheets = read_sheets(path, config.get("sheet") or None)
    has_header = False
    for _, grid in sheets:
        has_header |= _has_header(grid, columns, required)
        for row in _records_from_config(grid, columns, required):
            call_type = _clean(row.get("call_type"))
            if not call_type or call_type.casefold() != "maintenance":
                continue
            if allowed_factories is not None and _match_key(row.get("focus_factory")) not in allowed_factories:
                continue
            timestamp = _datetime(row.get("call_time"))
            if not timestamp:
                continue
            record = {
                "call_id": _identifier(row.get("call_id")),
                "line_name": _clean(row.get("line_name")),
                "area_name": _clean(row.get("area_name")),
                "event_description": _clean(row.get("event_description")),
                "technician": _clean(row.get("technician")),
                "call_type": call_type,
                "call_time": timestamp,
            }
            for source, target in (
                ("call_duration_seconds", "call_duration_min"),
                ("ack_duration_seconds", "ack_duration_min"),
                ("response_duration_seconds", "response_duration_min"),
                ("repair_duration_seconds", "repair_duration_min"),
            ):
                seconds = _number(row.get(source))
                record[target] = seconds / 60 if seconds is not None and seconds >= 0 else None
            record["row_fingerprint"] = _fingerprint(record)
            records.append(record)
    if not records:
        if not has_header:
            raise ValidationError("No Ignition call table matched the configured columns.")
        return [], report_date_from_filename(path.name)
    days = {reporting_date(record["call_time"], day_start) for record in records}
    report_day = next(iter(days)) if len(days) == 1 else None
    return records, report_day


def scan_daily_files(
    settings: dict,
    errors: list[tuple[str, str, str, str]] | None = None,
) -> list[tuple[str, str, Path, dict]]:
    work = []
    for department in DEPARTMENTS:
        for source in DAILY_SOURCES:
            config = (settings.get("daily_sources") or {}).get(department, {}).get(source, {})
            folder = _clean(config.get("directory"))
            if not folder:
                continue
            root = Path(folder)
            try:
                if not root.is_dir():
                    continue
                for pattern in config.get("patterns") or []:
                    work.extend(
                        (department, source, path, config)
                        for path in root.glob(pattern)
                        if path.is_file() and not path.name.startswith("~$")
                    )
            except OSError as exc:
                if errors is not None:
                    errors.append((department, source, folder, f"{type(exc).__name__}: {exc}"))
    unique = {(department, source, str(path.resolve())): (department, source, path, config)
              for department, source, path, config in work}
    return sorted(unique.values(), key=lambda item: (item[0], item[1], str(item[2]).casefold()))


def _stable_identity(path: Path, settle_seconds: float) -> tuple[str, int, datetime]:
    before = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if settle_seconds:
        time.sleep(settle_seconds)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise OSError("File changed while being read; it will be retried on the next scan.")
    with path.open("rb"):
        pass
    return digest.hexdigest(), after.st_size, datetime.fromtimestamp(after.st_mtime)


def _verify_identity(path: Path, identity: tuple[str, int, datetime]) -> None:
    current = _stable_identity(path, settle_seconds=0)
    if current != identity:
        raise OSError("File changed during import; the previous successful data was retained for retry.")


def _child_models(source: str):
    return {
        "fld": (DailyFLDMetric, DailyFLDDowntime),
        "fiix": (DailyWorkOrder,),
        "ignition": (DailyIgnitionCall,),
    }[source]


def _record_source_directory_error(
    engine: Engine,
    department: str,
    source: str,
    directory: str,
    error: str,
) -> dict[str, Any]:
    with engine.connect() as conn:
        latest = conn.execute(select(DailySourceImport.status, DailySourceImport.warnings).where(
            DailySourceImport.source == source,
            DailySourceImport.department == department,
            DailySourceImport.full_path == directory,
        ).order_by(DailySourceImport.imported_at.desc())).first()
    if latest and latest.status == "failed" and latest.warnings == error:
        return {"source": source, "department": department, "filename": Path(directory).name,
                "status": "failed", "rows": 0, "error": error}
    with engine.begin() as conn:
        conn.execute(DailySourceImport.__table__.insert().values(
            source=source,
            department=department,
            filename=Path(directory).name or directory,
            full_path=directory,
            imported_at=datetime.now(),
            status="failed",
            warnings=error,
        ))
    bump_data_version(engine)
    return {"source": source, "department": department, "filename": Path(directory).name,
            "status": "failed", "rows": 0, "error": error}


def _record_source_directory_available(engine: Engine, department: str, source: str, directory: str) -> None:
    with engine.connect() as conn:
        latest = conn.execute(select(DailySourceImport.status).where(
            DailySourceImport.source == source,
            DailySourceImport.department == department,
            DailySourceImport.full_path == directory,
        ).order_by(DailySourceImport.imported_at.desc())).first()
    if not latest or latest.status != "failed":
        return
    with engine.begin() as conn:
        conn.execute(DailySourceImport.__table__.insert().values(
            source=source,
            department=department,
            filename=Path(directory).name or directory,
            full_path=directory,
            imported_at=datetime.now(),
            status="available",
            warnings="Folder is accessible; no new report was imported during this scan.",
        ))
    bump_data_version(engine)


def _unmapped_fld_lines(engine: Engine, department: str, rows: list[dict[str, Any]]) -> list[str]:
    lines = {row["line_name"] for row in rows if row.get("line_name")}
    if not lines:
        return []
    with engine.connect() as conn:
        mapped = set(conn.execute(select(DailyAssetMapping.fld_line_name).where(
            DailyAssetMapping.department == department)).scalars())
    return sorted(lines - mapped)


def import_daily_file(
    engine: Engine,
    department: str,
    source: str,
    path: Path,
    config: dict,
    settings: dict,
    settle_seconds: float = 1.0,
) -> dict[str, Any]:
    try:
        quick_identity = _stable_identity(path, settle_seconds=0)
        with engine.connect() as conn:
            prior = conn.execute(select(DailySourceImport.import_id).where(
                DailySourceImport.source == source,
                DailySourceImport.department == department,
                DailySourceImport.full_path == str(path.resolve()),
                DailySourceImport.file_hash == quick_identity[0],
                DailySourceImport.status == "success",
            )).first()
        if prior:
            return {"source": source, "department": department, "filename": path.name, "status": "unchanged", "rows": 0}
        file_hash, file_size, modified = _stable_identity(path, settle_seconds)

        payload: dict[str, Any] = {}
        if source == "fld":
            metrics, downtime, report_day = _fld_payload(path, config)
            payload = {"metrics": metrics, "downtime": downtime}
        elif source == "fiix":
            orders, report_day = _fiix_payload(path, config)
            payload = {"orders": orders}
        elif source == "ignition":
            day_start = (settings.get("daily_reporting_day_start") or {}).get(department, "07:00")
            calls, report_day = _ignition_payload(path, config, day_start)
            payload = {"calls": calls}
        else:
            raise ValidationError(f"Unsupported daily source: {source}")
        _verify_identity(path, (file_hash, file_size, modified))

        new_lines: list[str] = []
        if source == "fld":
            new_lines = _unmapped_fld_lines(engine, department, payload["metrics"] + payload["downtime"])

        record_dates = []
        if source == "fld":
            record_dates = [row["report_date"] for row in payload["metrics"] + payload["downtime"]]
        elif source == "fiix":
            record_dates = [row["date_completed"].date() for row in payload["orders"] if row["date_completed"]]
        else:
            record_dates = [reporting_date(row["call_time"], day_start) for row in payload["calls"]]
        valid_dates = sorted(set(record_dates))
        if len(valid_dates) == 1:
            report_day = valid_dates[0]
        elif len(valid_dates) > 1:
            report_day = None
        period_start = valid_dates[0] if valid_dates else report_day
        period_end = valid_dates[-1] if valid_dates else report_day

        child_models = _child_models(source)
        with engine.begin() as conn:
            previous = conn.execute(select(DailySourceImport.import_id).where(
                DailySourceImport.source == source,
                DailySourceImport.department == department,
                DailySourceImport.full_path == str(path.resolve()),
                DailySourceImport.status == "success",
            )).scalars().all()
            for model in child_models:
                conn.execute(delete(model).where(model.import_id.in_(previous))) if previous else None

            import_id = conn.execute(DailySourceImport.__table__.insert().values(
                source=source,
                department=department,
                filename=path.name,
                full_path=str(path.resolve()),
                file_hash=file_hash,
                file_size=file_size,
                file_modified=modified,
                imported_at=datetime.now(),
                report_date=report_day,
                period_start=period_start,
                period_end=period_end,
                row_count=sum(len(rows) for rows in payload.values()),
                status="success",
                warnings=(f"New FLD line(s) need a parent asset mapping: {', '.join(new_lines)}"
                          if new_lines else None),
            )).inserted_primary_key[0]
            for model in child_models:
                rows = payload.get({DailyFLDMetric: "metrics", DailyFLDDowntime: "downtime",
                                    DailyWorkOrder: "orders", DailyIgnitionCall: "calls"}[model], [])
                if rows:
                    accepted = []
                    for row in rows:
                        if model is DailyFLDMetric or model is DailyFLDDowntime:
                            accepted.append({**row, "import_id": import_id, "department": department})
                        elif model is DailyWorkOrder:
                            existing = conn.execute(select(model.record_id).where(
                                model.department == department,
                                model.row_identity == row["row_identity"],
                            )).scalars().all()
                            if existing:
                                conn.execute(delete(model).where(model.record_id.in_(existing)))
                            accepted.append({**row, "import_id": import_id, "department": department})
                        elif model is DailyIgnitionCall and row.get("call_id"):
                            existing = conn.execute(select(model.record_id).where(
                                model.department == department,
                                model.call_id == row["call_id"],
                            )).scalars().all()
                            if existing:
                                conn.execute(delete(model).where(model.record_id.in_(existing)))
                            accepted.append({**row, "import_id": import_id, "department": department})
                        else:
                            exists = conn.execute(select(model.record_id).where(
                                model.department == department,
                                model.row_fingerprint == row["row_fingerprint"],
                            )).first()
                            if not exists:
                                accepted.append({**row, "import_id": import_id, "department": department})
                    if accepted:
                        if model is DailyWorkOrder:
                            accepted = list({row["row_identity"]: row for row in accepted}.values())
                        elif model is DailyIgnitionCall:
                            accepted = list({
                                row.get("call_id") or row["row_fingerprint"]: row for row in accepted
                            }.values())
                        conn.execute(model.__table__.insert(), accepted)
            if previous:
                conn.execute(update(DailySourceImport).where(
                    DailySourceImport.import_id.in_(previous)).values(status="superseded"))
        bump_data_version(engine)
        return {
            "source": source, "department": department, "filename": path.name, "status": "success",
            "rows": sum(len(rows) for rows in payload.values()), "new_lines": new_lines,
        }
    except Exception as exc:
        with engine.begin() as conn:
            conn.execute(DailySourceImport.__table__.insert().values(
                source=source, department=department, filename=path.name, full_path=str(path.resolve()),
                imported_at=datetime.now(), status="failed", warnings=f"{type(exc).__name__}: {exc}",
            ))
        return {"source": source, "department": department, "filename": path.name, "status": "failed",
                "rows": 0, "error": str(exc)}


def refresh_daily_sources(engine: Engine, settings: dict, settle_seconds: float = 1.0) -> list[dict[str, Any]]:
    if not IMPORT_LOCK.acquire(blocking=False):
        return []
    try:
        outcomes = []
        configured = (settings.get("daily_sources") or {})
        for department in DEPARTMENTS:
            for source in DAILY_SOURCES:
                directory = _clean(configured.get(department, {}).get(source, {}).get("directory"))
                if not directory:
                    continue
                try:
                    accessible = Path(directory).is_dir()
                except OSError as exc:
                    accessible = False
                    message = f"{type(exc).__name__}: {exc}"
                else:
                    message = f"Configured source folder is not accessible: {directory}"
                if not accessible:
                    outcomes.append(_record_source_directory_error(
                        engine, department, source, directory, message))
                else:
                    _record_source_directory_available(engine, department, source, directory)
        scan_errors: list[tuple[str, str, str, str]] = []
        work = scan_daily_files(settings, scan_errors)
        outcomes.extend(
            _record_source_directory_error(engine, department, source, directory, message)
            for department, source, directory, message in scan_errors
        )
        outcomes.extend([
            import_daily_file(engine, department, source, path, config, settings, settle_seconds)
            for department, source, path, config in work
        ])
        return outcomes
    finally:
        IMPORT_LOCK.release()


def save_manual_shift_availability(
    engine: Engine, department: str, report_day: date, rows: list[dict[str, Any]],
) -> int:
    """Save manual shift availability for one department and day; a blank value clears that shift's entry."""
    if department not in DEPARTMENTS:
        raise ValueError(f"Unknown department: {department}")
    now = datetime.now()
    saved = 0
    with engine.begin() as conn:
        for row in rows:
            shift = _clean(row.get("shift"))
            if shift not in DAILY_SHIFTS:
                raise ValueError(f"Unknown shift: {shift}")
            key = (
                DailyManualShiftAvailability.department == department,
                DailyManualShiftAvailability.report_date == report_day,
                DailyManualShiftAvailability.shift == shift,
            )
            existing = conn.execute(select(DailyManualShiftAvailability.record_id).where(*key)).scalar()
            value = row.get("availability_pct")
            if value is None or pd.isna(value):
                if existing is not None:
                    conn.execute(delete(DailyManualShiftAvailability).where(*key))
                continue
            value = float(value)
            if not 0 <= value <= 100:
                raise ValueError(f"{shift} shift availability must be between 0 and 100 (got {value:g}).")
            values = {"availability_pct": value, "comments": _clean(row.get("comments")), "updated_at": now}
            if existing is None:
                conn.execute(DailyManualShiftAvailability.__table__.insert().values(
                    department=department, report_date=report_day, shift=shift, **values))
            else:
                conn.execute(update(DailyManualShiftAvailability).where(*key).values(**values))
            saved += 1
    bump_data_version(engine)
    return saved


def save_asset_mappings(engine: Engine, department: str, rows: list[dict[str, Any]]) -> None:
    values = []
    seen = set()
    for row in rows:
        line = _clean(row.get("fld_line_name"))
        asset = _clean(row.get("parent_asset"))
        if not line and not asset:
            continue
        if not line or not asset:
            raise ValueError("Each asset mapping needs both an FLD line and a Fiix parent asset.")
        key = (department.casefold(), line.casefold(), asset.casefold())
        if key in seen:
            raise ValueError(f"Duplicate mapping for {line} → {asset}.")
        seen.add(key)
        values.append({
            "department": department,
            "fld_line_name": line,
            "parent_asset": asset,
            "aliases": _clean(row.get("aliases")),
            "included": bool(row.get("included", True)),
        })
    with engine.begin() as conn:
        conn.execute(delete(DailyAssetMapping).where(DailyAssetMapping.department == department))
        if values:
            conn.execute(DailyAssetMapping.__table__.insert(), values)
    bump_data_version(engine)


def save_daily_actions(engine: Engine, rows: list[dict[str, Any]]) -> None:
    now = datetime.now()
    with engine.begin() as conn:
        for row in rows:
            action_id = row.get("action_id")
            values = {
                "action": _clean(row.get("action")),
                "owner": _clean(row.get("owner")),
                "due_date": _date(row.get("due_date")),
                "status": _clean(row.get("status")) or "Open",
                "follow_up_notes": _clean(row.get("follow_up_notes")),
                "updated_at": now,
            }
            if action_id is None or pd.isna(action_id):
                if not any(values[key] for key in ("action", "owner", "follow_up_notes")):
                    continue
                report_day = _date(row.get("report_date"))
                parent = _clean(row.get("parent_asset"))
                department = _clean(row.get("department"))
                if report_day is None or not parent or department not in DEPARTMENTS:
                    raise ValueError("A new action needs a department, report date and parent asset.")
                new_id = conn.execute(DailyAction.__table__.insert().values(
                    department=department,
                    report_date=report_day,
                    parent_asset=parent,
                    action=values["action"],
                    owner=values["owner"],
                    due_date=values["due_date"],
                    status=values["status"],
                    follow_up_notes=values["follow_up_notes"],
                    created_at=now,
                    updated_at=now,
                )).inserted_primary_key[0]
                conn.execute(DailyActionHistory.__table__.insert().values(
                    action_id=new_id,
                    saved_at=now,
                    before_json=None,
                    after_json=json.dumps(
                        {key: value for key, value in values.items() if key != "updated_at"}, default=str),
                ))
                continue
            before = conn.execute(select(
                DailyAction.action, DailyAction.owner, DailyAction.due_date,
                DailyAction.status, DailyAction.follow_up_notes,
            ).where(DailyAction.action_id == int(action_id))).mappings().first()
            if before is None:
                continue
            conn.execute(update(DailyAction).where(DailyAction.action_id == int(action_id)).values(**values))
            before_json = {key: (value.isoformat() if hasattr(value, "isoformat") else value)
                           for key, value in before.items()
                           if key in {"action", "owner", "due_date", "status", "follow_up_notes"}}
            after_json = {key: (value.isoformat() if hasattr(value, "isoformat") else value)
                          for key, value in values.items() if key != "updated_at"}
            conn.execute(DailyActionHistory.__table__.insert().values(
                action_id=int(action_id),
                saved_at=now,
                before_json=json.dumps(before_json, default=str),
                after_json=json.dumps(after_json, default=str),
            ))
    bump_data_version(engine)



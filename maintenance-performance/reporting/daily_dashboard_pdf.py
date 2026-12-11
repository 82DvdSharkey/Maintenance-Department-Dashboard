"""Landscape PDF of the daily FA/SMT maintenance call dashboard: page 1 follows the team slide, page 2 has trends and actions."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
import hashlib
from io import BytesIO
import math
import textwrap
from zoneinfo import ZoneInfo

from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties
from matplotlib.patches import FancyBboxPatch, Rectangle
from matplotlib.textpath import TextToPath
from matplotlib.ticker import FuncFormatter, MaxNLocator
import numpy as np
import pandas as pd

PAGE_WIDTH_PT = 11 * 72
PAGE_HEIGHT_PT = 8.5 * 72
REACTIVE_COLORS = ["#e07b39", "#1ba3d6"]
# Each reactive column owns its left margin for sub-asset labels, so labels never reach the neighbouring chart.
REACTIVE_COLUMNS = [0.03, 0.27, 0.51, 0.75]
REACTIVE_AXES_LEFT_OFFSET = 0.11
REACTIVE_AXES_WIDTH = 0.11
REACTIVE_TITLE_WIDTH = 0.22
REACTIVE_SUB_ASSET_LABEL_PT = 84
MAX_SUB_ASSETS = 6
SCATTER_LABEL_PT = 110
TREND_FILLS = {"green": "#bbf7d0", "yellow": "#fef08a", "red": "#fecaca"}
TREND_ROW_LIMIT = 16
ACTION_ROW_LIMIT = 8
ONE_DECIMAL_COLUMNS = {"Availability (%)", "Unplanned downtime (h)", "Reactive labor (h)"}
TABLE_FONT_SIZE = 7.5
TABLE_PADDING_PT = 4
_TEXT_MEASURER = TextToPath()


@dataclass
class DailyDashboardPdf:
    department: str
    report_day: date
    shift: str
    parent: str
    availability: dict[str, float | None]
    target: float
    green_target: float
    status_colors: dict[str, str]
    shift_counts: pd.DataFrame
    category_colors: dict[str, str]
    lines: pd.DataFrame
    reactive: pd.DataFrame
    top_assets: list[str]
    trend_window: str = ""
    trend_table: pd.DataFrame = field(default_factory=pd.DataFrame)
    trend_colors: pd.DataFrame = field(default_factory=pd.DataFrame)
    actions: pd.DataFrame = field(default_factory=pd.DataFrame)
    notes: list[str] = field(default_factory=list)
    recurring_failures: pd.DataFrame | None = None
    process_changes: pd.DataFrame | None = None
    recurrence_thresholds: tuple[int, int] | None = None
    failure_intelligence: pd.DataFrame | None = None
    failure_unmapped: pd.DataFrame | None = None

    def fingerprint(self) -> str:
        """Stable digest of everything the PDF shows, used to detect stale cached exports."""
        digest = hashlib.sha256()
        scalars = (self.department, self.report_day, self.shift, self.parent, self.availability, self.target,
                   self.green_target, self.status_colors, self.category_colors, self.top_assets, self.trend_window,
                   self.notes, self.recurrence_thresholds)
        digest.update(repr(scalars).encode("utf-8"))
        for frame in (self.shift_counts, self.lines, self.reactive, self.trend_table, self.trend_colors,
                      self.actions):
            digest.update(frame.to_csv().encode("utf-8"))
        for frame in (self.recurring_failures, self.process_changes, self.failure_intelligence, self.failure_unmapped):
            digest.update(b"not included" if frame is None else frame.to_csv().encode("utf-8"))
        return digest.hexdigest()


def build_daily_dashboard_pdf(data: DailyDashboardPdf) -> bytes:
    output = BytesIO()
    with PdfPages(output) as pdf:
        for figure in _figures(data):
            pdf.savefig(figure)
        pdf.infodict().update({
            "Title": f"{data.department} Daily Maintenance Call Dashboard - {data.report_day:%Y-%m-%d}",
            "Author": "Maintenance Performance",
        })
    return output.getvalue()


def _figures(data: DailyDashboardPdf) -> list[Figure]:
    dashboard = Figure(figsize=(11, 8.5))
    _header(dashboard, data)
    _shift_chart(dashboard.add_axes([0.07, 0.50, 0.33, 0.23]), data)
    _performance_chart(dashboard.add_axes([0.61, 0.50, 0.27, 0.23]), data)
    for index, column in enumerate(REACTIVE_COLUMNS):
        _reactive_title(dashboard, data, index, column)
        _reactive_chart(dashboard.add_axes([column + REACTIVE_AXES_LEFT_OFFSET, 0.12, REACTIVE_AXES_WIDTH, 0.14]),
                        data, index)
    _footer(dashboard, data, show_notes=True)
    figures = [dashboard, _trend_page(data)]
    for title, table in (("Recurring Failure Summary", data.recurring_failures),
                         ("Reactive Failure Intelligence", data.failure_intelligence),
                         ("Unmapped Failure Assets", data.failure_unmapped),
                         ("Process Change & Deviation Summary", data.process_changes)):
        if table is not None:
            figures.extend(_summary_pages(data, title, table))
    return figures


def _summary_pages(data: DailyDashboardPdf, title: str, table: pd.DataFrame) -> list[Figure]:
    lines = []
    if table.empty:
        lines.append("No matching records are available.")
    for number, (_, row) in enumerate(table.iterrows(), start=1):
        lines.append(f"Record {number}")
        for column in table.columns:
            value = _cell(row[column], text=True)
            lines.extend(textwrap.wrap(f"{column}: {value}", width=115, replace_whitespace=True) or [f"{column}:"])
        lines.append("")
    pages = []
    for start in range(0, len(lines), 43):
        figure = Figure(figsize=(11, 8.5))
        figure.text(0.04, 0.94, f"{data.department} {title}", fontsize=16, fontweight="bold", va="center")
        if title == "Recurring Failure Summary":
            thresholds = (f"Alert thresholds: {data.recurrence_thresholds[0]} in 7 days / "
                          f"{data.recurrence_thresholds[1]} in 30 days. ") if data.recurrence_thresholds else ""
            note = (thresholds + "Reactive WOs only; windows include report date; undated and unmapped incidents are omitted. "
                    "Zero does not establish coverage.")
        elif title in {"Reactive Failure Intelligence", "Unmapped Failure Assets"}:
            note = ("Reactive WOs only; local rule suggestions use WO creation dates and require incident review. "
                    "WO counts are not confirmed incident counts.")
        else:
            note = "Reactive WOs only: completed in the last 30 calendar days and currently open work; suggestions require review."
        figure.text(0.04, 0.90, note, fontsize=7, color="#444b52")
        figure.text(0.04, 0.88, "Current snapshot; not filtered by shift. Suspected items are not confirmed or approved.",
                    fontsize=7, color="#444b52")
        figure.text(0.04, 0.85, "\n".join(lines[start:start + 43]), fontsize=8, va="top", linespacing=1.2)
        _footer(figure, data, show_notes=False)
        pages.append(figure)
    return pages


def _header(figure: Figure, data: DailyDashboardPdf) -> None:
    figure.text(0.04, 0.93, f"{data.department} Maintenance Call Dashboard", fontsize=18,
                fontweight="bold", va="center")
    figure.text(0.52, 0.955, "Availability by shift", fontsize=10, fontweight="bold", va="center")
    for index, (name, value) in enumerate(data.availability.items()):
        left = 0.52 + index * 0.15
        if value is None:
            color, text = "#6b7280", "Not available"
        else:
            color = (data.status_colors["red"] if value < data.target
                     else data.status_colors["yellow"] if value <= data.green_target
                     else data.status_colors["green"])
            text = f"{value:.1f}%"
        figure.add_artist(FancyBboxPatch(
            (left, 0.78), 0.14, 0.11, boxstyle="round,pad=0,rounding_size=0.008",
            transform=figure.transFigure, facecolor=color, edgecolor="none"))
        figure.text(left + 0.07, 0.865, f"{name} Shift", color="white", ha="center", va="center", fontsize=10)
        figure.text(left + 0.07, 0.815, text, color="white", ha="center", va="center",
                    fontsize=11 if value is None else 16, fontweight="bold")


def _shift_chart(axis, data: DailyDashboardPdf) -> None:
    axis.set_title("Completed work orders by shift", loc="left", fontsize=10, fontweight="bold")
    counts = data.shift_counts
    if counts.empty:
        _message(axis, "Completed-work-order shift assignment is unavailable.")
        return
    positions = np.arange(len(counts.index))
    bottom = np.zeros(len(counts.index))
    for category, color in data.category_colors.items():
        if category not in counts.columns:
            continue
        values = counts[category].to_numpy(dtype=float)
        axis.bar(positions, values, bottom=bottom, width=0.55, color=color, label=category)
        bottom = bottom + values
    axis.set_xticks(positions)
    axis.set_xticklabels([f"{name} shift" for name in counts.index])
    axis.set_ylabel("Completed work orders")
    axis.yaxis.set_major_locator(MaxNLocator(integer=True))
    axis.set_ylim(0, max(float(bottom.max()) * 1.1, 1.0))
    axis.spines[["top", "right"]].set_visible(False)
    handles, labels = axis.get_legend_handles_labels()
    axis.legend(handles[::-1], labels[::-1], loc="center left", bbox_to_anchor=(1.02, 0.5), fontsize=7,
                frameon=False)


def _performance_chart(axis, data: DailyDashboardPdf) -> None:
    axis.set_title("Availability vs unplanned downtime (parent assets)", loc="left", fontsize=10,
                   fontweight="bold")
    lines = data.lines.assign(
        availability_pct=pd.to_numeric(data.lines["availability_pct"], errors="coerce"),
        unplanned_downtime_hours=pd.to_numeric(data.lines["unplanned_downtime_hours"], errors="coerce"),
    ).dropna(subset=["availability_pct", "unplanned_downtime_hours"])
    if lines.empty:
        _message(axis, "FLD performance data is not available for this date and shift.")
        return
    availability = lines["availability_pct"]
    groups = [
        (f"High concern (<{data.target:g}%)", availability < data.target, data.status_colors["red"]),
        (f"Watch ({data.target:g}%–{data.green_target:g}%)", availability.between(data.target, data.green_target),
         data.status_colors["yellow"]),
        (f"Stable (>{data.green_target:g}%)", availability > data.green_target, data.status_colors["green"]),
    ]
    x_low = max(0, math.floor((availability.min() - 5) / 10) * 10)
    x_high = max(100, availability.max() + 2)
    x_middle = (x_low + x_high) / 2
    for label, mask, color in groups:
        subset = lines[mask]
        if subset.empty:
            continue
        axis.scatter(subset["availability_pct"], subset["unplanned_downtime_hours"], s=70, color=color,
                     label=label, zorder=3)
        for row in subset.itertuples():
            right_side = row.availability_pct > x_middle
            axis.annotate(_fit(_label(row.parent_asset), SCATTER_LABEL_PT, 7), (row.availability_pct,
                          row.unplanned_downtime_hours), xytext=(-5 if right_side else 5, 4),
                          textcoords="offset points", fontsize=7, ha="right" if right_side else "left")
    axis.set_xlim(x_low, x_high)
    axis.set_ylim(0, max(float(lines["unplanned_downtime_hours"].max()) * 1.35, 1.0))
    axis.xaxis.set_major_formatter(FuncFormatter(lambda value, _position: f"{value:g}%"))
    axis.set_xlabel("Availability")
    axis.set_ylabel("Unplanned downtime (hr)")
    axis.grid(True, color="#e5e8eb", linewidth=0.6)
    axis.set_axisbelow(True)
    axis.spines[["top", "right"]].set_visible(False)
    axis.legend(loc="center left", bbox_to_anchor=(1.02, 0.5), fontsize=6.5, frameon=False)


def _reactive_chart(axis, data: DailyDashboardPdf, index: int) -> None:
    if index >= len(data.top_assets):
        _message(axis, "No reactive parent asset for this period.")
        return
    asset = data.top_assets[index]
    rows = data.reactive[data.reactive["parent_asset"] == asset]
    counts = (rows.assign(sub_asset=rows["sub_asset"].fillna("Unspecified").astype(str))
              .groupby("sub_asset")["wo"].nunique().sort_values().tail(MAX_SUB_ASSETS))
    if counts.empty:
        _message(axis, "No reactive work orders for this asset.")
        return
    positions = np.arange(len(counts))
    bars = axis.barh(positions, counts.to_numpy(dtype=float), height=0.6,
                     color=REACTIVE_COLORS[index % len(REACTIVE_COLORS)])
    axis.bar_label(bars, padding=-14, color="white", fontsize=8)
    axis.set_yticks(positions)
    axis.set_yticklabels([_fit(_label(name), REACTIVE_SUB_ASSET_LABEL_PT, 7.5) for name in counts.index],
                         fontsize=7.5)
    axis.set_xlim(0, float(counts.max()) * 1.15)
    axis.xaxis.set_major_locator(MaxNLocator(integer=True))
    axis.xaxis.set_label_position("top")
    axis.xaxis.tick_top()
    axis.set_xlabel("Reactive WO Count", fontsize=8, fontweight="bold")
    axis.spines[["bottom", "right"]].set_visible(False)


def _reactive_title(figure: Figure, data: DailyDashboardPdf, index: int, column: float) -> None:
    """Title sits above the axes row in its own column, wrapped so it cannot spill into the next column."""
    if index >= len(data.top_assets):
        return
    width_pt = REACTIVE_TITLE_WIDTH * PAGE_WIDTH_PT
    lines = _wrap(f"#{index + 1} Reactive Parent Asset", width_pt, 9.5, bold=True)
    lines += _wrap(_label(data.top_assets[index]), width_pt, 9.5, bold=True, max_lines=2)
    figure.text(column, 0.33, "\n".join(lines), fontsize=9.5, fontweight="bold", va="bottom", ha="left",
                linespacing=1.25)


def _message(axis, text: str) -> None:
    axis.text(0.5, 0.5, text, ha="center", va="center", transform=axis.transAxes, fontsize=9, color="#4b545c")
    axis.set_xticks([])
    axis.set_yticks([])
    axis.spines[:].set_visible(False)


def _footer(figure: Figure, data: DailyDashboardPdf, show_notes: bool) -> None:
    generated = datetime.now(ZoneInfo("America/Detroit"))
    figure.text(0.04, 0.06,
                f"Report date: {data.report_day:%A, %B %d, %Y}  ·  Shift: {data.shift}  ·  "
                f"Parent asset: {data.parent}  ·  Generated {generated:%Y-%m-%d %H:%M %Z}",
                fontsize=8, color="#444b52", va="bottom")
    if show_notes and data.notes:
        figure.text(0.04, 0.015, "\n".join(_wrap("  ·  ".join(data.notes), 0.92 * PAGE_WIDTH_PT, 6.5)),
                    fontsize=6.5, color="#4b545c", va="bottom", linespacing=1.2)


def _trend_page(data: DailyDashboardPdf) -> Figure:
    figure = Figure(figsize=(11, 8.5))
    figure.text(0.04, 0.93, f"{data.department} Trends and Action Items", fontsize=18, fontweight="bold",
                va="center")
    figure.text(0.04, 0.895, data.trend_window, fontsize=9, color="#444b52", va="center")
    trend_drawn = _draw_table(figure, (0.04, 0.82, 0.92, 0.36), *_trend_cells(data),
                              widths=[0.2] + [0.8 / max(len(data.trend_table.columns) - 1, 1)]
                              * max(len(data.trend_table.columns) - 1, 0)) if not data.trend_table.empty else None
    trend_total = len(data.trend_table)
    figure.text(0.04, 0.85, f"Four-week trends by parent asset{_showing(trend_total, trend_drawn)}",
                fontsize=11, fontweight="bold", va="center")
    if trend_drawn is None:
        _message_text(figure, (0.04, 0.82, 0.92, 0.36), "No parent assets are mapped for trend analysis.")
    action_drawn = _draw_table(figure, (0.04, 0.37, 0.92, 0.25), *_action_cells(data),
                               widths=[0.14, 0.32, 0.13, 0.10, 0.10, 0.21]) if not data.actions.empty else None
    action_total = len(data.actions)
    figure.text(0.04, 0.40, f"Action items for this report date{_showing(action_total, action_drawn)}",
                fontsize=11, fontweight="bold", va="center")
    if action_drawn is None:
        _message_text(figure, (0.04, 0.37, 0.92, 0.25), "No action items are recorded for this report date.")
    _footer(figure, data, show_notes=False)
    return figure


def _showing(total: int, drawn: int | None) -> str:
    shown = total if drawn is None else drawn
    return f" (showing {shown} of {total})" if shown < total else ""


def _message_text(figure: Figure, box: tuple[float, float, float, float], text: str) -> None:
    left, top, width, height = box
    figure.text(left + width / 2, top - height / 2, text, ha="center", va="center", fontsize=9, color="#4b545c")


def _trend_cells(data: DailyDashboardPdf) -> tuple[list[str], list[list[str]], list[list[str]]]:
    table = data.trend_table.head(TREND_ROW_LIMIT)
    columns = list(table.columns)
    rows, fills = [], []
    for position, (_, row) in enumerate(table.iterrows()):
        rows.append([_cell(row[column], 1 if column in ONE_DECIMAL_COLUMNS else None) for column in columns])
        fills.append(["white" if column == columns[0] or column not in data.trend_colors.columns
                      else TREND_FILLS.get(data.trend_colors.iloc[position][column], "white")
                      for column in columns])
    return columns, rows, fills


def _action_cells(data: DailyDashboardPdf) -> tuple[list[str], list[list[str]], list[list[str]]]:
    actions = data.actions.head(ACTION_ROW_LIMIT)
    columns = ["Parent asset", "Action", "Owner", "Due", "Status", "Follow-up notes"]
    fields = ["parent_asset", "action", "owner", "due_date", "status", "follow_up_notes"]
    rows = [[_cell(row.get(name), text=True) for name in fields] for _, row in actions.iterrows()]
    return columns, rows, [["white"] * len(columns) for _ in rows]


def _draw_table(figure: Figure, box: tuple[float, float, float, float], columns: list[str], rows: list[list[str]],
                fills: list[list[str]], widths: list[float]) -> int:
    """Draw a bordered table with wrapped text inside a figure-fraction box; returns the body rows that fit."""
    left, top, width, height = box
    page_w, page_h = figure.get_figwidth() * 72, figure.get_figheight() * 72
    x0, y_top = left * page_w, top * page_h
    available = height * page_h
    col_widths = [share * width * page_w for share in widths]

    def wrapped(cells: list[str], bold: bool) -> list[list[str]]:
        return [_wrap(cell, col_width - 2 * TABLE_PADDING_PT, TABLE_FONT_SIZE, bold=bold)
                for cell, col_width in zip(cells, col_widths)]

    line_pt = TABLE_FONT_SIZE * 1.35
    header = wrapped(columns, bold=True)
    header_h = max(len(lines) for lines in header) * line_pt + 2 * TABLE_PADDING_PT
    placed, used = [], header_h
    for row, fill in zip(rows, fills):
        cells = wrapped(row, bold=False)
        row_h = max(len(lines) for lines in cells) * line_pt + 2 * TABLE_PADDING_PT
        if used + row_h > available:
            break
        placed.append((cells, fill, row_h))
        used += row_h

    def draw_row(cells, fill, row_h, y, bold):
        x = x0
        for lines, col_width, colour in zip(cells, col_widths, fill):
            figure.add_artist(Rectangle((x / page_w, (y - row_h) / page_h), col_width / page_w, row_h / page_h,
                                        transform=figure.transFigure, facecolor=colour, edgecolor="#d1d5db",
                                        linewidth=0.6))
            figure.text((x + TABLE_PADDING_PT) / page_w, (y - TABLE_PADDING_PT) / page_h, "\n".join(lines),
                        fontsize=TABLE_FONT_SIZE, fontweight="bold" if bold else "normal", va="top", ha="left",
                        linespacing=1.35)
            x += col_width

    y = y_top
    draw_row(header, ["#f3f4f6"] * len(columns), header_h, y, bold=True)
    y -= header_h
    for cells, fill, row_h in placed:
        draw_row(cells, fill, row_h, y, bold=False)
        y -= row_h
    return len(placed)


def _cell(value, decimals: int | None = None, text: bool = False) -> str:
    """Format one table value; missing values show as a dash rather than zero."""
    if value is None or pd.isna(value):
        return "–"
    if isinstance(value, (datetime, date)):
        return f"{value:%Y-%m-%d}"
    if text:
        return textwrap.shorten(str(value), width=160, placeholder="…")
    if decimals is not None:
        return f"{float(value):.{decimals}f}"
    return str(int(value)) if isinstance(value, (int, float, np.integer, np.floating)) else str(value)


def _text_width(text: str, size: float, bold: bool = False) -> float:
    """Rendered width in points, measured with matplotlib's own font metrics."""
    prop = FontProperties(size=size, weight="bold" if bold else "normal")
    width, _height, _descent = _TEXT_MEASURER.get_text_width_height_descent(text, prop, ismath=False)
    return width


def _fit(text: str, width_pt: float, size: float, bold: bool = False) -> str:
    """Single line trimmed with an ellipsis so it never exceeds the measured width."""
    if _text_width(text, size, bold) <= width_pt:
        return text
    cut = len(text)
    while cut > 1 and _text_width(text[:cut].rstrip() + "…", size, bold) > width_pt:
        cut -= 1
    return text[:cut].rstrip() + "…"


def _wrap(text: str, width_pt: float, size: float, bold: bool = False, max_lines: int | None = None) -> list[str]:
    """Greedy word wrap to a measured width; a single over-long word is split by character."""
    lines = _wrap_all(text, width_pt, size, bold)
    if max_lines is not None and len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = _fit(lines[-1] + "…", width_pt, size, bold)
    return lines


def _wrap_all(text: str, width_pt: float, size: float, bold: bool) -> list[str]:
    lines: list[str] = []
    for paragraph in str(text).splitlines() or [""]:
        current = ""
        for word in paragraph.split():
            candidate = f"{current} {word}".strip()
            if not current or _text_width(candidate, size, bold) <= width_pt:
                current = candidate
                continue
            lines.append(current)
            current = word
        while current and _text_width(current, size, bold) > width_pt and len(current) > 1:
            cut = len(current) - 1
            while cut > 1 and _text_width(current[:cut], size, bold) > width_pt:
                cut -= 1
            lines.append(current[:cut])
            current = current[cut:]
        lines.append(current)
    return lines



def _label(value) -> str:
    """Escape dollar signs so matplotlib does not parse them as math text."""
    return str(value).replace("$", r"\$")

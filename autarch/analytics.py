"""Build the offline usage, worker activity, and business report for Discord."""
from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import clock
import worker

METRICS_DIR = Path(__file__).resolve().parent.parent / "ventures" / "example-venture" / "metrics"
TMP_DIR = worker.STATE / "tmp"
POOLS = ("Codex", "Claude", "Gemini", "OpenRouter")
COLORS = dict(zip(POOLS, ("#1D4ED8", "#7E22CE", "#047857", "#B45309")))
WEEKLY_KEYS = {"Codex": "codex_weekly", "Claude": "claude_7d", "Gemini": "gemini_used"}


def _eastern(utc):
    zone = clock.EASTERN
    if zone is None:
        start = clock._sunday(utc.year, 3, 2, 7)
        end = clock._sunday(utc.year, 11, 1, 6)
        zone = clock.EDT if start <= utc < end else clock.EST
    return utc.astimezone(zone)


def _timestamp(value):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc)
        if value.endswith(" UTC"):
            value = value[:-4] + "+00:00"
        dt = datetime.fromisoformat(value)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (AttributeError, ValueError, OverflowError, OSError):
        return None


def _number(value):
    try:
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _pct(value):
    num = _number(value)
    return f"{num:g}%" if num is not None else "unknown"


def _reset(value):
    dt = _timestamp(value)
    return clock.fmt_local(dt, date=True) if dt is not None else "unknown"


def _object(raw):
    try:
        row = json.loads(raw)
        return row if isinstance(row, dict) else {}
    except ValueError:
        return {}


def _weekly_series(days, now, codex):
    series = {pool: [] for pool in WEEKLY_KEYS}
    try:
        raw = worker.USAGE_HISTORY.read_text(encoding="utf-8")
    except FileNotFoundError:
        return series
    for line in raw.splitlines():
        row = _object(line)
        at = _timestamp(row.get("at"))
        if at is None or at > now:
            continue
        local = _eastern(at)
        if local.date() not in days:
            continue
        x = days.index(local.date()) + (local.hour * 3600 + local.minute * 60 + local.second) / 86400
        for pool, key in WEEKLY_KEYS.items():
            if row.get("source") not in (None, pool.lower()):
                continue  # don't plot another pool's carried-forward reading as a new sample
            value = row.get(key)
            # A legacy row didn't record the window. Only use it if the cached reading identifies it.
            if pool == "Codex" and key not in row and codex.get("window") == "7-day":
                if at == _timestamp(codex.get("at")):
                    value = row.get("codex_used")
            value = _number(value)
            if value is not None and value >= 0:
                series[pool].append((at, x, value))
    return {pool: [(x, value) for _, x, value in sorted(rows)] for pool, rows in series.items()}


def _worker_counts(days, now):
    counts = {day: dict.fromkeys(POOLS, 0) for day in days}
    for path in worker.WORKER_RUNS.glob("*.json"):
        try:
            row = _object(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        at = _timestamp(row.get("started"))
        pool = str(row.get("pool", "")).lower()
        name = next((p for p in POOLS if p.lower() == pool), None)
        if at is not None and at <= now and name:
            day = _eastern(at).date()
            if day in counts:
                counts[day][name] += 1
    return counts


def _business():
    latest = max((p for p in METRICS_DIR.glob("*.json")
                  if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", p.name)), default=None)
    if latest is None:
        return ["Business: no metrics snapshot"]
    data = _object(latest.read_text(encoding="utf-8"))
    ga4 = (data.get("ga4") or {}).get("last_7_days") or {}
    funnel = (data.get("funnel") or {}).get("last_7_days") or {}
    sales = (data.get("gumroad") or {}).get("all_time") or {}
    # The funnel lanes include free landing pages. Only count actual product paths
    # and don't count a path twice when it also appears in the GA4 top pages.
    pages = {row["path"]: row["page_views"] for row in ga4.get("top_pages", [])
             if "/packs/" in row.get("path", "") and row.get("page_views") is not None}
    for group in (funnel.get("page_groups") or {}).values():
        for row in group.get("by_page", []):
            if "/packs/" in row.get("page_path", "") and row.get("page_views") is not None:
                pages[row["page_path"]] = row["page_views"]
    views = sum(pages.values()) if ga4.get("status") == "ok" or funnel.get("status") == "ok" else "unknown"
    clicks = ((funnel.get("events") or {}).get("begin_checkout") or {}).get("count")
    if clicks is None:
        clicks = ((ga4.get("conversions") or {}).get("event_counts") or {}).get("begin_checkout", "unknown")
    cents = _number(sales.get("gross_usd_cents"))
    gross = f"${cents / 100:.2f} gross" if cents is not None else "gross unknown"
    visitors = ga4.get("total_users", "unknown")
    visitor_label = "visitor" if visitors == 1 else "visitors"
    return [
        f"Business ({latest.stem}, 7 days): {visitors} {visitor_label}, "
        f"{views} tracked product page views, {clicks} checkout clicks",
        f"Gumroad (all time): {sales.get('sales_count', 'unknown')} sales, {gross}",
    ]


def _steps(series, counts):
    max_pct = max((v for rows in series.values() for _, v in rows), default=100)
    pct_step = 25 * max(1, math.ceil(max_pct / 100))
    max_runs = max(v for row in counts.values() for v in row.values())
    run_step = max(1, math.ceil(max_runs / 4))
    return pct_step, run_step


def _draw_pillow(out, days, series, counts, subtitle, pct_step, run_step):
    from PIL import Image, ImageDraw, ImageFont

    bg, paper, ink, muted, grid = "#F1F5F9", "#FFFFFF", "#0F172A", "#475569", "#CBD5E1"
    image = Image.new("RGB", (780, 790), bg)
    draw = ImageDraw.Draw(image)

    def font(size, bold=False):
        filename = "segoeuib.ttf" if bold else "segoeui.ttf"
        try:
            return ImageFont.truetype(str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / filename), size)
        except OSError:
            return ImageFont.load_default(size=size)

    def text(x, y, label, face, color=ink, anchor="lm"):
        draw.text((x, y), label, font=face, fill=color, anchor=anchor)

    small, panel, title = font(19), font(25, True), font(32, True)
    text(28, 36, "Autarch model analytics", title)
    text(28, 73, subtitle, small, muted)
    left, right = 96, 741
    slot = (right - left) / 7

    def axes(box_top, top, bottom, heading, step, percent):
        draw.rounded_rectangle((22, box_top, 758, bottom + 47), 16, fill=paper)
        text(43, box_top + 30, heading, panel)
        for level in range(5):
            y = bottom - level * (bottom - top) / 4
            draw.line((left, y, right, y), fill=grid, width=1 if level else 2)
            text(left - 12, y, f"{level * step}{'%' if percent else ''}", small, muted, "rm")
        for i, day in enumerate(days):
            text(left + (i + .5) * slot, bottom + 22, day.strftime("%m/%d"), small, muted, "mm")

    axes(101, 205, 377, "Weekly allowance used", pct_step, True)
    axes(442, 546, 709, "Worker starts recorded per day", run_step, False)

    def legend(top, pools, lines=False):
        for i, pool in enumerate(pools):
            x = 44 + i * 171
            if lines:
                draw.line((x, top, x + 20, top), fill=COLORS[pool], width=4)
                draw.ellipse((x + 7, top - 4, x + 15, top + 4), fill=COLORS[pool])
            else:
                draw.rectangle((x, top - 8, x + 17, top + 8), fill=COLORS[pool])
            text(x + 27, top, pool, small)

    legend(168, list(WEEKLY_KEYS), True)
    legend(509, POOLS)
    for pool, rows in series.items():
        points = [(left + x * slot, 377 - value * 172 / (4 * pct_step)) for x, value in rows]
        if len(points) > 1:
            draw.line(points, fill=COLORS[pool], width=4)
        for x, y in points:
            draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill=COLORS[pool])
    if not any(series.values()):
        text((left + right) / 2, 282, "No weekly readings recorded yet", small, muted, "mm")

    width = 17
    for i, day in enumerate(days):
        for j, pool in enumerate(POOLS):
            value = counts[day][pool]
            if value:
                x = left + (i + .5) * slot + (j - 2) * width
                height = max(1, value * 163 / (4 * run_step))
                draw.rectangle((x + 1, 709 - height, x + width - 2, 708), fill=COLORS[pool])
    if not any(v for day in counts.values() for v in day.values()):
        text((left + right) / 2, 622, "No pool-tagged worker starts recorded yet", small, muted, "mm")
    text(28, 772, "Dates are Eastern time. No historical runs were backfilled.", small, muted)
    image.save(out, "PNG")


def _draw_matplotlib(out, days, series, counts, subtitle, pct_step, run_step):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    fig = Figure(figsize=(7.8, 7.9), dpi=100, facecolor="#F1F5F9")
    FigureCanvasAgg(fig)
    weekly, runs = fig.subplots(2, 1)
    fig.subplots_adjust(left=.13, right=.96, top=.79, bottom=.10, hspace=.61)
    fig.text(.04, .95, "Autarch model analytics", fontsize=23, weight="bold")
    fig.text(.04, .905, subtitle, fontsize=13)
    for ax, title, step, suffix in (
        (weekly, "Weekly allowance used", pct_step, "%"),
        (runs, "Worker starts recorded per day", run_step, ""),
    ):
        ax.set_title(title, loc="left", y=1.17, fontsize=17, weight="bold")
        ax.set(xlim=(0, 7), ylim=(0, 4.05 * step))
        ax.set_xticks([i + .5 for i in range(7)], [d.strftime("%m/%d") for d in days], fontsize=12)
        ax.set_yticks([i * step for i in range(5)], [f"{i * step}{suffix}" for i in range(5)], fontsize=12)
        ax.set_axisbelow(True)
        ax.grid(axis="y", color="#CBD5E1")
        for spine in ax.spines.values():
            spine.set_visible(False)
    for pool, rows in series.items():
        xs, ys = zip(*rows) if rows else ([], [])
        weekly.plot(xs, ys, label=pool, color=COLORS[pool], linewidth=2, marker="o", markersize=4)
    for j, pool in enumerate(POOLS):
        runs.bar([i + .5 + (j - 1.5) * .18 for i in range(7)], [counts[d][pool] for d in days],
                 width=.16, color=COLORS[pool], label=pool)
    for ax, n, empty, caption in (
        (weekly, 3, not any(series.values()), "No weekly readings recorded yet"),
        (runs, 4, not any(v for day in counts.values() for v in day.values()),
         "No pool-tagged worker starts recorded yet"),
    ):
        ax.legend(loc="lower left", bbox_to_anchor=(0, 1), ncols=n, frameon=False, fontsize=12)
        if empty:
            ax.text(.5, .5, caption, ha="center", va="center", transform=ax.transAxes, fontsize=13)
    fig.text(.04, .035, "Dates are Eastern time. No historical runs were backfilled.", fontsize=12)
    fig.savefig(out, format="png")


def build_report() -> tuple[str, Path]:
    """Return a short summary and a PNG in the scratch directory. Caller deletes it."""
    now = datetime.now(timezone.utc)
    today = _eastern(now).date()
    days = [today - timedelta(days=i) for i in range(6, -1, -1)]
    stamp = clock.fmt_local(now, date=True)
    usage = worker.read_usage()
    c, x, g, o = (usage.get(p.lower()) or {} for p in ("Claude", "Codex", "Gemini", "OpenRouter"))
    gemini_left = _number(g.get("left_percent"))
    gemini_used = 100 - gemini_left if gemini_left is not None else None
    codex_weekly = x.get("weekly_used_percent", x.get("used_percent") if x.get("window") == "7-day" else None)
    codex_reset = x.get("weekly_resets", x.get("resets") if x.get("window") == "7-day" else None)
    codex_extra = ""
    if x.get("window") and x["window"] != "7-day":
        codex_extra = f" | {x['window']} {_pct(x.get('used_percent'))} used, resets {_reset(x.get('resets'))}"
    spend = _number(o.get("spend"))
    spend_label = f"${spend:.2f}" if spend is not None else ("not recorded" if o else "$0.00 recorded")
    openrouter = f"{spend_label} spent" if spend is not None else f"spend {spend_label}"
    limited_until = _timestamp(o.get("limited_until"))
    status = " | blocked" if worker.OR_BLOCK.exists() else ""
    if limited_until is not None and limited_until > now:
        status += f" | rate limit resets {_reset(o['limited_until'])}"
    counts = _worker_counts(days, now)
    runs = ", ".join(f"{p} {counts[today][p]}/{sum(d[p] for d in counts.values())}" for p in POOLS)
    lines = [
        f"Autarch analytics | {stamp}",
        f"Claude 5h: {_pct(c.get('five_hour'))} used, resets {_reset(c.get('five_hour_resets'))}",
        f"Claude 7d: {_pct(c.get('seven_day'))} used, resets {_reset(c.get('seven_day_resets'))}",
        f"Codex weekly: {_pct(codex_weekly)} used, resets {_reset(codex_reset)}{codex_extra}",
        f"Gemini weekly: {_pct(gemini_used)} used, resets {_reset(g.get('resets'))}",
        f"OpenRouter free: {openrouter}, no weekly allowance{status}",
        "Claude, Codex and Gemini: subscription, $0 extra",
        f"Recorded worker starts (today/7d): {runs}",
        *_business(),
    ]
    series = _weekly_series(days, now, x)
    subtitle = f"Through {stamp}  |  OpenRouter: {spend_label}"
    steps = _steps(series, counts)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    out = TMP_DIR / f"analytics-{uuid4().hex}.png"
    try:
        try:
            import matplotlib  # noqa: F401
        except ImportError:
            draw = _draw_pillow
        else:
            draw = _draw_matplotlib
        draw(out, days, series, counts, subtitle, *steps)
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    return "\n".join(lines), out

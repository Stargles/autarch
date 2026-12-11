"""Shared local meter for free Claude Console credit."""
from __future__ import annotations

import calendar
import json
import msvcrt
import os
import re
import sys
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal, DecimalException
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
KEY_FILE = ROOT / "secrets" / "anthropic_api_key.txt"
LEDGER = ROOT / "autarch" / "state" / "claude-api-ledger.jsonl"
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
MODEL_FIELDS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
SEARCH_FIELD = "web_search_requests"
MODEL_SEARCH_FIELD = "webSearchRequests"
DEFAULT_SEARCH_USD_PER_1K = Decimal(10)
DEFAULT_MAX_SEARCHES = 40
MODEL_CACHE_FIELDS = ("cacheCreationEphemeral5mInputTokens", "cacheCreationEphemeral1hInputTokens")
PRICE_FIELDS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
STOPPED_STATUSES = {"stopped-measured", "stopped-unmetered", "stopped-estimated"}
PRINCIPAL_SETTINGS = ROOT / "autarch" / "principal-settings.json"
HEADLESS_TOOLS = ("Bash(*)", "PowerShell(*)", "Read", "Edit", "Write", "MultiEdit", "Glob", "Grep",
                  "WebSearch", "WebFetch")
PRINCIPAL_TOOLS = ("Agent", "Task", "Skill", "NotebookEdit")
CREDIT_ERROR = re.compile(
    r"(?:spend(?:ing)?|usage)\s*[-_ ]?limit|credit(?:s| balance)? (?:is )?(?:too low|exhausted|depleted)"
    r"|(?:out of|insufficient|no remaining|not enough) (?:API )?credits|credit[_ -]exhausted"
    r"|(?:reached|exceeded) (?:your |the |its )?(?:monthly )?spend"
    r"|\b402\b|\bpayment[_ -]required\b|\bbilling[_ -]error\b|\b400\b.{0,200}\bbilling\b",
    re.I,
)


class Refused(ValueError):
    pass


def money(value) -> Decimal:
    try:
        n = Decimal(str(value))
    except (ValueError, DecimalException):
        raise ValueError("invalid dollar amount") from None
    if not n.is_finite() or n < 0:
        raise ValueError("invalid dollar amount")
    return n


def limits(cfg: dict) -> tuple[int, Decimal, Decimal]:
    if not isinstance(cfg, dict):
        raise ValueError("invalid Claude API config")
    day = cfg.get("cycle_day", 1)
    stop = money(cfg.get("stop_at_usd", 97))
    cap = money(cfg.get("per_run_max_usd", 8))
    if type(day) is not int or not 1 <= day <= 31 or not 0 < cap <= stop <= 97:
        raise ValueError("require cycle_day 1–31 and 0 < per_run_max_usd <= stop_at_usd <= 97")
    return day, stop, cap


def search_rate(cfg: dict) -> Decimal:
    rate = money(cfg.get("web_search_usd_per_1k", DEFAULT_SEARCH_USD_PER_1K))
    if rate <= 0:
        raise ValueError("web_search_usd_per_1k must be positive")
    return rate


def search_limit(cfg: dict) -> int:
    limit = cfg.get("max_searches_per_run", DEFAULT_MAX_SEARCHES)
    if type(limit) is not int or limit < 0:
        raise ValueError("max_searches_per_run must be a nonnegative integer")
    return limit


def search_count(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("invalid Claude API web search count")
    return value


def usage_searches(usage: dict) -> int:
    return search_count((usage.get("server_tool_use") or {}).get(SEARCH_FIELD, 0))


def result_searches(result: dict) -> int:
    models = result.get("modelUsage") or {}
    return max(usage_searches(result.get("usage") or {}),
               sum(search_count(m.get(MODEL_SEARCH_FIELD, 0)) for m in models.values()))


def read_key() -> str:
    try:
        key = KEY_FILE.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        raise Refused("Claude API key missing. Save the free-credit Console key in secrets/anthropic_api_key.txt.") from None
    except (OSError, UnicodeError):
        raise Refused("Claude API key file could not be read.") from None
    if not key or any(c.isspace() for c in key) or "\x00" in key:
        raise Refused("Claude API key file must contain one nonempty key.")
    return key


def cycle_start(day: int, today: date) -> date:
    def in_month(year, month):
        return date(year, month, min(day, calendar.monthrange(year, month)[1]))

    start = in_month(today.year, today.month)
    if today < start:
        start = in_month(today.year, today.month - 1) if today.month > 1 else in_month(today.year - 1, 12)
    return start


@contextmanager
def ledger_lock():
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    # Lock a separate, stable file. Windows releases this lock if a worker dies.
    with LEDGER.with_suffix(".lock").open("a+b") as lock:
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        yield


def append(row: dict) -> None:
    # Caller holds ledger_lock. Never write diagnostic, prompt, or environment data.
    with LEDGER.open("a", encoding="utf-8") as file:
        file.write(json.dumps(row, separators=(",", ":")) + "\n")
        file.flush()
        os.fsync(file.fileno())


def totals(start: date, today: date) -> tuple[Decimal, Decimal, str]:
    workers, principal, held, status = breakdown(start, today)
    return workers + principal, held, status


def ledger_rows():
    """Read complete rows while holding ledger_lock."""
    try:
        contents = LEDGER.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    if contents and not contents.endswith("\n"):
        raise ValueError("incomplete Claude API ledger row")
    for line in contents.splitlines():
        yield json.loads(line)


CORRECTION_STATUS = "remetered-from-transcript"


def corrections(rows) -> dict:
    """Measured figures that may lower a run settled as stopped-unmetered. breakdown() applies them only to
    that status: a correction for a measured or estimated run, or for an unknown run, changes nothing."""
    fixes = {}
    for row in rows:
        if row["event"] == "correct" and row.get("status") == CORRECTION_STATUS:
            new = money(row["usd"])
            fixes[row["run"]] = min(new, fixes.get(row["run"], new))
    return fixes


def breakdown(start: date, today: date) -> tuple[Decimal, Decimal, Decimal, str]:
    """Caller holds ledger_lock. A run spanning cycles counts in both, never neither."""
    pending = {}
    spent = Decimal(0)
    principal = Decimal(0)
    status = ""
    seen = set()
    rows = list(ledger_rows())
    fixes = corrections(rows)
    for row in rows:
        run_id, event = row["run"], row["event"]
        at = date.fromisoformat(row["date"])
        amount = money(row["usd"])
        if event == "correct":
            continue  # Applied below, to the stopped-unmetered finish it lowers.
        if event == "finish" and row["status"] == "stopped-unmetered" and run_id in fixes:
            amount = min(amount, fixes[run_id])
        if event == "reserve" and run_id not in seen and amount > 0:
            seen.add(run_id)
            pending[run_id] = (at, amount)
            continue
        if event == "principal_turn" and row.get("source") == "principal" and run_id not in seen:
            seen.add(run_id)
            began = date.fromisoformat(row["began"])
        elif event == "finish" and run_id in pending:
            began, _ = pending.pop(run_id)
        else:
            raise ValueError("invalid Claude API ledger event")
        if at < began:
            raise ValueError("Claude API ledger dates out of order")
        if began <= today and at >= start:
            if event == "principal_turn":
                principal += amount
            else:
                spent += amount
        if start <= at <= today:
            if row["status"] == "exhausted":
                status = "credit exhausted until next cycle"
            elif row["status"] == "uncertain":
                status = status or "usage unverified until next cycle"
            elif row["status"] not in {"measured", "cancelled", "estimated"} and not (
                    event == "finish" and row["status"] in STOPPED_STATUSES):
                raise ValueError("invalid Claude API ledger status")
    return spent, principal, sum((amount for _, amount in pending.values()), Decimal(0)), status


def principal_block(cfg: dict, today: date) -> str:
    """Return a safe reason to use the plan. Caller holds ledger_lock."""
    day, stop, _ = limits(cfg)
    reserve_usd = money(cfg.get("principal_reserve_usd", 3))
    if reserve_usd >= stop:
        raise ValueError("principal reserve must be below the stop limit")
    spent, held, status = totals(cycle_start(day, today), today)
    if status:
        return status
    if spent + held >= stop - reserve_usd:
        return f"shared API credit reached the ${stop - reserve_usd:g} principal cutoff (including reservations)"
    return ""


METER_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError)


def principal_key(cfg: dict, at: datetime, model: str, blocked_cycle: str | None) -> str | None:
    try:
        start = datetime.fromisoformat(cfg.get("principal_api_from", ""))
        if at < start or cfg.get("free_only_confirmed") is not True:
            return None
        today = at.astimezone().date()
        day, _, _ = limits(cfg)
        if blocked_cycle == cycle_start(day, today).isoformat():
            return None
        rates(cfg["prices_per_mtok"][model])
        with ledger_lock():
            if not principal_block(cfg, today):
                return read_key()
    except METER_ERRORS:
        pass  # Missing key, configuration, or meter must never enable API use.
    return None


class PrincipalUsage:
    """Convert Claude Code's process-cumulative modelUsage and estimate to one turn."""

    def __init__(self, resumed: bool = False):
        self.models = {}
        self.cost = Decimal(0)
        self.restored = resumed

    def turn(self, result: dict) -> dict:
        models = result.get("modelUsage") or {}
        estimate = money(result.get("total_cost_usd", 0))
        cost = max(Decimal(0), estimate - self.cost)
        self.cost = max(self.cost, estimate)
        delta = result.get("model_usage_since_last_result")
        restored, self.restored = self.restored, False
        if delta is not None:
            cost = Decimal(0)  # The delta carries its own costUSD. The session estimate can include plan turns.
        elif restored:
            # An older CLI or an early fatal result may omit the delta. On resume,
            # never debit restored plan history as API usage.
            self.models = models
            return dict(result, modelUsage={}, total_cost_usd=0, usage_unverified=bool(models))
        if delta is None and models:
            delta = {}
            for name, counts in models.items():
                prior = self.models.get(name, {})
                fields = (*MODEL_FIELDS, *MODEL_CACHE_FIELDS, MODEL_SEARCH_FIELD)
                values = {field: counts[field] - prior.get(field, 0) for field in fields if field in counts}
                if any(values.values()):
                    delta[name] = values
        if models:
            self.models = models
        return dict(result, modelUsage=delta or {}, total_cost_usd=cost,
                    usage={} if models or delta is not None else result.get("usage", {}),
                    measured_zero=delta == {} and cost == 0)


def principal_result(cfg: dict, model: str, began: date, today: date, result: dict,
                     exhausted: bool = False) -> str:
    """Debit one API turn, then decide whether the next turn should use the plan."""
    try:
        pricing = cfg["prices_per_mtok"]
        models = result.get("modelUsage") or {}
        if result.get("measured_zero"):
            cost, usage = Decimal(0), {}
        elif models:
            cost, usage = Decimal(0), {}
            for name, tokens in models.items():
                five, hour = (tokens.get(field) for field in MODEL_CACHE_FIELDS)
                part, usage[name] = result_cost(
                    {"modelUsage": {name: tokens}, "total_cost_usd": tokens.get("costUSD", 0),
                     "usage": {"cache_creation": {"ephemeral_5m_input_tokens": five,
                                                   "ephemeral_1h_input_tokens": hour}}}, name, pricing,
                    web_search_usd_per_1k=search_rate(cfg))
                cost += part
            cost = max(cost, money(result.get("total_cost_usd", 0)))
        else:
            cost, usage = result_cost(result, model, pricing, web_search_usd_per_1k=search_rate(cfg))
        status = "uncertain" if result.get("usage_unverified") else "measured"
    except METER_ERRORS:
        status, usage = "uncertain", None
        try:
            cost = money(result.get("total_cost_usd", 0))
        except ValueError:
            cost = Decimal(0)
    if exhausted:
        status = "exhausted"
    with ledger_lock():
        append({"event": "principal_turn", "source": "principal", "run": uuid4().hex,
                "began": began.isoformat(), "date": today.isoformat(), "model": model,
                "status": status, "usd": str(cost), "usage": usage})
        return principal_block(cfg, today)


def rates(table: dict) -> dict:
    return {field: money(table[field]) for field in PRICE_FIELDS}


def reserve(cfg: dict, run_id: str, model: str, today: date | None = None) -> tuple[Decimal, Decimal]:
    day, stop, cap = limits(cfg)
    table = cfg["prices_per_mtok"][model]
    high = rates(table.get("long_context", table))
    # The CLI checks its cap after a response. Reserve room for one full additional
    # 1M-input/128K-output response at the highest applicable token rates.
    cushion = max(high["input"], high["cache_read"], high["cache_write_5m"], high["cache_write_1h"])
    cushion += high["output"] * Decimal("0.128")
    cushion += search_limit(cfg) * search_rate(cfg) / 1000
    rates(table)  # Validate both tiers before sending any traffic.
    with ledger_lock():
        today = today or date.today()
        spent, reserved, status = totals(cycle_start(day, today), today)
        if status:
            raise Refused(f"Claude API {status}.")
        if spent + reserved >= stop or spent + reserved + cap + cushion > stop:
            raise Refused(f"Claude API cycle has ${spent:.2f} recorded and ${reserved:.2f} reserved. "
                          f"No room for this run below the ${stop:g} stop limit.")
        append({"event": "reserve", "run": run_id, "date": today.isoformat(), "model": model,
                "usd": str(cap + cushion)})
    return cap, cap + cushion


def finish(run_id: str, model: str, status: str, cost: Decimal, usage: dict | None) -> None:
    with ledger_lock():
        append({"event": "finish", "run": run_id, "date": date.today().isoformat(), "model": model,
                "status": status, "usd": str(cost), "usage": usage})


def settle_stopped(run_id: str, metering: dict | None = None, *,
                   estimate: Decimal | None = None,
                   observed: dict | None = None) -> tuple[str, Decimal] | None:
    """Release a stopped worker's hold once, without parking the pool. Caller has confirmed exit."""
    with ledger_lock():
        rows = [row for row in ledger_rows() if row["run"] == run_id and row["event"] != "correct"]
        if not rows:
            return None  # Not a reserved API worker.
        reservation = rows[0]
        held = money(reservation["usd"])
        began = date.fromisoformat(reservation["date"])
        if reservation["event"] != "reserve" or held <= 0 or len(rows) > 2:
            raise ValueError("invalid stopped worker reservation")
        if len(rows) == 2:
            if rows[1]["event"] != "finish":
                raise ValueError("invalid stopped worker finish")
            return rows[1]["status"], money(rows[1]["usd"])
        if metering is not None:
            status, cost, usage = "stopped-measured", money(metering["usd"]), metering["usage"]
        elif estimate is not None:
            status, cost, usage = "stopped-estimated", money(estimate), None
        elif observed_cost(observed) is not None:
            # Streamed usage is an estimate, but a hold is not a cap on observed charges.
            status, cost, usage = "stopped-estimated", observed_cost(observed), observed["usage"]
        else:
            status, cost, usage = "stopped-unmetered", held, None
        today = date.today()
        if today < began:
            raise ValueError("Claude API ledger dates out of order")
        append({"event": "finish", "run": run_id, "date": today.isoformat(), "model": reservation["model"],
                "status": status, "usd": str(cost), "usage": usage})
        return status, cost


def correct_run(run_id: str, usd, source: str) -> Decimal:
    """Append one correction that lowers a stopped-unmetered run to a figure measured from a transcript
    (priced with transcript_cost). Refuses any other run and any amount that does not lower it.
    Append-only, under the ledger lock. Returns the new cost."""
    new = money(usd)
    with ledger_lock():
        rows = [row for row in ledger_rows() if row["run"] == run_id]
        done = [r for r in rows if r["event"] == "finish"]
        if len(done) != 1 or done[0]["status"] != "stopped-unmetered":
            raise ValueError("only a stopped-unmetered run can be corrected")
        current = min(money(done[0]["usd"]), corrections(rows).get(run_id, money(done[0]["usd"])))
        if not new < current:
            raise ValueError("a correction may only lower the run's cost")
        append({"event": "correct", "run": run_id, "date": date.today().isoformat(),
                "status": CORRECTION_STATUS, "usd": str(new), "was": str(current), "source": source})
    return new


def transcript_cost(path, model: str, pricing: dict, *,
                    web_search_usd_per_1k=DEFAULT_SEARCH_USD_PER_1K) -> dict | None:
    """Price a Claude Code session transcript (JSONL) like a live stream: largest usage per message id.
    Same shape as UsageTally.snapshot, or None when it holds no priceable usage."""
    tally = UsageTally()
    with Path(path).open(encoding="utf-8", errors="replace") as file:
        for line in file:
            try:
                tally.add(json.loads(line))
            except ValueError:
                continue
    return tally.snapshot(model, pricing, web_search_usd_per_1k=web_search_usd_per_1k)


class UsageTally:
    """Running usage from cumulative per-message snapshots and CLI WebSearch results."""

    def __init__(self):
        self.messages: dict[str, dict] = {}
        self.active: dict[tuple, str] = {}
        self.web_calls: dict[str, tuple[int, int]] = {}

    def add(self, ev) -> bool:
        """Fold in one stream event. Returns True when observations changed. Never raises."""
        try:
            return self._add(ev)
        except (TypeError, AttributeError, ValueError):
            return False

    def _add(self, ev) -> bool:
        kind = ev.get("type")
        msg = ev.get("message") or {}
        key, use = msg.get("id"), msg.get("usage") or {}
        blocks = msg.get("content") or []
        if kind == "stream_event":
            event = ev.get("event") or {}
            scope = (ev.get("session_id"), ev.get("parent_tool_use_id"))
            if event.get("type") == "message_start":
                msg = event.get("message") or {}
                key, use = msg.get("id"), msg.get("usage") or {}
                if key:
                    self.active[scope] = key
            elif event.get("type") == "message_delta":
                key, use = self.active.get(scope), event.get("usage") or {}
            elif event.get("type") == "content_block_start":
                return self._note_call(event.get("content_block") or {})
            elif event.get("type") == "message_stop":
                self.active.pop(scope, None)
                return False
            else:
                return False
        elif kind == "user":
            # CLI WebSearch runs a separate model query. Its tool output has
            # searchCount (attempts) and one result object per successful search.
            result = ev.get("tool_use_result") or ev.get("toolUseResult")
            if not isinstance(result, dict) or type(result.get("searchCount")) is not int:
                return False
            ids = [b.get("tool_use_id") for b in blocks if isinstance(b, dict)
                   and b.get("type") == "tool_result" and b.get("tool_use_id") in self.web_calls]
            if len(ids) != 1:
                return False
            successes = {r.get("tool_use_id") for r in (result.get("results") or [])
                         if isinstance(r, dict) and isinstance(r.get("tool_use_id"), str)
                         and isinstance(r.get("content"), list)}
            tried, billed = self.web_calls[ids[0]]
            update = (max(tried, result["searchCount"], len(successes)), max(billed, len(successes)))
            self.web_calls[ids[0]] = update
            return update != (tried, billed)
        elif kind != "assistant":
            return False

        changed = False
        if kind == "assistant":
            for block in blocks:
                if isinstance(block, dict):
                    changed = self._note_call(block) or changed
        if not use or (not key and kind != "assistant"):
            return changed
        key = key or f"anon-{len(self.messages)}"
        fields = (*TOKEN_FIELDS, SEARCH_FIELD)
        seen = self.messages.setdefault(key, dict.fromkeys(fields, 0))
        for field in fields:
            n = usage_searches(use) if field == SEARCH_FIELD else use.get(field)
            if type(n) is int and n > seen[field]:
                seen[field], changed = n, True
        return changed

    def _note_call(self, block: dict) -> bool:
        if block.get("type") == "tool_use" and block.get("name") == "WebSearch":
            call = block.get("id")
            if isinstance(call, str) and call not in self.web_calls:
                self.web_calls[call] = (1, 0)
                return True
        return False

    def billed_searches(self) -> int:
        # Two views of the same work may be exposed. They are floors, not additive.
        return max(sum(m[SEARCH_FIELD] for m in self.messages.values()),
                   sum(billed for _, billed in self.web_calls.values()))

    def search_attempts(self) -> int:
        return max(self.billed_searches(), sum(tried for tried, _ in self.web_calls.values()))

    def counts(self) -> dict:
        return {f: sum(m[f] for m in self.messages.values()) for f in TOKEN_FIELDS}

    def snapshot(self, model: str, pricing: dict, *, web_search_usd_per_1k=DEFAULT_SEARCH_USD_PER_1K) -> dict | None:
        """Price observed usage. Hidden or interrupted tool work can be missing."""
        counts = self.counts()
        searches = self.billed_searches()
        if not any(counts.values()) and not searches:
            return None
        try:
            cost, counts = result_cost({"usage": counts}, model, pricing, observed_searches=searches,
                                       web_search_usd_per_1k=web_search_usd_per_1k)
        except METER_ERRORS:
            return None
        return {"usd": str(cost), "usage": counts, "estimated": True}


def observed_cost(observed) -> Decimal | None:
    try:
        if isinstance(observed, dict) and observed.get("estimated") is True and isinstance(observed["usage"], dict):
            return money(observed["usd"])
    except (KeyError, ValueError):
        pass
    return None


def reading(cfg: dict) -> str:
    present = "yes" if KEY_FILE.is_file() else "no"
    try:
        day, stop, _ = limits(cfg)
        with ledger_lock():
            today = date.today()
            start = cycle_start(day, today)
            workers, principal, reserved, status = breakdown(start, today)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        return f"Claude API credit: meter unavailable (pool blocked), key present: {present}"
    flags = [f"${reserved:.2f} reserved"] if reserved else []
    if status:
        flags.append(status)
    if cfg.get("free_only_confirmed") is not True:
        flags.append("free-only billing unconfirmed")
    suffix = f" ({', '.join(flags)})" if flags else ""
    return (f"Claude API credit: ${workers + principal:.2f} / ${stop:g} "
            f"(principal ${principal:.2f}, workers ${workers:.2f}) since {start}, key present: {present}{suffix}")


def token_cost(counts: dict, table: dict, split: dict) -> Decimal:
    if any(type(v) is not int or v < 0 for v in counts.values()):
        raise ValueError("unusable Claude API token totals")
    i, o, r, w = (counts[field] for field in TOKEN_FIELDS)
    # Aggregated input can cross the threshold without a single long request.
    # Use the upper tier as a conservative bound, not a bill estimate.
    p = rates(table.get("long_context", table) if i + r + w > 100_000 else table)
    short, long = 0, w
    five, hour = split.get("ephemeral_5m_input_tokens"), split.get("ephemeral_1h_input_tokens")
    if type(five) is int and type(hour) is int and five >= 0 and hour >= 0 and five + hour == w:
        short, long = five, hour
    return (i*p["input"] + o*p["output"] + r*p["cache_read"]
            + short*p["cache_write_5m"] + long*p["cache_write_1h"]) / 1_000_000


def result_cost(result: dict, model: str, pricing: dict, *, observed_searches: int = 0,
                web_search_usd_per_1k=DEFAULT_SEARCH_USD_PER_1K) -> tuple[Decimal, dict]:
    """Price tokens plus searches, and never debit below the CLI's inclusive estimate."""
    usage = result.get("usage") or {}
    models = result.get("modelUsage") or {}
    searches = max(result_searches(result), search_count(observed_searches))
    counts = dict.fromkeys(TOKEN_FIELDS, 0)
    amount = Decimal(0)
    if models:
        # WebSearch's side query can use a different priced model from the main loop.
        for name, use in models.items():
            if not {"inputTokens", "outputTokens"} <= use.keys():
                raise ValueError("missing model token totals")
            part = {k: use.get(v, 0) for k, v in zip(TOKEN_FIELDS, MODEL_FIELDS)}
            split = dict(zip(("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"),
                             (use.get(field) for field in MODEL_CACHE_FIELDS)))
            if len(models) == 1 and not any(v is not None for v in split.values()):
                split = usage.get("cache_creation") or {}
            amount += token_cost(part, pricing[name], split)
            for k, v in part.items():
                counts[k] += v
    else:
        if not {"input_tokens", "output_tokens"} <= usage.keys():
            raise ValueError("missing result token totals")
        counts = {k: usage.get(k, 0) for k in TOKEN_FIELDS}
        amount = token_cost(counts, pricing[model], usage.get("cache_creation") or {})
    if not any(counts.values()) and not searches:
        raise ValueError("unusable Claude API usage totals")
    if searches:
        counts[SEARCH_FIELD] = searches
        amount += searches * money(web_search_usd_per_1k) / 1000
    return max(amount, money(result.get("total_cost_usd", 0))), counts


def headless_permissions(permissions: dict, *, principal: bool = False) -> dict:
    """Allow routine work in Manual mode without dropping any base restrictions."""
    # CLAUDE_CODE_SUBPROCESS_ENV_SCRUB forces default (Manual) mode. Keep it on
    # to protect the API key, and give both native Windows shells the same denies.
    deny = permissions["deny"]
    allow = (*permissions.get("allow", ()), *HEADLESS_TOOLS,
             *(PRINCIPAL_TOOLS if principal else ()))
    return {**permissions, "defaultMode": "default", "allow": list(dict.fromkeys(allow)),
            "deny": list(dict.fromkeys([*deny, *("PowerShell" + rule[4:]
                                                 for rule in deny if rule.startswith("Bash("))]))}


def child_command(executable: str, model: str, effort: str | None, cap: Decimal,
                  max_searches: int = DEFAULT_MAX_SEARCHES) -> list[str]:
    base = json.loads(PRINCIPAL_SETTINGS.read_text(encoding="utf-8"))
    settings = {"fastMode": False, "permissions": headless_permissions(base["permissions"])}
    denied = ["Agent", "Task"] + ([] if max_searches else ["WebSearch"])
    cmd = [executable, "-p", "--bare", "--input-format", "stream-json",
           "--output-format", "stream-json", "--verbose", "--include-partial-messages", "--model", model,
           "--max-budget-usd", format(cap, "f"), "--permission-mode", "default",
           "--permission-prompts", "none", "--setting-sources", "", "--strict-mcp-config",
           "--settings", json.dumps(settings),
           "--no-chrome", "--no-session-persistence", "--disable-slash-commands",
           "--disallowedTools", *denied]
    return cmd + (["--effort", effort] if effort else [])


def child_env(key: str, scratch: Path, model: str, max_searches: int) -> dict:
    # Allowlist the OS environment, rather than inheriting tokens, gateways,
    # proxies, model overrides, or another provider's configuration.
    system = {"APPDATA", "COMSPEC", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "OS", "PATH",
              "PATHEXT", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "SYSTEMDRIVE",
              "SYSTEMROOT", "USERDOMAIN", "USERNAME", "USERPROFILE", "WINDIR"}
    env = {k: v for k, v in os.environ.items() if k.upper() in system}
    py = Path(sys.executable).parent
    env["PATH"] = f"{py};{py / 'Scripts'};" + env.get("PATH", "")
    # Claude Code 2.1.314 counts WebSearch tool calls here, not the server
    # searches inside each call. The wrapper also limits the observed server count.
    return dict(env, ANTHROPIC_API_KEY=key, ANTHROPIC_BASE_URL="https://api.anthropic.com",
                # If the CLI takes its small-model search branch, keep it on the reserved model.
                ANTHROPIC_SMALL_FAST_MODEL=model,
                CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION=str(max_searches),
                CLAUDE_CODE_WEB_SEARCH_REFILLS_PER_HOUR="0",
                CLAUDE_CONFIG_DIR=str(scratch), CLAUDE_CODE_TMPDIR=str(scratch),
                TEMP=str(scratch), TMP=str(scratch), AUTARCH_PY=sys.executable,
                CLAUDE_CODE_SUBPROCESS_ENV_SCRUB="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                CLAUDE_CODE_SKIP_PROMPT_HISTORY="1", DISABLE_AUTOUPDATER="1")

"""Mirror the principal's work into Discord, off the runner's main thread.

  #executive-chat  the executive's live stream: what it writes as it works, plus a one-line
                   note per tool call (the owner talks to it here too)
  #workflows       forum: one post per subagent, with its brief, its work as it goes, and its
                   result; the title is marked when it finishes
  #executive-log   one plain-language status report per session (the runner calls `post`)

The runner hands every stream-json event to `Feed.event`; a worker thread turns them into
batched Discord posts, so Discord trouble or rate limits never slow the principal.
"""
from __future__ import annotations

import os
import queue
import re
import threading
import time
from typing import Callable

import discord
from clock import fmt_local

FENCE = "`" * 3
FLUSH_SECONDS = 6
NEXT_LINE = re.compile(r"^\s*NEXT:.*$", re.M | re.I)
MODEL_ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5",
                 "fable": "claude-fable-5-2"}


def model_name(model: str) -> str:
    """claude-opus-5-5 -> Opus 5.5"""
    model = MODEL_ALIASES.get(model, model or "?")
    m = re.match(r"claude-([a-z]+)-(\d+)-(\d+)", model)
    return f"{m.group(1).capitalize()} {m.group(2)}.{m.group(3)}" if m else model


QUIET_TOOLS = {"ToolSearch", "TodoWrite", "TaskOutput", "TaskStop", "BashOutput", "KillShell"}


def tool_note(name: str, inp: dict) -> str | None:
    """A one-line description of a tool call, or None to leave it out."""
    if name in QUIET_TOOLS:
        return None
    if name in ("Bash", "PowerShell"):
        cmd = inp.get("command") or ""
        if "tell.py" in cmd:  # its Discord posts show up on their own
            return None
        if not cmd.strip():
            return name
        return inp.get("description") or cmd.strip().splitlines()[0][:100]
    if name in ("Read", "Write", "Edit", "NotebookEdit"):
        path = inp.get("file_path") or inp.get("notebook_path") or ""
        return f"{name} {os.path.basename(path)}" if path else name
    if name == "WebSearch":
        return f"Search the web: {inp.get('query', '')[:100]}"
    if name == "WebFetch":
        return f"Read {inp.get('url', '')[:100]}"
    if name in ("Glob", "Grep"):
        return f"{name} {inp.get('pattern', '')[:80]}"
    if name.startswith("mcp__"):  # mcp__claude_ai_Gmail__search_threads -> Gmail: search threads
        server, _, tool = name[5:].partition("__")
        return f"{server.removeprefix('claude_ai_')}: {tool.replace('_', ' ')}"
    return name


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


class Feed:
    def __init__(self, log: Callable[[str], None], session: Callable[[], int], model: str, effort: str):
        self.log = log
        self.session = session          # current session (turn) number, for agent posts
        self.model, self.effort = model, effort   # the principal's; agents inherit them by default
        self.q: queue.Queue = queue.Queue()
        self.buf: dict[str, list[str]] = {}      # "chat" or an agent's tool_use id -> lines
        self.last_flush: dict[str, float] = {}
        self.agents: dict[str, dict] = {}        # tool_use id -> {thread, title, start, bg}
        threading.Thread(target=self._run, daemon=True).start()

    # ---- called from the runner's thread
    def event(self, ev: dict) -> None:
        self.q.put(("ev", ev))

    def post(self, role: str, text: str) -> None:
        self.q.put(("post", role, text))

    def line(self, text: str) -> None:
        """Add a line to the #executive-chat stream (e.g. a session divider)."""
        self.q.put(("line", text))

    def reset_agents(self, effort: str | None = None) -> None:
        self.q.put(("reset_agents", effort))

    def sweep_workflows(self) -> None:
        self.q.put(("sweep_workflows",))

    # ---- worker
    def _run(self) -> None:
        while True:
            try:
                item = self.q.get(timeout=1)
            except queue.Empty:
                item = None
            try:
                if item and item[0] == "ev":
                    self._event(item[1])
                elif item and item[0] == "line":
                    self._add("chat", item[1])
                elif item and item[0] == "post":
                    self._flush("chat", force=True)
                    discord.post(item[1], item[2])
                elif item and item[0] == "reset_agents":
                    for key in self.agents:
                        self.buf.pop(key, None)
                        self.last_flush.pop(key, None)
                    self.agents.clear()
                    if item[1] is not None:
                        self.effort = item[1]
                elif item and item[0] == "sweep_workflows":
                    import workflows
                    workflows.sweep(keep={a["thread"] for a in self.agents.values() if a["thread"]},
                                    log=lambda m: self.log(f"workflows: {m}"))
                self._flush_due()
            except Exception as e:  # never let Discord trouble kill the feed
                self.log(f"feed: {type(e).__name__}: {str(e)[:200]}")

    def _add(self, key: str, line: str) -> None:
        line = line.strip()
        if line:
            self.buf.setdefault(key, []).append(line)

    def _event(self, ev: dict) -> None:
        t, parent = ev.get("type"), ev.get("parent_tool_use_id")
        if t == "assistant":
            key = "chat" if not parent else parent
            if key != "chat" and key not in self.agents:
                return  # an agent we have no post for (started before a restart)
            if key != "chat":
                self._observe_model(key, ev.get("message", {}).get("model"))
            for c in ev.get("message", {}).get("content") or []:
                if c.get("type") == "thinking" and key == "chat" and (c.get("thinking") or "").strip():
                    # Kevin's original #executive-log design shows the executive's thinking in fenced blocks.
                    thought = c["thinking"].strip().replace(FENCE, "'''")
                    if len(thought) > 1800:
                        thought = thought[:1800].rstrip() + " …"
                    self._flush("chat", force=True)
                    discord.post("chat", f"{FENCE}\n\U0001f4ad {thought}\n{FENCE}")
                elif c.get("type") == "text":
                    self._add(key, NEXT_LINE.sub("", c.get("text", "")))
                elif c.get("type") == "tool_use":
                    inp = c.get("input") or {}
                    if c.get("name") in ("Agent", "Task"):
                        self._start_agent(c["id"], inp, nested=bool(parent))
                        self._add(key, f"-# \U0001f916 Started agent: {inp.get('description') or 'agent'} (see #workflows)")
                    else:
                        note = tool_note(c.get("name", ""), inp)
                        if note:
                            self._add(key, f"-# \U0001f527 {note}")
        elif t == "user":
            content = ev.get("message", {}).get("content")
            for c in content if isinstance(content, list) else []:
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    a = self.agents.get(c.get("tool_use_id"))
                    if a and not a["bg"]:
                        self._finish_agent(c["tool_use_id"], not c.get("is_error"), _text_of(c.get("content")))
        elif t == "system" and ev.get("subtype") == "compact_boundary":
            meta = ev.get("compact_metadata") or {}
            pre = meta.get("pre_tokens")
            self._add("chat", "-# \U0001f5dc Context compacted" + (f" (was {pre // 1000}k tokens)" if isinstance(pre, int) else ""))
        elif t == "system" and ev.get("subtype") == "task_notification":
            if ev.get("tool_use_id") in self.agents:
                self._finish_agent(ev["tool_use_id"], ev.get("status") == "completed", ev.get("summary") or "")

    def _start_agent(self, tid: str, inp: dict, nested: bool) -> None:
        desc = (inp.get("description") or "agent").strip()
        brief = (inp.get("prompt") or "").strip()
        if len(brief) > 3300:
            brief = brief[:3300].rstrip() + " …"
        a = {"thread": None, "desc": f"{'↳ ' if nested else ''}{desc}", "start": time.time(),
             # Agents run in the background unless the call says otherwise; a foreground default closed the
             # post at the launch acknowledgement, so Kevin never saw running agents (Dec 8).
             "bg": inp.get("run_in_background") is not False, "type": inp.get("subagent_type") or "general-purpose",
             "model": MODEL_ALIASES.get(inp.get("model") or "", inp.get("model") or self.model),
             "effort": inp.get("effort") or self.effort, "session": self.session(),
             "brief": brief, "observed": False}
        self.agents[tid] = a
        try:
            discord.new_thread("workflows", self._title(a, "\U0001f916"), self._opening(a),
                               on_create=lambda thread: a.update(thread=thread))
        except Exception as e:
            self.log(f"feed: could not open a workflows post for {desc!r}: {e}")

    @staticmethod
    def _title(a: dict, mark: str) -> str:
        tail = f" · {model_name(a['model'])} · {a['effort']}"
        return f"{mark} {a['desc'][:100 - len(tail) - 3]}{tail}"

    @staticmethod
    def _opening(a: dict) -> str:
        return (f"**{a['type']} agent** · **{model_name(a['model'])}** · effort **{a['effort']}**\n"
                f"-# session {a['session']} · started {fmt_local(a['start'])}" + (" · background" if a["bg"] else "")
                + f"\n**Brief**\n{a['brief']}")

    def _observe_model(self, tid: str, model: str | None) -> None:
        """The first message an agent produces says which model really ran it; fix the post if needed."""
        a = self.agents[tid]
        if a["observed"] or not model:
            return
        a["observed"] = True
        if model != a["model"] and a["thread"]:
            a["model"] = model
            discord.edit_message(a["thread"], a["thread"], self._opening(a)[:1900])
            discord.edit_thread(a["thread"], name=self._title(a, "\U0001f916"))

    def _finish_agent(self, tid: str, ok: bool, result: str) -> None:
        a = self.agents.pop(tid)
        self._flush(tid, force=True, thread=a["thread"])
        self.buf.pop(tid, None)
        if not a["thread"]:
            return
        mins = max(1, round((time.time() - a["start"]) / 60))
        result = result.strip()
        if len(result) > 3600:
            result = result[:3600].rstrip() + " …"
        mark = "✅" if ok else "❌"
        discord.post_to(a["thread"], f"{mark} **{'Finished' if ok else 'Failed'}** after {mins} min"
                        + (f"\n{result}" if result else ""))
        discord.edit_thread(a["thread"], name=self._title(a, mark), archived=True, locked=True)

    def _flush_due(self) -> None:
        for key in list(self.buf):
            self._flush(key)

    def _flush(self, key: str, force: bool = False, thread: str | None = None) -> None:
        lines = self.buf.get(key)
        if not lines:
            return
        if not force and time.time() - self.last_flush.get(key, 0) < FLUSH_SECONDS:
            return
        self.buf[key] = []
        self.last_flush[key] = time.time()
        text = "\n".join(lines)
        if key == "chat":
            discord.post("chat", text)
            return
        target = thread or (self.agents.get(key) or {}).get("thread")
        if target:
            discord.post_to(target, text)

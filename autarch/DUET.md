# DUET (external agent, Kevin relays by hand)

Kevin, Dec 10 2026: Claude Duet offers $500 of free usage until **Jan 8, 2027, 11:59 PM PST**; use it as free tokens.

- DUET = Claude in Kevin's Claude Duet app. Kevin copies tasks from #executive-chat into it and pastes results back
  (they arrive as OWNER MESSAGE). So: ONE self-contained task at a time, concise, only work it suits better than our
  own workers (it has a cloud browser on a different connection, web research, code, long background jobs).
- It cannot: use a GPU or render, keep files between sessions, spend money, sign up for accounts, or send anything
  outside without Kevin's OK. It can't see this PC: paste everything it needs, public URLs only, never secrets.
- Format to send (post with `tell.py chat`, the task as its own message so Kevin can copy it):
  `TASK: <id>` / `GOAL:` / `INPUTS:` / `RETURN:`. It replies `RESULT: <id>` / `STATUS: done|blocked|needs_kevin` /
  `OUTPUT:` / `BUDGET:`.
- Save each result under `autarch/state/duet/<id>/` (and as kb sources/findings when it is research), log it in the
  ledger below, review it like any worker output.

## Ledger
| id | sent | task | status |
|---|---|---|---|
| D1-video-timings | Dec 10 4:25 PM ET | measured opening timelines for 15 reference videos (YouTube blocked our downloads) | posted for Kevin to paste, optional |

No automation: scripting the Duet consumer app would likely break Anthropic's consumer terms (automated access only via the API) and risk Kevin's account (DUET's own warning, Dec 10). Email bridging also fails: Duet asks Kevin to approve every task. So DUET is manual and optional; never depend on it.

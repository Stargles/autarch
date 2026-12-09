# Lessons carried over from Autarch v1 (Aug–Nov 2026)

Condensed from the Claude-supervisor era (Aug–Oct) and the Codex control-v2 era (Oct 30 – Nov 21).
The full record is on a private git branch (not part of this public copy).

## What failed, and why

- **Process ate the budget.** Control-v2 ran ~236 sessions of ~2 minutes each. Most output
  was receipts, hash-bound evidence, "qualification decisions", and three-session reviews of
  those decisions. Commercial result: $0, no customer contact, no new product shipped after
  the two KDP books. Don't rebuild that machinery.
- **Workers couldn't act.** They were read-only with three fixed web GETs and one job-board
  API. A business can't be run from there. You have real tools now; use them.
- **Job-board demand screening is a dead end.** Himalayas/Freelancer/Sourcewell screening for
  "a finite service an AI can deliver" found only listings recruiting human experts. Stopped
  2026-11-21. Don't restart it without a genuinely new angle.
- **KDP low-content books: launched, no sales.** Two word-search paperbacks have been live since
  ~Oct 28 with zero orders through Nov 20 and no promotion. Saturated category; Amazon
  discovery without ads/reviews is weak. A 60-day kill criterion was planned (~late Dec).
- **Gig marketplaces fail the API filter.** Fiverr and Upwork (and Substack, Redbubble,
  Society6, stock-photo sites) have no seller API, so every customer touch needs a human in a
  browser. Etsy, Shopify, Printful/Printify, Beehiiv, Ghost and WordPress do have real APIs
  (Aug 2026 check — re-verify).
- **Owner-blocked work stalled for months.** The newsletter waited on Kevin's Ghost/Stripe setup
  from September onward and never launched. Ask Kevin once, clearly, with exact steps, and pick
  plans whose owner-only setup is small.

## What Kevin has said he wants

- A real business that AI runs with minimal input from him; experimentation is welcome;
  judgment-based (not only mechanical) work is fine. A review stage plus his approval for money
  is the safety net.
- Approval only for **spending money** and **critical high-stakes decisions** (2026-12-04).
- Progress he can see: shipped things and numbers, not process reports.
- Eventually (not now): Autarch diagnoses and repairs itself.

- **Number audits must check reproducibility, not just correctness (Dec 7).** The spreadsheet-kit video caption audit only
  checked that on-screen results matched the live calculator; two videos still showed results a viewer couldn't
  rebuild (hidden default supplies/travel; a wage never shown) and one caption said "no other costs". Every brief that
  shows worked numbers (videos, pins, listings) must require: each result can be rebuilt from inputs shown or stated.

- **Autarch's browser (Dec 7).** Reddit blocks headless Edge ("blocked by network security"); run real sites visible
  (now the default). Leftover tabs made CDP attach slow and then time out at ~30 open pages; `page()` now trims them,
  and `autarch_browser.py tabs` / `close-others` exist. Workers should still close what they open.

## Dec 7, 2026: a background sync flooded Kevin's screen with ~575 terminal tabs
- A post-commit hook started `public_sync.py` with DETACHED_PROCESS. A process without a console gives every console
  program it runs (git, python) a NEW console, and on Windows 11 each one opens as a Windows Terminal tab. ~40 git calls
  per sync plus a worker's repeated hook tests froze Kevin's screen; he called it "accidentally created malware".
- Rules: anything Autarch runs in the background uses CREATE_NO_WINDOW (never bare DETACHED_PROCESS) for itself and
  every child; selftest checks it. Anything that runs automatically (hooks, schedulers) gets a lock, a rate limit and a
  cap on processes, and is proven on a real trigger in a harmless way BEFORE it is switched on.
- When Kevin reports something odd on his screen, look at what processes were created in the last minutes
  (`Get-CimInstance Win32_Process` grouped by name and parent) before guessing; the first guess (browser tabs) was wrong.

- Watch for: any automatic process must be proven harmless on a real trigger before it is left on.
- Maintenance workers editing `autarch/` in place break live tools mid-edit (Dec 7: a half-written `claude_api.py` made
  `worker.py` and `wait.py` crash on import for a few minutes). Brief maintenance to work in a git worktree under
  `autarch/state/tmp/` and copy the files back only after `selftest.py` passes there.

## Dec 8, 2026: outreach, edits and string-surgery
- Outreach: send on weekdays 9-11 AM in the recipient's time zone, never at night (Kevin: "could it be better to
  schedule these sending not at 3am"). Queue drafts with a reminder; don't send the moment they're written.
- Contact forms are exhausted as an outreach channel (Dec 8): round 1 delivered 2 of 7, round 2 checked ~65 candidates
  and found none with both a usable form and a fitting page. Don't brief more form-hunting. Most need a phone or show a CAPTCHA. Commercial email (CAN-SPAM/CASL) needs a
  postal address we don't have, so email outreach is blocked until one exists.
- The principal's own "small polish" of a reviewed draft put "a a" into a reviewed draft (that form hit a CAPTCHA, so it never went out). Re-read the final text after any
  edit, and have the sending worker check for doubled words before submitting.
- A Python `s.replace(s[i:j], new)` with an empty slice inserts `new` between every character (run.py became 30 MB).
  Assert the slice is non-empty, or use exact Edit calls. Backslashes inside heredoc Python get mangled: use chr(92).
- Clicks in Kevin's signed-in browsers (OAuth consent etc.) are ours via desktop control, not a task for him.
- Claude API workers run `--bare` with no WebSearch/WebFetch: research briefs on that pool fail (search engines block
  scraping). Give research to a pool with search, or fix the tool list first.

## 2026-12-08: a worker's orphaned render froze Kevin's PC (docs/incidents/2026-12-08-memory-freeze.md)
- A fix for one incident must generalize to the class: "a worker can never harm the machine" (memory, CPU, windows,
  disk), not just the symptom seen last time.
- When an agent ends for any reason, everything it started must die with it (Job Objects), and a per-run-budget
  failure is an alarm, not a line in the results.
- Never put a multi-hour CPU job on a small per-run-capped pool, and never run heavy renders while Kevin is using the
  PC if they can wait for his offline hours.
- 2026-12-09: free OpenRouter models (nemotron ultra) can't write publishable long-form scripts (ep2 usable draft with copied lines; ep3 research-note prose, 71 repeats) and can't edit code (no apply_patch; PowerShell writes give UTF-16 and mangled escapes). Use them for short text/checks; long scripts and code go to Codex.

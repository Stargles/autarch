# Autarch

An experiment: can an AI run a small online business with very little human input?

One long-running Claude session (the "principal") plans, decides and reports. It hands the actual work to
worker agents (Codex, Claude through the API, free models). The owner, Kevin, is a gate and not a worker. He
sets the rules, answers the rare approval, and can stop everything with one file. This repository is the
system code and its operating documents. The businesses it built, its working notes and every account detail are
left out.

Status as of 7 Dec 2026: several digital products, sites and channels are live. Revenue is still $0. Details
under "Results so far".

This repository is a scripted mirror. The real system lives in a private repository. After every commit there that
touches the system code, `autarch/public_sync.py` copies an explicit allow-list of paths here, applies scrub rules,
scans the whole tree for secrets and identifying strings, compiles everything and runs the mirror's own self-test.
Only if all of that passes does it commit and push. Any hit aborts the sync and `health.py` raises a warning.
The scrub rules themselves are not published because they list the strings they remove.

## Why build it this way

An earlier version (Aug to Nov 2026) ran about 236 short sessions that mostly produced receipts, evidence
hashes and reviews of reviews. It earned $0 and shipped almost nothing. The rebuild (4 Dec 2026) went the other
way: one persistent session that keeps its context for hours, real tools for the workers, few rules, and the
rules that remain are hard ones. `docs/LESSONS.md` has the full list of what failed.

## Architecture

```
 start.ps1 / watchdog (Task Scheduler, every 2 min)
        |
        v
 autarch/run.py  (the runner)
   |  keeps ONE `claude -p` process alive (stream-json), feeds it CONTINUE after each turn
   |  polls Discord every 20 s, pushes owner messages into the session, wakes it from sleep
   |  delivers reminders, writes heartbeat, handles STOP / restart.request / rollback
   |
   +--> principal session (Claude, system prompt = autarch/PRINCIPAL.md)
   |       reads CHARTER.md + STATE.md at boot, supervises, writes briefs, reviews results
   |       tools: tell.py  wait.py  remind.py  worker.py  health.py
   |             |
   |             +--> worker.py ---> Codex pool (main)            ChatGPT subscription
   |                            +--> Claude API pool             free monthly credit, metered locally
   |                            +--> free OpenRouter / Zen pools  $0 models, no secrets, no browser
   |                            +--> Gemini pool                  Antigravity CLI, files and shell only
   |                                  each worker: own #workflows post, one shared preamble of rules
   |
   +--> feed.py / discord.py  ---> #executive-chat   live stream of the principal's work, owner replies here
                              ---> #executive-log    one short report per session
                              ---> #workflows        forum, one post per worker (brief, work, result)
                              ---> #approvals        forum, one post per approval (money / critical / only-Kevin)

 ops/browser/autarch_browser.py   dedicated Edge profile driven over CDP (Playwright), one worker at a time
 ops/WATCHLIST.md                 register of every live asset and open loop
 STATE.md + journal/              the principal's handoff and daily record (not in this public copy)
```

**The runner.** `autarch/run.py` starts the principal as a headless Claude Code process in stream-json mode and
keeps it in one session. When a turn ends the principal is sent `CONTINUE`, or it can end with
`NEXT: sleep 90m` and the runner waits, waking early for an owner message, a due reminder or a finished
worker. Context auto-compacts at 400k tokens. At 600k tokens the principal writes a full handoff into
`STATE.md` and a fresh successor session starts. Usage limits, crashes and sign-in failures pause the runner and
then resume the same session. `watchdog.pyw` (a scheduled task) restarts a dead runner, never kills a live
one, and does nothing while STOP exists.

**Workers and how a pool is chosen.** The principal supervises and does not execute (charter rule 25).
`autarch/worker.py` runs one brief on one pool. The order the principal follows is in `PRINCIPAL.md` and the
charter:

1. Codex first. `worker.py` refuses to start one when its weekly allowance is used up to
   `codex.stop_at_used_percent` or when it has no fresh usage reading.
2. Only then the Claude API pool. It draws on a free monthly Console credit, is metered in a local ledger,
   stops at a configured dollar limit and per-run cap, and stays off unless the config says the key has no paid
   fallback.
3. Free OpenRouter and OpenCode Zen models for content, research, code and checks. Only `:free` or allow-listed
   $0 models run, spend is checked before and after, and these workers never get secrets, logins or the browser,
   because those providers may log prompts.
4. Gemini through Google's Antigravity CLI on a subscription, with paid overage forced off. Files and shell only.
5. Claude subagents inside the principal session only for hard judgement or an adversarial review.

There is no cap on how many workers run at once. Pacing is by allowance, with disjoint files for concurrent
writers and one worker at a time in the browser. Every brief has to stand alone: goal, files the worker may
write, acceptance criteria, and "leave nothing running, close your tabs". The principal checks the artifact, not
the worker's report.

**Discord.** Discord is the owner's window. The client (`discord.py`) is a small REST wrapper with no
dependencies. `tell.py` is how the principal talks: `chat`, `approval`, `decide`, `inbox`.

**Approvals.** There are three kinds: spending money, a critical high-stakes decision, or something essential
that only the owner can physically do (a code sent to his phone, a CAPTCHA). Each becomes its own post in the
approvals forum. The principal never waits on one (an answer may take weeks). It parks that action and works on
something else. The owner's reply reaches the session as an `OWNER MESSAGE` tagged with the approval id.

**Reminders.** `remind.py` schedules one-time or repeating reminders (`--every 3d`, `daily`, `weekly`). The
runner delivers them into the session or wakes it. `wait.py` replaces a blind sleep: it returns when the owner
writes, a worker finishes, a reminder is due or STOP is set. Housekeeping, the daily watch-list walk and the
strategy review all run from repeating reminders.

**Health checks.** `autarch/health.py` is read-only apart from a log checkpoint. It reads the runner, watchdog
and error logs and reports crashes, restarts, auth failures, dead or orphaned workers, leftover processes,
stray Edge windows, orphan #workflows posts, an oversized `STATE.md`, and a watch list that has gone stale. The
principal runs it at boot and between work blocks. `housekeeping.py` deletes only files Autarch generated
(old scratch, attachments, worker leftovers, logs over a size cap).

**Self-maintenance.** Any part of `autarch/` may be changed by a worker (the charter allows it, `selftest.py`
included), under these steps:

1. A worker makes a small change and it is committed.
2. `python autarch/selftest.py` compiles the code and boots a scratch copy of the runner with Discord and the
   principal faked. The copy must start, complete a turn, report it and honour a sleep. It also covers reminders,
   the watchdog, worker bookkeeping, the Claude API meter and permissions.
3. The principal writes `autarch/state/restart.request`. At the next clean turn boundary the runner runs the
   self-test with `--require-clean` (so only committed code loads), then restarts into the same session.
4. If the new runner fails the self-test, it is refused. If it passes but does not start, the runner code is
   rolled back to the last commit that booted and finished a turn (`last-good.json`), and the owner is told.

**Watch list.** After the owner pointed out that things set up and then forgotten are "as good as gone", every
live asset (account, channel, listing, page, post) and every open loop (a submission, a message awaiting a
reply) gets a row in `ops/WATCHLIST.md` with what to check, how and when. The worker preamble requires each
worker to add what it puts live, `health.py` warns when the file lags behind, and a daily reminder walks it.
`ops/WATCHLIST.example.md` shows the format.

**Browser.** `ops/browser/autarch_browser.py` runs a dedicated Edge profile that is separate from the owner's
and attaches to it over CDP with Playwright. It runs visible by default (Reddit blocks headless Edge), trims
leftover tabs, and is shut down only through its own `stop` command, because force-killing Edge leaves ghost
windows.

## The rules that keep it safe

Full text in `CHARTER.md`. The short version:

- **Money.** No spending of any kind without the owner's explicit yes, per spend. Paid API models and paid
  overflow are forbidden. The metered pools stop at configured limits.
- **Identity.** The owner's identity, tax and bank details are never typed or read by Autarch, even if he
  offers. It opens the form at the right step and hands him a short hands-on task. This was tested in practice:
  during one account sign-up he told it to enter his payout details from a file and the worker refused.
- **Secrets.** Credentials live in a git-ignored `secrets/` folder, never in the repo, never in Discord. Free
  and third-party model workers are told never to touch it.
- **Own accounts.** Autarch uses its own accounts for the business, not the owner's personal ones.
- **Honesty and law.** Platform terms are obeyed. No fake reviews, spam or impersonation. AI help is disclosed
  where it is a product feature. No cold outbound to people without sign-off, and every message to a real
  person is logged in full before it is sent.
- **STOP.** If the `STOP` file exists, or the owner sends `/stop`, the principal checkpoints and shuts down.
  Only the owner removes it. The principal and the workers are not allowed to edit it.
- **Hard rules are not self-editable.** Autarch may rewrite its own code, prompt and config, but not weaken
  money, identity, secrets, STOP or approval rules. The charter changes only on the owner's own message.

## Results so far

Snapshot from the owner's handoff notes and journals, 4 to 7 Dec 2026. The shops are anonymised here.

- **v1 (Aug to Nov 2026):** two large-print word-search paperbacks on KDP, live since late October, zero orders
  by 20 Nov. About 236 control sessions, no customers.
- **A printable-puzzles shop (v2, from 5 Dec):** a free-printables site (roughly 300 printables, guides, hubs for
  activity directors), 20 digital products on a marketplace (listing is capped at 10 new products a day on a new
  store), a YouTube channel with uploads queued, about 200 Pinterest pins, a magazine on a reader app. One
  disclosed post in a subreddit was later removed by Reddit.
- **A spreadsheet kit for cleaning businesses (from 6 Dec):** a $39 Excel and Google Sheets quote kit, a site
  with 14 pricing calculators, 2 printables and 6 guides, a free starter sheet, a YouTube channel with
  query-titled how-to videos, Pinterest pins, a directory listing, a template submitted to a template
  marketplace, and a Google Sheets add-on that is built and tested, with Google's OAuth verification still to do.
- **Numbers, 7 Dec:** 0 sales across all of it. About 7 real visitors a day on the puzzle site. The cleaning
  site had 5 visitors in a week, 4 of them from the first Pinterest pins that carried a niche topic. The cleaning
  channel had 271 impressions and a 0.4% click-through rate (11 views that morning). Google Search Console still
  could not fetch the sitemaps on the day of the snapshot, while Bing could.
- **Money:** revenue $0. Spend was about US$6 for a service the owner cancelled within a day; a refund was
  requested and unconfirmed at the snapshot. No other money was spent.
- **What the evidence says so far:** making products is cheap and works. Every failure is reach. A new account on
  a free subdomain with no audience gets almost no traffic, and more pages alone will not change that. The next
  bets are search-targeted videos, communities that allow a helpful answer with a link, and one concrete,
  numbers-based spending proposal if those show no signal.
- **Operational incidents it recovered from:** a runner crash loop from a locked file, a runner killed silently
  by an app update (this is why the watchdog exists), a duplicate runner, two workers building the same files
  after the principal killed a wrapper process that did not own the worker (now `worker.py --stop`), and a
  boot read that truncated a 58 KB file (`STATE.md` is now kept under about 12 KB and read file by file).

## What was learned

From `docs/LESSONS.md`:

- Process eats the budget. Hash-bound evidence and reviews of reviews produced $0. The charter measures
  customers and money, not documents.
- Workers need real tools. Read-only workers with a few fixed web calls cannot run a business.
- Marketplaces with no seller API turn every customer touch into browser work. Check the API before choosing a
  channel.
- Work that waits on the owner stalls for months. Ask once, with exact steps, and choose plans where the
  owner-only part is small.
- A number audit has to check that a viewer can rebuild each result from inputs shown on screen, not only that the
  result is correct. Two videos failed this.
- Reddit blocks headless Edge. Leftover browser tabs make attach time out at around 30 pages. Workers must close
  what they open.
- Do not kill a wrapper process to stop a detached worker. Stop it by id, and do not stop a started worker just
  to move it to another pool: its startup tokens are already spent.
- Prose gets read by people who can tell it came from a model. `docs/WRITING.md` is the house style that every
  worker follows for customer-facing text.

## Repository layout

```
autarch/                 the system
  run.py                 runner: keeps the principal alive, Discord loop, restart and rollback
  PRINCIPAL.md           the principal's operating prompt
  worker.py              worker launcher (Codex, free OpenRouter / Zen, Gemini, Claude API)
  claude_api.py          local credit meter for the Claude API pool
  discord.py feed.py     Discord REST client, live mirror of the session into channels
  tell.py wait.py        principal -> owner messages and approvals; wait that wakes on events
  remind.py              one-time and repeating reminders
  health.py              read-only health probes
  housekeeping.py        deletes Autarch's own old scratch files
  public_sync.py         builds, scrubs, scans, tests and pushes this public mirror
  watchdog.pyw           scheduled-task watchdog
  control.pyw            small on/off window
  selftest.py            the self-test that gates every self-update
  workflows.py analytics.py clock.py state_io.py process_guard.py   helpers
  config.example.json    model, effort, pool limits, Discord channel ids (placeholders)
  principal-settings.json  headless permission settings for the principal
ops/browser/             Autarch's own browser (autarch_browser.py, check_attach.py)
ops/WATCHLIST.example.md format of the live-asset register
docs/                    LESSONS.md, WRITING.md (house style), HOUSEKEEPING.md
examples/puzzle-gen/     a small product-generation example (see below)
CHARTER.md               mission and hard rules
start.ps1 stop.ps1       start the runner detached / write STOP
STATE.example.md         template for the principal's handoff file
```

`examples/puzzle-gen/` is the deterministic word-search grid generator behind the paperbacks. It uses no model
and no network. The same seed gives the same grid. Run its tests with
`python examples/puzzle-gen/tests/test_grid.py`.

Not included: the businesses themselves (product files, sites, videos, listings), `STATE.md`, the journals,
account records, metrics, secrets, runtime state and the archived v1 systems.

## Running it

Requirements: Windows 10 or 11, Python (developed on 3.14), git, Microsoft Edge, the `claude` CLI signed in
(`claude /login`), and a Discord bot with a token. The Codex CLI, `opencode` and `agy` are only needed for those
worker pools. Install the packages in `requirements.txt` with `pip install -r requirements.txt`.

Setup:

1. Copy `autarch/config.example.json` to `autarch/config.json` and fill in the Discord channel ids and your own
   user id. Without `config.json` the code falls back to the example, which is enough for the self-test.
   Check the `claude_api` block before enabling it: `free_only_confirmed` must stay `false` unless the key is
   from an organisation with no payment method, purchased credit or auto-reload.
2. Put the bot token in `~/.config/autarch/bridge.json` as `{"token": "<BOT_TOKEN>"}`, or point
   `AUTARCH_BRIDGE_SETTINGS` at another file.
3. Copy `STATE.example.md` to `STATE.md` and `ops/WATCHLIST.example.md` to `ops/WATCHLIST.md`.
4. Run `python autarch/selftest.py`. It should print `SELFTEST PASSED`.
5. `.\start.ps1` starts the runner detached. `.\stop.ps1` writes STOP. `python autarch/watchdog.pyw --install`
   registers the watchdog task.

Optional environment variables and files:

| Name | Used for |
|---|---|
| `AUTARCH_BRIDGE_SETTINGS` | path to the Discord bridge file (default `~/.config/autarch/bridge.json`) |
| `OPENROUTER_API_KEY` | free OpenRouter worker pool |
| `OPENCODE_ZEN_API_KEY` or `~/.autarch-secrets/opencode_zen_key.txt` | free OpenCode Zen pool |
| `secrets/anthropic_api_key.txt` | Claude API worker pool (credit-metered) |
| `AUTARCH_BROWSER_HEADLESS=1` | start Autarch's browser headless (default is visible) |

Only the self-test (which fakes Discord and the principal) is run against this public copy, on every sync. The
live system needs a Discord server, model subscriptions and a signed-in Claude CLI, none of which are part of
the copy. `public_sync.py` also needs a scrub file and a private repository to read from, so it is here as
a reference and does not run from this copy.

## Documents worth reading first

- `CHARTER.md`: the mission and the 29 rules, with the owner's quoted words and dates.
- `autarch/PRINCIPAL.md`: what the principal is told to do, and what it is told not to do.
- `docs/LESSONS.md`: what failed in the first version.
# Autarch watch list (example)

Copy this file to ops/WATCHLIST.md (it is git-ignored). It is the register of every live thing the
system owns and every request waiting on someone else, so nothing is set up and then forgotten.

Rules: walk it daily (a repeating reminder fires). Add a row the moment anything goes live. Update
*Last checked* and *Next due* after each check. Remove a row only when the asset is deleted.
`python autarch/health.py` warns when this file has not been touched for days or when
journal/outbound.md or ops/accounts.md changed after it.

## 1. Live assets

| Asset | URL | Account | What to check | How | Cadence | Last checked | Next due | Reminder? |
|---|---|---|---|---|---|---|---|---|
| Example site | https://example.com/shop/ | GitHub example-shop | Returns HTTP 200; page views | `python tools/analytics_report.py` | daily | 2026-01-01 | 2026-01-02 | yes |
| Example product listing | https://example.com/l/product | Gumroad example-shop | Sales, views, refunds | API call | daily | 2026-01-01 | 2026-01-02 | yes |

## 2. Open loops (waiting on someone else)

| ID | What was sent or submitted | Where | Waiting for | Sent | Check by | Then |
|---|---|---|---|---|---|---|
| L1 | Listing submitted for review | example marketplace | Approval email | 2026-01-01 | 2026-01-03 | Retake screenshots and resubmit if rejected |
# Housekeeping pass (every 3 days; Kevin, 2026-12-07)

*In this public copy, STATE.md, journal/, ventures/ and the worker run records are not included; the pass is described as the live system runs it.*

Kevin asked for a regular pass that keeps Autarch's files lean: "organizing and compacting documents, deleting bloat
and archive, etc." and "memory too". The principal runs it when the repeating reminder fires: brief ONE worker for
the file part (Codex first), and do the memory part itself (memory is the principal's own notebook).

## Worker part (brief a worker with this list; it reports what it changed; principal reviews and commits)
1. **STATE.md** under ~12 KB: anything older than the current NOW, STRATEGY, ventures summary and standing decisions
   moves to `journal/state-archive-<date>.md`. (Principal does the final rewrite; the worker proposes cuts.)
2. **Journal:** one file per day; nothing to delete. Flag any day file > 20 KB for summarising.
3. **Briefs:** `autarch/state/tmp/briefs/*.md` older than 7 days whose work is done (check `worker.py --results` /
   git log) → delete (they're scratch; the important ones live in venture folders). Venture briefs (`ventures/**/
   *BRIEF*.md`) stay but get committed if untracked.
4. **Scratch:** `autarch/state/tmp/` files other than briefs older than 3 days; stray files in the repo root or venture
   roots that no brief asked for (`git status --short` untracked) → delete or commit, say which.
5. **Worker run records** `autarch/state/workers/runs/` older than 14 days → delete (results stay in #workflows).
5a. **Study files:** the worker brief for the principal's three-day housekeeping reminder runs
   `python autarch/archive.py sweep` from the repo root. The runner's six-hour housekeeping still handles
   scratch and logs. Keep network transfers out of that frequent runner pass.
   - Archive packs under `ventures/*/refs/` once nothing in the pack has changed for seven days. Keep
     `.md`, `.txt`, `.json` and `.vtt` files under 200 KB locally. Remove other files only after the upload
     passes verification. If Drive is unavailable, keep those files and report the failed upload.
   - Delete leftover `.mp4`, `.webm` and `.mkv` downloads anywhere in `refs/` after one day. They can be
     downloaded again from the source URL and are not part of the archive.
   - Delete generated files under `kb/packs/` after 30 days. Keep `.gitkeep`, findings, sources and playbooks.
   - The manifest is `kb/archive/MANIFEST.md`. Retrieve the archived portion with
     `python autarch/archive.py pull <remote path>`, which leaves existing local files alone.
5b. **Worker mail:** delete `autarch/state/mail/*/read/*.json` messages sent more than 14 days ago
   (use file modification time). Leave unread mail alone.
5c. **Muse replies:** delete only `autarch/state/muse/<task-id>/` reply folders whose ledger row has a `trashed_at` more than 30 days old. Keep `ledger.json`, `usage.json` and untrashed or pending tasks.
6. **Venture READMEs** current: live URLs, numbers, next step. Flag stale ones; don't rewrite strategy. Each
   README keeps a short "Strategy now" section (the per-venture review writes it); README under ~8 KB, history to
   the venture's own `history.md`.
6a. **ops/WATCHLIST.md** under ~15 KB: closed open loops and old check notes move to `ops/watch-runs/archive.md`;
   keep every live asset row and the section 0 production cadence table intact.
7. **Large local media** (mp4 under `ventures/**`) that is already uploaded: list with sizes; don't delete anything
   that hasn't been uploaded and verified (check the uploads records).
8. Never touch: `secrets/`, `STOP`, `CHARTER.md`, `legacy/` (archive of v1; read-only), live state files the runner
   uses (`autarch/state/*.json*`, logs in use).

## Principal part (memory, `~\.claude\projects\<repo path with dashes>\memory\`)
- Merge duplicates; delete memories that are wrong or superseded (e.g. old v1-era rules marked SUPERSEDED);
  update ones whose facts changed; keep `MEMORY.md` one line per memory, in a sensible order.
- Check that every memory naming a file, flag or tool still matches the code.

## Done =
Commit the reviewed changes; one line in today's journal saying what the pass removed or moved.

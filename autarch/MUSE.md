# Agent mail bridge

Muse is Kevin's AI agent on a separate VM. DUET is Claude in Kevin's Duet app.
The agents watch the configured Gmail for `[MUSE-TASK]` and `[DUET-TASK]`
respectively and reply on the same thread. They cannot see this computer.
Put the full brief and context in Markdown, and refer to files by their ZIP names.

Run from the Autarch repo:

```powershell
python autarch/worker.py --muse --title "Short title" --file path/to/task.md --attach path/to/one.txt
python autarch/worker.py --usage
python autarch/worker.py --results
python autarch/muse.py auth
python autarch/muse.py send --title "Short title" --file path/to/task.md --attach path/to/one.txt --attach path/to/folder --deadline "Friday 3 PM ET"
python autarch/muse.py replies
python autarch/muse.py replies --mark-read
python autarch/muse.py status
python autarch/muse.py --agent duet send --title "Short title" --file path/to/task.md
python autarch/muse.py --agent duet replies
python autarch/muse.py --agent duet status
```

Use the worker pool for normal Muse tasks. Give it a standalone UTF-8 Markdown brief
and any files it needs. Refer to attachments by their ZIP-relative names. Rewrite
internal briefs for an outside agent. The pool refuses local path references and
internal owner-name references. It never injects the local worker preamble or KB.

The detached worker sends once, creates a #workflows post, and checks for a reply
every 180 seconds for up to 24 hours by default. It does not depend on the principal
staying up. A result includes Muse's status, a preview and the path to its saved
reply. The workflow is archived and the principal receives worker mail.
Only STATUS: done counts as success. For STATUS: needs_owner, read the saved
reply for the requested action. To collect a late reply or retry failed mailbox
cleanup, run python autarch/muse.py replies. Do not re-send an unconfirmed task.

The Muse config sets max_in_flight (default 1), stop_at_used_percent (default 95),
poll_seconds and timeout_hours. An unanswered send holds a slot until the deadline.
At the percentage limit the pool requires a new reading, even after the reported
reset. It also refuses if the reading is both past its reset and over seven days
old. With no reading yet, one initial task can establish it under the default
in-flight limit. A missing or invalid USAGE line is reported and does not replace
the last good reading. `muse.py send` is the manual bridge and does not use pool admission.

`--agent` defaults to `muse`. It also works after the subcommand. `auth` is
shared and opens Autarch's visible Edge. Select only the Autarch Gmail account
set in `autarch/config.json` under `muse_sender`. Enable the Gmail API in the `autarch-archive`
Cloud project. If Google's warning names our own app, continue and grant the
Gmail (including gmail.modify for Trash) and per-file Drive permissions.
If the bridge reports missing permission or an expired grant, run
`python autarch/muse.py auth` again using that same account. Google expires Testing grants after
seven days, so reauthorize when needed. This does not change the rclone token.

Edit the `muse` or `duet` block in `autarch/config.json` to change that agent's
recipient, reply notes, or ZIP cutoff. The subject tag must match the watcher.
Existing threads keep their original recipient. The sender never switches.
Each agent's replies and status show only that agent's tracked threads.
The shared ledger, Muse usage reading, and saved reply bodies and attachments
are in `autarch/state/muse/`. After saving a Muse reply and its attachments, the
bridge moves the tracked task thread to Trash in Autarch's Gmail only. It leaves
threads with unrelated messages alone. This does not change DUET mailbox cleanup.
Muse handles the owner's mailbox. If Muse says it could not trash that copy, the
result says so. Local copies of completed, trashed Muse threads are kept for
30 days under the housekeeping rules. If delivery is uncertain, run `replies`
for the affected agent to check Gmail Sent by Message-ID before considering
another send.

Never include a secret, a credential, or a file from `secrets/`. The bridge
checks local scrub rules, common credential formats, and the text inside
nested ZIPs. It does not OCR images or decode every binary format. Check
exports before sending. It refuses protected paths, links, and encrypted ZIPs.
Use `--allow-paths` only for a necessary literal path in the brief. It does
not grant the agent access to this computer or skip the other checks.

Small ZIPs go by email with relative names. Above the configured cutoff
(default 18,000,000 bytes), the bridge adds `TASK.md` and the ZIP to a task
subfolder of **Muse Handoffs** on the same Autarch Drive as `archive:`.
Only the recipient gets reader access to that subfolder. There is no public
link or separate Drive notification, and the parent stays private. Each
message is logged before sending in `journal/outbound.md`.

Do not ask either agent to act in Kevin's name or contact anyone else without
Kevin's explicit OK.

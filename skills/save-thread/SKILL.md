---
name: nowledge-mem-save-thread
description: Persist the full active oi SQLite session branch into Nowledge Mem Threads or backfill older sessions.
---
# Save Thread

The `oi` stop hook automatically captures completed root sessions incrementally from `oi.db` into Nowledge Mem Threads (`source: "oi"`).

When you need to explicitly force-sync the current session or backfill older local sessions:

- Force-sync one session: `python3 ~/.nowledge-mem/plugins/oi/nmem_oi_sync.py --session <OI_SESSION_ID> --force`
- Preview recent sessions for backfill: `python3 ~/.nowledge-mem/plugins/oi/nmem_oi_sync.py --backfill --limit 20`
- Apply backfill: `python3 ~/.nowledge-mem/plugins/oi/nmem_oi_sync.py --backfill --limit 20 --apply`

For a lightweight curated summary instead of raw transcript capture, use `save-handoff`.

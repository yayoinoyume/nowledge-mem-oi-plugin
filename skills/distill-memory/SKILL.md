---
name: nowledge-mem-distill-memory
description: Proactively distill and save durable decisions, learnings, preferences, and procedures to Nowledge Mem.
---
# Distill Memory

Save proactively when the conversation produces a durable fact, preference, decision, plan, procedure, learning, event, or important context. Do not wait to be asked.

- Search first with `nowledge_mem_search` when the topic looks familiar.
- If an existing memory already captures the same decision, preference, or workflow and the new information refines or corrects it, call `nowledge_mem_update` instead of creating a duplicate.
- Otherwise call `nowledge_mem_save` with a clear `title`, concise self-contained `content`, appropriate `unit_type` (`fact`, `preference`, `decision`, `plan`, `procedure`, `learning`, `context`, or `event`), `importance`, and `labels`.
- Skip ephemeral work-in-progress, trivial typos, or secrets/credentials.

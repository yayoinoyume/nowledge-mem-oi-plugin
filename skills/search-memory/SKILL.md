---
name: nowledge-mem-search-memory
description: Proactively search durable Nowledge Mem memories and escalate to saved threads when exact prior discussion matters.
---
# Search Memory

1. Start with `nowledge_mem_search` for durable facts, architectural decisions, user preferences, procedures, and past root causes.
2. Use `mode: "deep"` when the first pass misses or the question involves cross-project rationale.
3. Escalate to `nowledge_mem_thread_search` when the user asks about a specific prior conversation or when a memory result references a `source_thread`.
4. Keep reads bounded and synthesize only the parts relevant to the active task.

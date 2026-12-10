---
name: nowledge-mem-status
description: Diagnose Nowledge Mem connectivity, active Space resolution, and oi plugin configuration.
---
# Status

Call `nowledge_mem_status` to check the configured `apiUrl`, active Space resolution, `autoContext` / `autoRecall` settings, and `/health` reachability.

If the endpoint is unreachable, remind the user to verify that Nowledge Mem is running locally (`http://127.0.0.1:14242`) or that `plugins["nowledge-mem"].net` and `oi secret set nowledge-mem` are configured for remote Mem.

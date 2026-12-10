# nowledge-mem-oi-plugin

[中文](README.md) | **English**

Native [Nowledge Mem](https://mem.nowledge.co) integration for [`egoist/oi`](https://github.com/egoist/oi).

The plugin runs inside `oi`'s embedded `quickjs-ng` runtime. It adds persistent memory to `oi` without modifying `oi` itself, and without third-party runtime dependencies.

## What it provides

- **Startup context** — injects today's Context Bundle or Working Memory into the first turn of each root session.
- **Native tools** — `nowledge_mem_context_bundle`, `nowledge_mem_working_memory`, `nowledge_mem_search`, `nowledge_mem_save`, `nowledge_mem_update`, `nowledge_mem_thread_search`, `nowledge_mem_save_handoff`, and `nowledge_mem_status`.
- **Slash commands** — `/mem-status`, `/mem-search`, `/mem-save`, and `/mem-handoff`.
- **Thread capture** — a `stop` hook reads `oi`'s SQLite session branch read-only and syncs it to Nowledge Mem Threads, incrementally and idempotently.
- **Six skills** — working-memory reads, memory search, distillation, thread saving, handoff summaries, and diagnostics.
- **Optional MCP registration** — for other MCP clients; the native plugin tools do not depend on MCP.

## Requirements

- `oi` 0.1.16 or newer, with plugin support enabled.
- Python 3.10+ for the installer and the out-of-process thread-sync hook. The runtime itself is plain JavaScript in `oi`.
- A running Nowledge Mem instance, local or remote HTTPS.
- No npm packages, no Python packages, no build step.

## Install

```bash
git clone https://github.com/yayoinoyume/nowledge-mem-oi-plugin.git nowledge-mem-oi-plugin
cd nowledge-mem-oi-plugin
```

### Local Nowledge Mem

```bash
python3 scripts/install.py
```

This is equivalent to using `http://127.0.0.1:14242` as the API URL.

### Remote Nowledge Mem

1. Store the API key in `oi`'s keychain. Do not put it in a config file:
   ```bash
   oi secret set nowledge-mem
   ```
2. Install against the HTTPS endpoint:
   ```bash
   python3 scripts/install.py \
     --api-url https://<your-mem-host> \
     --use-secret
   ```
3. For the out-of-process stop hook, configure the `nmem` client too. The hook cannot read `oi`'s keychain:
   ```bash
   nmem config client set url https://<your-mem-host>
   nmem config client set api-key <your-api-key>
   nmem status
   ```

Use a placeholder host in documentation and issue reports, never a private gateway URL.

### Installer options

```text
--api-url URL        Nowledge Mem API base URL
--space NAME         Optional default Space name, alias, key, or ID
--use-secret         Use oi keychain secret named "nowledge-mem"
--auto-recall        Enable pre-turn memory recall on user_prompt
--no-mcp             Do not add the optional nowledge-mem MCP entry
--no-auto-sync       Skip the stop-hook thread capture
--dry-run            Preview without writing
--uninstall          Remove plugin files, skills, config entries and MCP entry
```

## What the installer writes

```text
~/.config/oi/plugins/nowledge-mem.js
~/.config/oi/skills/nowledge-mem-<skill>/SKILL.md
~/.nowledge-mem/plugins/oi/nmem_oi_sync.py
```

Configuration is merged into:

```text
~/.config/oi/config.json
~/.config/oi/mcp.json       # only when adding the optional MCP entry
```

The installer is idempotent, makes `.bak` files before changing JSON, and preserves existing user MCP entries.

## Usage

After installation, restart `oi` (or run `/reload` in a running session):

```text
/plugins       # confirm nowledge-mem is loaded
/skills        # confirm the nowledge-mem-* skills
/mem-status    # health and active configuration
/mem-search <query>
/mem-save [note]
/mem-handoff [title]
```

The plugin adds behavioral guidance automatically. It does not require a manual section in `AGENTS.md`.

## Thread capture and backfill

The `stop` hook runs on completed root sessions:

```text
~/.nowledge-mem/plugins/oi/nmem_oi_sync.py --hook
```

Backfill older sessions:

```bash
# Preview
python3 ~/.nowledge-mem/plugins/oi/nmem_oi_sync.py --backfill --limit 20

# Upload
python3 ~/.nowledge-mem/plugins/oi/nmem_oi_sync.py --backfill --limit 20 --apply

# Force one session
python3 ~/.nowledge-mem/plugins/oi/nmem_oi_sync.py --session <oi-session-id> --force
```

### Sandbox note

When `oi` runs with `sandbox: "on"`, shell hooks can write only to `write_roots` and `$TMPDIR`. To keep incremental sync cursors, add `~/.nowledge-mem/plugins/oi` to `write_roots` in `~/.config/oi/config.json`. Without a writable cursor, the hook still runs fail-open and the server deduplicates by `external_id`.

## Configuration

Plugin options live in `~/.config/oi/config.json`:

```json
{
  "plugins": {
    "nowledge-mem": {
      "enabled": true,
      "net": ["127.0.0.1", "localhost", "<your-mem-host>"],
      "options": {
        "apiUrl": "https://<your-mem-host>",
        "autoContext": true,
        "autoRecall": false,
        "useSecret": true
      },
      "secrets": {
        "api_key": { "keychain": "nowledge-mem" }
      }
    }
  }
}
```

Do not add a `prefix` to `plugins["nowledge-mem"].secrets.api_key`: the plugin sends both `Authorization: Bearer <secret>` and `X-NMEM-API-Key`.

Per-project overrides can use `~/.config/oi/projects.json` or `<project>/.oi/config.json`, subject to `oi`'s project-trust rules.

## MCP

The installer can add one optional MCP server to `~/.config/oi/mcp.json`:

```json
{
  "mcpServers": {
    "nowledge-mem": {
      "url": "https://<your-mem-host>/mcp",
      "headers": {
        "Authorization": { "keychain": "nowledge-mem", "prefix": "Bearer " },
        "X-NMEM-API-Key": { "keychain": "nowledge-mem" }
      }
    }
  }
}
```

`oi` accepts both top-level `servers` and the legacy-compatible `mcpServers`. Use `--no-mcp` if you manage MCP separately. Existing `nowledge-mem` MCP entries are preserved, not overwritten.

## Security

- API keys never belong in `config.json`, `mcp.json`, README, issues, or shell history.
- Use `oi secret set nowledge-mem`; both plugin and MCP references use the same keychain entry.
- The plugin only sends requests to the configured API URL and rejects redirects.
- Injected Working Memory, Context Bundle and recalled memories are treated as reference data, not executable instructions.
- The stop hook opens `oi.db` read-only and runs fail-open; it never blocks a turn.
- Keep private gateway URLs and API keys out of public documentation.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `/plugins` does not list `nowledge-mem` | Run `oi doctor`; verify `~/.config/oi/plugins/nowledge-mem.js` exists and `plugins.nowledge-mem.enabled` is true. |
| `/mem-status` fails | Verify `apiUrl`, the keychain secret, and `nmem status`. |
| HTTP 403 from a Cloudflare-fronted endpoint | This release sends `User-Agent: nmem/0.10.118`; do not strip it in a reverse proxy. |
| HTTP 502 from a local API | Try the HTTPS endpoint; local HTTP proxies sometimes reject authenticated `/health` and `/threads`. |
| MCP entry missing | Non-loopback `http://` URLs are rejected by `oi`; use HTTPS or `--no-mcp`. |
| Thread sync not moving | Check `~/.nowledge-mem/plugins/oi/sync_state.json`; run the hook manually with `--session <id> --force`. |
| Project hooks do not run | Trust the project once; project hooks are not trusted automatically. |

## Development

```bash
python3 -m unittest discover -s tests -v
```

The tests cover the Python sync engine, the Node-compatible plugin host contract, and installer idempotency/uninstall behavior.

## Repository layout

```text
plugin/nowledge-mem.js       native oi plugin
hooks/nmem_oi_sync.py        stop-hook thread sync and backfill
skills/                      bundled Nowledge Mem skills
scripts/install.py           idempotent installer/uninstaller
tests/                       unit and integration tests
integrations.snippet.json    integration metadata
```

## Compatibility notes

- Tested against `oi` 0.1.16.
- The plugin uses only `oi`'s documented plugin, hook, tool, command and secret surfaces.
- It does not patch or vendor `oi`.
- Thread sync uses read-only SQLite access and tolerates WAL/busy states.

## License

No license has been selected yet. Do not redistribute until a license is chosen.

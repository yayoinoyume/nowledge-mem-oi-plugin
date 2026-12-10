# Changelog

## 0.1.1 (2026-12-10)

- Add `User-Agent: nmem/0.10.118` to the JS and Python HTTP clients so Cloudflare-fronted Nowledge Mem endpoints do not return HTTP 403/1010.
- Document HTTPS endpoints, keychain usage, and the stop-hook `nmem` client configuration.

## 0.1.0 (2026-12-10)

- Initial release of `nowledge-mem-oi-plugin` for `egoist/oi`.
- Native `quickjs-ng` plugin with `session_start` Context Bundle / Working Memory injection, opt-in `user_prompt` auto-recall, `nowledge_mem_*` tools, `/mem-*` slash commands, and `exact-v1` Space resolution.
- Read-only SQLite `stop`-hook thread capture and backfill CLI with active-branch walking, checkpointed incremental append, and atomic cursor storage.
- Bundled Nowledge Mem skills and idempotent installer.

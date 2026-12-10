#!/usr/bin/env python3
"""Idempotent installer and uninstaller for nowledge-mem-oi-plugin.

Installs:
- Native oi JS plugin -> <oi_config_home>/plugins/nowledge-mem.js
- Thread-capture stop hook -> <nmem_plugin_dir>/nmem_oi_sync.py
- Bundled Nowledge Mem skills -> <oi_config_home>/skills/nowledge-mem-<skill>/SKILL.md

Non-destructively merges:
- <oi_config_home>/config.json: plugins["nowledge-mem"] (options + bare-host net allowlist)
  and hooks.stop (unless --no-auto-sync)
- <oi_config_home>/mcp.json: optional `nowledge-mem` MCP server without clobbering
  existing user entries (unless --no-mcp or non-loopback HTTP)

Zero third-party dependencies (Python 3 standard library only).
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any

PLUGIN_NAME = "nowledge-mem"
HOOK_MARKER = "nmem_oi_sync.py"
DEFAULT_API_URL = "http://127.0.0.1:14242"
SKILL_PREFIX = "nowledge-mem-"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
BUNDLED_SKILLS = (
    "read-working-memory",
    "search-memory",
    "distill-memory",
    "save-thread",
    "save-handoff",
    "status",
)


def package_root() -> Path:
    return Path(__file__).resolve().parent.parent


def resolve_oi_config_home(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "oi"
    return Path.home() / ".config" / "oi"


def resolve_nmem_plugin_dir(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    return Path.home() / ".nowledge-mem" / "plugins" / "oi"


def extract_bare_host(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"apiUrl must use http:// or https:// scheme: {url!r}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError(f"Could not extract hostname from apiUrl: {url!r}")
    return host


def is_loopback_host(host: str) -> bool:
    return host.strip().lower() in LOOPBACK_HOSTS


def build_net_allowlist(api_url: str, existing: Any = None) -> list[str]:
    hosts: list[str] = []
    if isinstance(existing, list):
        for item in existing:
            if isinstance(item, str) and item.strip() and item.strip().lower() not in hosts:
                hosts.append(item.strip().lower())
    for default_host in ("127.0.0.1", "localhost"):
        if default_host not in hosts:
            hosts.append(default_host)
    target_host = extract_bare_host(api_url)
    if target_host not in hosts:
        hosts.append(target_host)
    return hosts


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _write_json_atomic(path: Path, data: dict[str, Any], *, dry_run: bool) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_suffix(path.suffix + ".bak")
        shutil.copy2(path, backup)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _copy_file(src: Path, dst: Path, *, executable: bool = False, dry_run: bool = False) -> None:
    if dry_run:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if executable:
        try:
            mode = dst.stat().st_mode
            dst.chmod(mode | 0o700)
        except OSError:
            pass


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _build_stop_hook_command(hook_path: Path, *, windows_shell: str | None = None) -> str:
    py = sys.executable or "python3"
    hook_str = str(hook_path)
    for bad in ("\r", "\n", "\x00"):
        if bad in py or bad in hook_str:
            raise ValueError("Unsafe control character in Python or hook path")
    if os.name == "nt" or windows_shell in ("powershell", "git-bash"):
        # oi on Windows uses Git Bash if detected on PATH/Program Files, otherwise PowerShell (never cmd.exe).
        shell = windows_shell
        if shell is None:
            shell = "git-bash" if shutil.which("bash") else "powershell"
        if shell == "git-bash":
            py_posix = py.replace("\\", "/")
            hook_posix = hook_str.replace("\\", "/")
            return f"{shlex.quote(py_posix)} {shlex.quote(hook_posix)} --hook"
        return f"& {_ps_single_quote(py)} {_ps_single_quote(hook_str)} --hook"
    return f"{shlex.quote(py)} {shlex.quote(hook_str)} --hook"


def _is_our_stop_hook(entry: Any) -> bool:
    if isinstance(entry, str):
        return HOOK_MARKER in entry
    return isinstance(entry, dict) and isinstance(entry.get("command"), str) and HOOK_MARKER in entry["command"]


def merge_oi_config(
    existing: dict[str, Any],
    *,
    api_url: str,
    space: str | None,
    use_secret: bool,
    auto_recall: bool,
    hook_path: Path | None,
    enable_auto_sync: bool,
) -> dict[str, Any]:
    cfg = json.loads(json.dumps(existing))

    plugins = cfg.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}
        cfg["plugins"] = plugins

    nm = plugins.get(PLUGIN_NAME)
    if not isinstance(nm, dict):
        nm = {}
        plugins[PLUGIN_NAME] = nm

    nm["enabled"] = True
    nm["net"] = build_net_allowlist(api_url, nm.get("net"))

    opts = nm.get("options")
    if not isinstance(opts, dict):
        opts = {}
        nm["options"] = opts
    opts["apiUrl"] = api_url.rstrip("/")
    if space:
        opts["space"] = space
    opts.setdefault("autoContext", True)
    if auto_recall:
        opts["autoRecall"] = True
    else:
        opts.setdefault("autoRecall", False)
    if use_secret:
        opts["useSecret"] = True
        secrets = nm.get("secrets")
        if not isinstance(secrets, dict):
            secrets = {}
            nm["secrets"] = secrets
        secrets.setdefault("api_key", {"keychain": "nowledge-mem"})
    else:
        opts.setdefault("useSecret", False)

    if enable_auto_sync and hook_path is not None:
        hooks = cfg.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}
            cfg["hooks"] = hooks
        stop_list = hooks.get("stop")
        if not isinstance(stop_list, list):
            stop_list = []
        new_entry = {"command": _build_stop_hook_command(hook_path), "timeout_ms": 30000}
        updated = [entry for entry in stop_list if not _is_our_stop_hook(entry)]
        updated.append(new_entry)
        hooks["stop"] = updated
    elif not enable_auto_sync:
        hooks = cfg.get("hooks")
        if isinstance(hooks, dict) and isinstance(hooks.get("stop"), list):
            hooks["stop"] = [entry for entry in hooks["stop"] if not _is_our_stop_hook(entry)]

    return cfg


def merge_mcp_config(
    existing: dict[str, Any],
    *,
    api_url: str,
    use_secret: bool = False,
) -> tuple[dict[str, Any], str]:
    """Add `nowledge-mem` MCP entry if safe and not already defined by the user.

    Returns (updated_config, status) where status is one of:
    - "added"
    - "preserved" (user already configured nowledge-mem)
    - "skipped_insecure_http" (non-loopback http:// rejected by oi's MCP loader)
    """
    parsed = urllib.parse.urlparse(api_url)
    host = extract_bare_host(api_url)
    if parsed.scheme == "http" and not is_loopback_host(host):
        return existing, "skipped_insecure_http"

    cfg = json.loads(json.dumps(existing))
    root_key = "mcpServers" if "mcpServers" in cfg and "servers" not in cfg else "servers"
    servers = cfg.get(root_key)
    if not isinstance(servers, dict):
        servers = {}
        cfg[root_key] = servers
    if PLUGIN_NAME in servers:
        return cfg, "preserved"

    entry: dict[str, Any] = {"url": f"{api_url.rstrip('/')}/mcp"}
    if use_secret:
        entry["headers"] = {
            "Authorization": {"keychain": "nowledge-mem", "prefix": "Bearer "},
            "X-NMEM-API-Key": {"keychain": "nowledge-mem"},
        }
    servers[PLUGIN_NAME] = entry
    return cfg, "added"


def install(args: argparse.Namespace) -> int:
    root = package_root()
    oi_home = resolve_oi_config_home(args.oi_config_dir)
    nmem_dir = resolve_nmem_plugin_dir(args.nmem_plugin_dir)
    api_url = (args.api_url or DEFAULT_API_URL).strip().rstrip("/")

    # Validate URL and existing JSON files upfront before modifying any file
    try:
        extract_bare_host(api_url)
        config_path = oi_home / "config.json"
        existing_cfg = _load_json(config_path)
        mcp_path = oi_home / "mcp.json"
        existing_mcp = _load_json(mcp_path) if not args.no_mcp else {}
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    plugin_src = root / "plugin" / "nowledge-mem.js"
    plugin_dst = oi_home / "plugins" / "nowledge-mem.js"
    hook_src = root / "hooks" / "nmem_oi_sync.py"
    hook_dst = nmem_dir / "nmem_oi_sync.py"

    actions: list[str] = []

    _copy_file(plugin_src, plugin_dst, dry_run=args.dry_run)
    actions.append(f"plugin: {plugin_dst}")

    if not args.no_auto_sync:
        _copy_file(hook_src, hook_dst, executable=True, dry_run=args.dry_run)
        actions.append(f"stop hook: {hook_dst}")

    skills_root = root / "skills"
    for skill in BUNDLED_SKILLS:
        src = skills_root / skill / "SKILL.md"
        if src.exists():
            dst = oi_home / "skills" / f"{SKILL_PREFIX}{skill}" / "SKILL.md"
            _copy_file(src, dst, dry_run=args.dry_run)
            actions.append(f"skill: {dst}")

    merged_cfg = merge_oi_config(
        existing_cfg,
        api_url=api_url,
        space=args.space,
        use_secret=args.use_secret,
        auto_recall=args.auto_recall,
        hook_path=hook_dst if not args.no_auto_sync else None,
        enable_auto_sync=not args.no_auto_sync,
    )
    if merged_cfg != existing_cfg or not config_path.exists():
        _write_json_atomic(config_path, merged_cfg, dry_run=args.dry_run)
        actions.append(f"config merged: {config_path}")
    else:
        actions.append(f"config unchanged: {config_path}")

    if not args.no_mcp:
        merged_mcp, mcp_status = merge_mcp_config(
            existing_mcp,
            api_url=api_url,
            use_secret=args.use_secret,
        )
        if mcp_status == "added":
            _write_json_atomic(mcp_path, merged_mcp, dry_run=args.dry_run)
            actions.append(f"mcp added: {mcp_path}")
        elif mcp_status == "preserved":
            actions.append(f"mcp preserved (user entry exists): {mcp_path}")
        else:
            actions.append(
                f"mcp skipped (oi requires https:// for non-loopback MCP URLs; use HTTPS or configure via `nmem config mcp show --host <host>`): {mcp_path}"
            )

    prefix = "[dry-run] " if args.dry_run else ""
    print(f"{prefix}Installed nowledge-mem-oi-plugin:")
    for act in actions:
        print(f"  - {act}")
    if args.use_secret:
        print("Next step: store your API key with `oi secret set nowledge-mem` (no plaintext in config.json).")
    return 0


def uninstall(args: argparse.Namespace) -> int:
    oi_home = resolve_oi_config_home(args.oi_config_dir)
    nmem_dir = resolve_nmem_plugin_dir(args.nmem_plugin_dir)

    config_path = oi_home / "config.json"
    mcp_path = oi_home / "mcp.json"
    try:
        existing_cfg = _load_json(config_path) if config_path.exists() else None
        existing_mcp = _load_json(mcp_path) if mcp_path.exists() else None
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    removed: list[str] = []

    plugin_dst = oi_home / "plugins" / "nowledge-mem.js"
    if plugin_dst.exists():
        if not args.dry_run:
            plugin_dst.unlink()
        removed.append(str(plugin_dst))

    hook_dst = nmem_dir / "nmem_oi_sync.py"
    if hook_dst.exists():
        if not args.dry_run:
            hook_dst.unlink()
        removed.append(str(hook_dst))

    for skill in BUNDLED_SKILLS:
        skill_dir = oi_home / "skills" / f"{SKILL_PREFIX}{skill}"
        if skill_dir.exists():
            if not args.dry_run:
                shutil.rmtree(skill_dir)
            removed.append(str(skill_dir))

    if existing_cfg is not None:
        cfg = json.loads(json.dumps(existing_cfg))
        changed = False
        if isinstance(cfg.get("plugins"), dict) and PLUGIN_NAME in cfg["plugins"]:
            del cfg["plugins"][PLUGIN_NAME]
            changed = True
        if isinstance(cfg.get("hooks"), dict) and isinstance(cfg["hooks"].get("stop"), list):
            before = len(cfg["hooks"]["stop"])
            cfg["hooks"]["stop"] = [e for e in cfg["hooks"]["stop"] if not _is_our_stop_hook(e)]
            if len(cfg["hooks"]["stop"]) != before:
                changed = True
        if changed:
            _write_json_atomic(config_path, cfg, dry_run=args.dry_run)
            removed.append(f"cleaned entries in {config_path}")

    if existing_mcp is not None:
        mcp = json.loads(json.dumps(existing_mcp))
        mcp_changed = False
        for key in ("servers", "mcpServers"):
            bucket = mcp.get(key)
            if isinstance(bucket, dict) and PLUGIN_NAME in bucket:
                del bucket[PLUGIN_NAME]
                mcp_changed = True
        if mcp_changed:
            _write_json_atomic(mcp_path, mcp, dry_run=args.dry_run)
            removed.append(f"cleaned entry in {mcp_path}")

    prefix = "[dry-run] " if args.dry_run else ""
    print(f"{prefix}Uninstalled nowledge-mem-oi-plugin:")
    for item in removed:
        print(f"  - {item}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install or uninstall nowledge-mem-oi-plugin")
    parser.add_argument("--api-url", default=DEFAULT_API_URL, help=f"Nowledge Mem API URL (default {DEFAULT_API_URL})")
    parser.add_argument("--space", help="Optional default Nowledge Mem Space name or ID")
    parser.add_argument("--use-secret", action="store_true", help="Enable oi keychain secret (`oi secret set nowledge-mem`)")
    parser.add_argument("--auto-recall", action="store_true", help="Enable pre-turn memory recall on user_prompt")
    parser.add_argument("--no-mcp", action="store_true", help="Skip adding nowledge-mem to oi mcp.json")
    parser.add_argument("--no-auto-sync", action="store_true", help="Skip installing the stop-hook thread capture script")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files")
    parser.add_argument("--uninstall", action="store_true", help="Remove installed plugin files and config entries")
    parser.add_argument("--oi-config-dir", help="Override oi config home directory")
    parser.add_argument("--nmem-plugin-dir", help="Override ~/.nowledge-mem/plugins/oi directory")
    args = parser.parse_args(argv)

    if args.uninstall:
        return uninstall(args)
    return install(args)


if __name__ == "__main__":
    raise SystemExit(main())

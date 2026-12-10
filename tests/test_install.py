"""Tests for scripts/install.py."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import install as inst  # noqa: E402


class TestInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.oi_dir = self.root / "oi-config"
        self.nmem_dir = self.root / "nmem-plugin"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_extract_bare_host_and_windows_hook_quoting(self) -> None:
        self.assertEqual(inst.extract_bare_host("http://127.0.0.1:14242"), "127.0.0.1")
        self.assertEqual(inst.extract_bare_host("https://Mem.Example.COM:8443/api"), "mem.example.com")
        self.assertEqual(
            inst.build_net_allowlist("https://mem.example.com:8443"),
            ["127.0.0.1", "localhost", "mem.example.com"],
        )
        with self.assertRaises(ValueError):
            inst.extract_bare_host("file:///etc/passwd")

        ps_cmd = inst._build_stop_hook_command(Path("C:/Users/O'Neil/nmem_oi_sync.py"), windows_shell="powershell")
        self.assertTrue(ps_cmd.startswith("& '"))
        self.assertIn("O''Neil", ps_cmd)

        bash_cmd = inst._build_stop_hook_command(Path("C:\\Users\\Alice\\nmem_oi_sync.py"), windows_shell="git-bash")
        self.assertIn("C:/Users/Alice/nmem_oi_sync.py", bash_cmd)

    def test_install_idempotent_backup_preservation_and_full_uninstall(self) -> None:
        self.oi_dir.mkdir(parents=True)
        orig_cfg = {
            "model": "anthropic/claude-opus-5-5",
            "hooks": {"stop": [{"command": "echo existing"}]},
            "plugins": {"other": {"enabled": True}},
        }
        (self.oi_dir / "config.json").write_text(json.dumps(orig_cfg), encoding="utf-8")
        (self.oi_dir / "mcp.json").write_text(
            json.dumps({"mcpServers": {"github": {"command": "github-mcp"}}}),
            encoding="utf-8",
        )

        # Dry-run makes no changes
        rc = inst.main(["--dry-run", "--oi-config-dir", str(self.oi_dir), "--nmem-plugin-dir", str(self.nmem_dir)])
        self.assertEqual(rc, 0)
        self.assertFalse((self.oi_dir / "plugins" / "nowledge-mem.js").exists())

        # First real install creates .bak of original config
        args = [
            "--api-url",
            "https://mem.example.com:8443",
            "--space",
            "Work",
            "--use-secret",
            "--auto-recall",
            "--oi-config-dir",
            str(self.oi_dir),
            "--nmem-plugin-dir",
            str(self.nmem_dir),
        ]
        self.assertEqual(inst.main(args), 0)
        bak_content = (self.oi_dir / "config.json.bak").read_text(encoding="utf-8")
        self.assertEqual(json.loads(bak_content), orig_cfg)

        # Second identical install does NOT overwrite .bak because merged_cfg == existing_cfg
        self.assertEqual(inst.main(args), 0)
        self.assertEqual((self.oi_dir / "config.json.bak").read_text(encoding="utf-8"), bak_content)

        # Remote --use-secret MCP entry includes keychain headers
        mcp = json.loads((self.oi_dir / "mcp.json").read_text(encoding="utf-8"))
        self.assertIn("github", mcp["mcpServers"])
        nm_mcp = mcp["mcpServers"]["nowledge-mem"]
        self.assertEqual(nm_mcp["url"], "https://mem.example.com:8443/mcp")
        self.assertEqual(nm_mcp["headers"]["Authorization"], {"keychain": "nowledge-mem", "prefix": "Bearer "})
        self.assertEqual(nm_mcp["headers"]["X-NMEM-API-Key"], {"keychain": "nowledge-mem"})

        # Re-running with --no-auto-sync strips our stop hook entry
        self.assertEqual(
            inst.main(["--no-auto-sync", "--oi-config-dir", str(self.oi_dir), "--nmem-plugin-dir", str(self.nmem_dir)]),
            0,
        )
        cfg_no_sync = json.loads((self.oi_dir / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(len(cfg_no_sync["hooks"]["stop"]), 1)

        # Uninstall cleans up plugin, hook, skills, config.json AND mcp.json
        rc = inst.main(["--uninstall", "--oi-config-dir", str(self.oi_dir), "--nmem-plugin-dir", str(self.nmem_dir)])
        self.assertEqual(rc, 0)
        self.assertFalse((self.oi_dir / "plugins" / "nowledge-mem.js").exists())
        self.assertFalse((self.nmem_dir / "nmem_oi_sync.py").exists())
        cfg_after = json.loads((self.oi_dir / "config.json").read_text(encoding="utf-8"))
        self.assertNotIn("nowledge-mem", cfg_after["plugins"])
        self.assertIn("other", cfg_after["plugins"])
        mcp_after = json.loads((self.oi_dir / "mcp.json").read_text(encoding="utf-8"))
        self.assertNotIn("nowledge-mem", mcp_after["mcpServers"])
        self.assertIn("github", mcp_after["mcpServers"])

    def test_non_loopback_http_skips_mcp_and_corrupt_json_aborts_cleanly(self) -> None:
        # Non-loopback http:// must skip mcp.json so oi startup doesn't break
        rc = inst.main(
            [
                "--api-url",
                "http://192.168.1.50:14242",
                "--oi-config-dir",
                str(self.oi_dir),
                "--nmem-plugin-dir",
                str(self.nmem_dir),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertFalse((self.oi_dir / "mcp.json").exists())

        # Corrupt config.json aborts cleanly with exit code 1 before touching files
        bad_oi = self.root / "bad-oi"
        bad_oi.mkdir()
        (bad_oi / "config.json").write_text("{not valid json", encoding="utf-8")
        rc_bad = inst.main(["--oi-config-dir", str(bad_oi), "--nmem-plugin-dir", str(self.root / "bad-nmem")])
        self.assertEqual(rc_bad, 1)
        self.assertFalse((bad_oi / "plugins" / "nowledge-mem.js").exists())


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup_workspace.py"
SPEC = importlib.util.spec_from_file_location("setup_workspace", SCRIPT)
assert SPEC and SPEC.loader
setup_workspace = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup_workspace)


class ManifestTests(unittest.TestCase):
    def test_load_manifest_expands_known_variables(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            manifest_path = Path(tmp) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "workspace_root": str(root),
                        "profile": "alice",
                        "folders": ["dev"],
                        "env_files": [
                            {
                                "path": "dev/project/.env",
                                "values": {"ROOT": "${workspace_root}", "PROFILE": "${profile}"},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            manifest, digest = setup_workspace.load_manifest(manifest_path)

            self.assertEqual(manifest["env_files"][0]["values"]["ROOT"], str(root))
            self.assertEqual(manifest["env_files"][0]["values"]["PROFILE"], "alice")
            self.assertEqual(len(digest), 16)

    def test_manifest_rejects_path_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            manifest_path = Path(tmp) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "workspace_root": str(root),
                        "folders": ["../outside"],
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(setup_workspace.SetupError):
                setup_workspace.load_manifest(manifest_path)

    def test_manifest_rejects_unsafe_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "workspace_root": str(Path(tmp) / "workspace"),
                        "profile": 'bad"; touch /tmp/injected; #',
                        "folders": ["dev"],
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(setup_workspace.SetupError):
                setup_workspace.load_manifest(manifest_path)

    def test_manifest_rejects_malformed_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "workspace_root": str(Path(tmp) / "workspace"),
                        "profile": "safe",
                        "folders": ["dev"],
                        "repositories": [{"repo": "owner/repo"}],
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(setup_workspace.SetupError):
                setup_workspace.load_manifest(manifest_path)


class ManagedEnvTests(unittest.TestCase):
    def test_managed_block_preserves_user_content_and_is_replaced(self):
        existing = "\n".join(
            [
                "API_KEY=secret",
                setup_workspace.ENV_BEGIN,
                "OLD_PATH=/old",
                setup_workspace.ENV_END,
                "",
            ]
        )

        result = setup_workspace.update_managed_env(
            existing, {"ROOT_PATH": "/new", "ALLOW_PUSH": "0"}
        )

        self.assertIn("API_KEY=secret", result)
        self.assertNotIn("OLD_PATH=/old", result)
        self.assertEqual(result.count(setup_workspace.ENV_BEGIN), 1)
        self.assertIn('ROOT_PATH="/new"', result)
        self.assertTrue(result.endswith("\n"))

    def test_dotenv_values_with_spaces_and_comments_are_quoted(self):
        result = setup_workspace.update_managed_env(
            "", {"COMMAND": "/path/tool --flag # literal"}
        )

        self.assertIn('COMMAND="/path/tool --flag # literal"', result)

    def test_dotenv_values_reject_shell_expansion_syntax(self):
        value = "$(touch /tmp/should-not-run) $HOME `whoami` # literal"

        with self.assertRaises(setup_workspace.SetupError):
            setup_workspace.update_managed_env("", {"VALUE": value})

    def test_dotenv_values_preserve_apostrophes_when_sourced(self):
        value = "O'Reilly # literal"
        content = setup_workspace.update_managed_env("", {"VALUE": value})
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(content, encoding="utf-8")
            result = subprocess.run(
                ["bash", "-c", 'set -a; source "$1"; printf "%s" "$VALUE"', "bash", str(env_file)],
                check=True,
                capture_output=True,
                text=True,
            )

        self.assertEqual(result.stdout, value)

    def test_generic_managed_block_preserves_surrounding_content(self):
        existing = "# Team instructions\n\nOld managed text\n"

        result = setup_workspace.update_managed_block(
            existing,
            setup_workspace.CLAUDE_BEGIN,
            setup_workspace.CLAUDE_END,
            ["New managed text"],
        )
        updated = setup_workspace.update_managed_block(
            result,
            setup_workspace.CLAUDE_BEGIN,
            setup_workspace.CLAUDE_END,
            ["Updated managed text"],
        )

        self.assertIn("# Team instructions", updated)
        self.assertNotIn("New managed text", updated)
        self.assertEqual(updated.count(setup_workspace.CLAUDE_BEGIN), 1)
        self.assertIn("Updated managed text", updated)

    def test_malformed_managed_block_fails_without_dropping_content(self):
        existing = "\n".join(
            [
                "API_KEY=secret",
                setup_workspace.ENV_BEGIN,
                "UNTERMINATED=value",
            ]
        )

        with self.assertRaises(setup_workspace.SetupError):
            setup_workspace.update_managed_env(existing, {"ROOT": "/workspace"})


class SafeWriteTests(unittest.TestCase):
    def test_atomic_write_rejects_destination_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            root.mkdir()
            external = Path(tmp) / "external"
            external.write_text("keep", encoding="utf-8")
            destination = root / "settings"
            destination.symlink_to(external)

            with self.assertRaises(setup_workspace.SetupError):
                setup_workspace._atomic_write(root, destination, "replace", 0o600)

            self.assertEqual(external.read_text(encoding="utf-8"), "keep")


class RepositoryTests(unittest.TestCase):
    def test_normalize_github_repo_requires_exact_owner_and_name(self):
        self.assertEqual(
            setup_workspace._normalize_github_repo("git@github.com:Owner/Repo.git"),
            "owner/repo",
        )
        self.assertEqual(
            setup_workspace._normalize_github_repo("https://github.com/owner/repo.git"),
            "owner/repo",
        )
        self.assertNotEqual(
            setup_workspace._normalize_github_repo("evil/owner-repo-mirror"),
            "owner/repo",
        )
        with self.assertRaises(setup_workspace.SetupError):
            setup_workspace._normalize_github_repo(
                "https://evil.example/path/github.com/owner/repo.git"
            )


class DryRunTests(unittest.TestCase):
    def test_dry_run_does_not_create_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "not-created"
            manifest = {
                "version": 1,
                "workspace_root": str(root),
                "profile": "test",
                "folders": ["dev"],
                "features": {
                    "install_tools": False,
                    "interactive_auth": False,
                    "default_grilling": True,
                    "codex_review_gate": False,
                },
                "repositories": [],
                "env_files": [],
                "python_projects": [],
            }

            setup_workspace.run_setup(manifest, "deadbeefdeadbeef", True, False)

            self.assertFalse(root.exists())

    def test_profile_environment_drops_ambient_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = {
                "workspace_root": str(Path(tmp) / "workspace"),
                "profile": "test",
            }
            old = os.environ.get("GH_TOKEN")
            old_codex = os.environ.get("CODEX_ACCESS_TOKEN")
            os.environ["GH_TOKEN"] = "must-not-leak"
            os.environ["CODEX_ACCESS_TOKEN"] = "must-not-leak"
            try:
                runner = setup_workspace.Runner(manifest, "digest", True, False)
            finally:
                if old is None:
                    os.environ.pop("GH_TOKEN", None)
                else:
                    os.environ["GH_TOKEN"] = old
                if old_codex is None:
                    os.environ.pop("CODEX_ACCESS_TOKEN", None)
                else:
                    os.environ["CODEX_ACCESS_TOKEN"] = old_codex

            self.assertNotIn("GH_TOKEN", runner.profile_env)
            self.assertNotIn("CODEX_ACCESS_TOKEN", runner.profile_env)
            self.assertIn("CODEX_HOME", runner.profile_env)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Idempotent, manifest-driven workspace bootstrapper."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from string import Template
from typing import Any, Callable
from urllib.parse import urlparse


GRILLING_SKILL = """---
name: grilling
description: Stress-test plans, decisions, and ideas through a rigorous, dependency-aware interview. Use proactively by default before implementing any non-trivial plan, design, architecture change, migration, or ambiguous request, and whenever the user asks to grill, challenge, interrogate, pressure-test, or stress-test their thinking.
---

# Grilling

- Restate the proposal, goal, constraints, assumptions, and open decisions.
- Investigate discoverable facts before asking the user.
- Ask exactly one decision question per turn and provide a recommended answer.
- Challenge vague success criteria, unowned risks, missing evidence, hidden costs, reversibility, and sequencing.
- Do not implement until the user confirms shared understanding.
"""

GRILL_ME_SKILL = """---
name: grill-me
description: Launch a relentless grilling interview to sharpen a plan or design. Use proactively by default for non-trivial plans, designs, architecture changes, migrations, and ambiguous requirements, or when the user says "grill me".
---

Run a `/grilling` session.
"""

CLAUDE_DEFAULT = """# Default decision grilling

Before acting on any non-trivial plan, design, architecture change, migration, or ambiguous requirement, invoke `/grill-me` automatically. Do not wait for the user to name the skill. Follow the `/grilling` one-question-per-turn contract and do not implement until the user confirms shared understanding.

Skip grilling only for simple factual questions, status checks, or clearly specified low-risk edits with no material decision.
"""

CURSOR_DEFAULT = """---
description: Automatically grill non-trivial plans and ambiguous requirements before acting
alwaysApply: true
---

# Default decision grilling

Before acting on any non-trivial plan, design, architecture change, migration, or ambiguous requirement, invoke `grill-me` automatically. Do not wait for the user to name the skill. Follow the `grilling` one-question-per-turn contract and do not implement until the user confirms shared understanding.

Skip grilling only for simple factual questions, status checks, or clearly specified low-risk edits with no material decision.
"""

ENV_BEGIN = "# BEGIN workspace-setup managed values"
ENV_END = "# END workspace-setup managed values"
CLAUDE_BEGIN = "<!-- BEGIN workspace-setup default grilling -->"
CLAUDE_END = "<!-- END workspace-setup default grilling -->"
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SetupError(RuntimeError):
    pass


def _inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _normalize_github_repo(value: str) -> str:
    value = value.strip()
    scp = re.fullmatch(r"git@github\.com:([^/\s]+)/([^/\s]+?)(?:\.git)?", value)
    if scp:
        return f"{scp.group(1)}/{scp.group(2)}".lower()
    parsed = urlparse(value)
    if parsed.scheme in ("http", "https", "ssh") and parsed.hostname == "github.com":
        path_match = re.fullmatch(r"/([^/\s]+)/([^/\s]+?)(?:\.git)?/?", parsed.path)
        if path_match:
            return f"{path_match.group(1)}/{path_match.group(2)}".lower()
    direct = re.fullmatch(r"([^/@:\s]+)/([^/\s]+?)(?:\.git)?", value)
    if direct:
        return f"{direct.group(1)}/{direct.group(2)}".lower()
    raise SetupError(f"Unsupported GitHub repository reference: {value}")


def _expand(value: Any, variables: dict[str, str]) -> Any:
    if isinstance(value, str):
        return Template(value).safe_substitute(variables)
    if isinstance(value, list):
        return [_expand(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: _expand(item, variables) for key, item in value.items()}
    return value


def _dotenv_quote(value: Any, key: str) -> str:
    if (
        not isinstance(value, str)
        or "\n" in value
        or "\r" in value
        or any(character in value for character in ("$", "`", "\\"))
    ):
        raise SetupError(
            f"Environment value for {key} must be a single-line string without $, backticks, or backslashes"
        )
    escaped = value.replace('"', '\\"')
    return f'"{escaped}"'


def load_manifest(path: Path) -> tuple[dict[str, Any], str]:
    raw = path.read_bytes()
    try:
        manifest = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SetupError(f"Invalid manifest JSON: {exc}") from exc

    if not isinstance(manifest, dict):
        raise SetupError("Manifest root must be a JSON object")
    if manifest.get("version") != 1:
        raise SetupError("Manifest version must be 1")
    profile = manifest.get("profile")
    if not isinstance(profile, str) or not PROFILE_RE.fullmatch(profile):
        raise SetupError(
            "profile is required and must contain only letters, numbers, dots, underscores, or hyphens"
        )
    root_raw = manifest.get("workspace_root")
    if not isinstance(root_raw, str):
        raise SetupError("workspace_root must be a string")
    root_raw = Template(root_raw).safe_substitute(home=str(Path.home()), profile=profile)
    root = Path(root_raw).expanduser()
    if not root.is_absolute():
        raise SetupError("workspace_root must be an absolute path")
    manifest["workspace_root"] = str(root)

    folders = manifest.get("folders")
    if (
        not isinstance(folders, list)
        or not folders
        or not all(isinstance(item, str) and item.strip() for item in folders)
    ):
        raise SetupError("folders must be a non-empty list")
    features = manifest.get("features", {})
    if not isinstance(features, dict) or not all(
        isinstance(key, str) and isinstance(value, bool) for key, value in features.items()
    ):
        raise SetupError("features must be an object of boolean values")

    variables = {
        "workspace_root": str(root),
        "home": str(Path.home()),
        "profile": profile,
    }
    manifest = _expand(manifest, variables)

    repositories = manifest.get("repositories", [])
    env_files = manifest.get("env_files", [])
    python_projects = manifest.get("python_projects", [])
    for section_name, section in (
        ("repositories", repositories),
        ("env_files", env_files),
        ("python_projects", python_projects),
    ):
        if not isinstance(section, list) or not all(isinstance(item, dict) for item in section):
            raise SetupError(f"{section_name} must be a list of objects")
    for item in repositories:
        if not all(isinstance(item.get(key), str) and item[key] for key in ("repo", "path")):
            raise SetupError("Each repositories item requires non-empty repo and path strings")
    for item in env_files:
        if not isinstance(item.get("path"), str) or not item["path"]:
            raise SetupError("Each env_files item requires a non-empty path string")
        values = item.get("values", {})
        if not isinstance(values, dict):
            raise SetupError("env_files values must be an object")
        for key, value in values.items():
            if not isinstance(key, str) or not ENV_KEY_RE.fullmatch(key):
                raise SetupError(f"Invalid environment key: {key!r}")
            _dotenv_quote(value, key)
            if value in (ENV_BEGIN, ENV_END):
                raise SetupError(f"Environment value for {key} conflicts with managed markers")
    for item in python_projects:
        if not all(isinstance(item.get(key), str) and item[key] for key in ("path", "venv")):
            raise SetupError("Each python_projects item requires non-empty path and venv strings")
        if "extras" in item and not isinstance(item["extras"], str):
            raise SetupError("python_projects extras must be a string")

    path_fields: list[str] = list(manifest["folders"])
    path_fields += [item["path"] for item in repositories]
    path_fields += [item["path"] for item in env_files]
    path_fields += [item["path"] for item in python_projects]
    path_fields += [item["venv"] for item in python_projects]
    for relative in path_fields:
        candidate = Path(relative)
        candidate = candidate if candidate.is_absolute() else root / candidate
        if not _inside(root, candidate):
            raise SetupError(f"Path escapes workspace_root: {relative}")

    digest = hashlib.sha256(raw).hexdigest()[:16]
    return manifest, digest


def _atomic_write(root: Path, path: Path, content: str, mode: int) -> None:
    if path.is_symlink() or not _inside(root, path):
        raise SetupError(f"Refusing unsafe write path: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not _inside(root, path.parent):
        raise SetupError(f"Refusing unsafe parent path: {path.parent}")
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


class Runner:
    def __init__(self, manifest: dict[str, Any], digest: str, dry_run: bool, force: bool):
        self.manifest = manifest
        self.root = Path(manifest["workspace_root"]).expanduser()
        self.dry_run = dry_run
        self.force = force
        identity = hashlib.sha256(
            f"{getattr(os, 'getuid', lambda: 0)()}:{Path.home()}:{os.environ.get('XDG_CONFIG_HOME', '')}".encode()
        ).hexdigest()[:12]
        self.state_file = self.root / ".workspace-setup" / f"state-{digest}-{identity}.json"
        self.state = self._load_state()
        self.profile_env = self._profile_env()

    def _load_state(self) -> dict[str, Any]:
        if self.dry_run:
            return {"version": 1, "completed": []}
        if not self.state_file.exists():
            return {"version": 1, "completed": []}
        if self.state_file.is_symlink() or not _inside(self.root, self.state_file):
            raise SetupError(f"Unsafe checkpoint path: {self.state_file}")
        try:
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"version": 1, "completed": []}
        if (
            not isinstance(state, dict)
            or state.get("version") != 1
            or not isinstance(state.get("completed"), list)
            or not all(isinstance(item, str) for item in state["completed"])
        ):
            return {"version": 1, "completed": []}
        return state

    def _save_state(self) -> None:
        if self.dry_run:
            return
        _atomic_write(
            self.root,
            self.state_file,
            json.dumps(self.state, indent=2) + "\n",
            0o600,
        )

    def _profile_env(self) -> dict[str, str]:
        profile = str(self.manifest.get("profile", "default"))
        config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        path = os.environ.get("PATH", "")
        local_bin = str(Path.home() / ".local" / "bin")
        if local_bin not in path.split(os.pathsep):
            path = f"{local_bin}{os.pathsep}{path}"
        env = {
            **os.environ,
            "PATH": path,
            "GH_CONFIG_DIR": str(config_home / f"gh-{profile}"),
            "CLAUDE_CONFIG_DIR": str(config_home / f"claude-{profile}"),
            "CURSOR_CONFIG_DIR": str(config_home / f"cursor-{profile}"),
            "CODEX_HOME": str(config_home / f"codex-{profile}"),
        }
        for name in (
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "ANTHROPIC_API_KEY",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "CURSOR_API_KEY",
            "OPENAI_API_KEY",
            "CODEX_API_KEY",
            "CODEX_ACCESS_TOKEN",
        ):
            env.pop(name, None)
        return env

    def log(self, message: str) -> None:
        print(message, flush=True)

    def step(self, name: str, action: Callable[[], None]) -> None:
        if name in self.state.get("completed", []) and not self.force:
            self.log(f"✓ {name} (checkpoint)")
            return
        self.log(f"→ {name}")
        action()
        if not self.dry_run:
            self.state.setdefault("completed", []).append(name)
            self._save_state()
        self.log(f"✓ {name}")

    def run(
        self,
        command: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        check: bool = True,
        capture: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        rendered = shlex.join(command)
        self.log(f"  $ {rendered}")
        if self.dry_run:
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.run(
            command,
            cwd=cwd,
            env=env,
            check=check,
            text=True,
            capture_output=capture,
        )

    def write(self, path: Path, content: str, mode: int = 0o644) -> None:
        if not _inside(self.root, path):
            raise SetupError(f"Refusing to write outside workspace: {path}")
        self.log(f"  write {path}")
        if self.dry_run:
            return
        _atomic_write(self.root, path, content, mode)

    def read_existing(self, path: Path) -> str:
        if path.is_symlink() or not _inside(self.root, path):
            raise SetupError(f"Refusing unsafe read path: {path}")
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def command_exists(self, name: str) -> bool:
        return shutil.which(name, path=self.profile_env["PATH"]) is not None


def _sudo_prefix() -> list[str]:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return []
    if shutil.which("sudo"):
        return ["sudo"]
    raise SetupError("Package installation requires root or sudo")


def _install_packages(runner: Runner, packages: list[str]) -> None:
    prefix = _sudo_prefix()
    if shutil.which("apt-get"):
        runner.run(prefix + ["apt-get", "update"])
        runner.run(prefix + ["apt-get", "install", "-y", *packages])
    elif shutil.which("dnf"):
        runner.run(prefix + ["dnf", "install", "-y", *packages])
    elif shutil.which("brew"):
        runner.run(["brew", "install", *packages])
    else:
        raise SetupError(f"No supported package manager for: {', '.join(packages)}")


def ensure_tools(runner: Runner) -> None:
    if not runner.manifest.get("features", {}).get("install_tools", True):
        return
    if not runner.command_exists("curl"):
        _install_packages(runner, ["curl"])
    if not runner.command_exists("git"):
        _install_packages(runner, ["git"])
    if not runner.command_exists("node") or not runner.command_exists("npm"):
        _install_packages(runner, ["nodejs", "npm"])
    if not runner.command_exists("gh"):
        _install_packages(runner, ["gh"])
    if not runner.command_exists("direnv"):
        _install_packages(runner, ["direnv"])
    if not runner.command_exists("claude"):
        result = runner.run(
            ["bash", "-lc", "curl -fsSL https://claude.ai/install.sh | bash"],
            check=False,
        )
        if result.returncode != 0:
            runner.run(["npm", "install", "-g", "@anthropic-ai/claude-code@latest"])
    if not runner.command_exists("agent") and not runner.command_exists("cursor-agent"):
        runner.run(["bash", "-lc", "curl -fsS https://cursor.com/install | bash"])
    if not runner.command_exists("codex"):
        runner.run(["npm", "install", "-g", "@openai/codex"])
    if not runner.command_exists("uv"):
        runner.run(["bash", "-lc", "curl -LsSf https://astral.sh/uv/install.sh | sh"])


def create_folders(runner: Runner) -> None:
    for relative in runner.manifest["folders"]:
        path = runner.root / relative
        runner.log(f"  mkdir {path}")
        if not runner.dry_run:
            path.mkdir(parents=True, exist_ok=True)

    profile = str(runner.manifest.get("profile", "default"))
    envrc_lines = [
        ENV_BEGIN,
        f'export GH_CONFIG_DIR="${{XDG_CONFIG_HOME:-$HOME/.config}}/gh-{profile}"',
        f'export CLAUDE_CONFIG_DIR="${{XDG_CONFIG_HOME:-$HOME/.config}}/claude-{profile}"',
        f'export CURSOR_CONFIG_DIR="${{XDG_CONFIG_HOME:-$HOME/.config}}/cursor-{profile}"',
        f'export CODEX_HOME="${{XDG_CONFIG_HOME:-$HOME/.config}}/codex-{profile}"',
        ENV_END,
    ]
    envrc_path = runner.root / ".envrc"
    existing = runner.read_existing(envrc_path)
    envrc = update_managed_block(
        existing,
        ENV_BEGIN,
        ENV_END,
        envrc_lines[1:-1],
    )
    runner.write(envrc_path, envrc)
    if runner.command_exists("direnv"):
        runner.run(["direnv", "allow", str(runner.root)])


def _authenticated(command: list[str], runner: Runner) -> bool:
    result = runner.run(command, env=runner.profile_env, check=False, capture=True)
    return result.returncode == 0


def authenticate(runner: Runner) -> None:
    if not runner.manifest.get("features", {}).get("interactive_auth", True):
        return
    cursor_command = "agent" if runner.command_exists("agent") else "cursor-agent"
    if runner.dry_run:
        checks = (
            (["gh", "auth", "status"], ["gh", "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--web"]),
            (["claude", "auth", "status"], ["claude", "auth", "login"]),
            ([cursor_command, "status"], [cursor_command, "login"]),
            (["codex", "login", "status"], ["codex", "login"]),
        )
        for status_command, login_command in checks:
            runner.run(status_command, env=runner.profile_env)
            runner.log(f"  if unauthenticated: {shlex.join(login_command)}")
        return

    for key in ("GH_CONFIG_DIR", "CLAUDE_CONFIG_DIR", "CURSOR_CONFIG_DIR", "CODEX_HOME"):
        path = Path(runner.profile_env[key])
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o700)

    if not _authenticated(["gh", "auth", "status"], runner):
        runner.run(
            ["gh", "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--web"],
            env=runner.profile_env,
        )
    if not _authenticated(["claude", "auth", "status"], runner):
        runner.run(["claude", "auth", "login"], env=runner.profile_env)
    if not _authenticated([cursor_command, "status"], runner):
        runner.run([cursor_command, "login"], env=runner.profile_env)
    if not _authenticated(["codex", "login", "status"], runner):
        runner.run(["codex", "login"], env=runner.profile_env)


def clone_repositories(runner: Runner) -> None:
    for item in runner.manifest.get("repositories", []):
        destination = runner.root / item["path"]
        if (destination / ".git").is_dir():
            result = runner.run(
                ["git", "-C", str(destination), "remote", "get-url", "origin"],
                capture=True,
            )
            if (
                not runner.dry_run
                and _normalize_github_repo(item["repo"])
                != _normalize_github_repo(result.stdout)
            ):
                raise SetupError(
                    f"Existing origin differs for {destination}: {result.stdout.strip()}"
                )
            continue
        if destination.exists() and any(destination.iterdir()):
            raise SetupError(f"Clone destination is non-empty: {destination}")
        runner.run(
            ["gh", "repo", "clone", item["repo"], str(destination)],
            cwd=runner.root,
            env=runner.profile_env,
        )


def update_managed_block(
    existing: str,
    begin: str,
    end: str,
    managed_lines: list[str],
) -> str:
    lines = existing.splitlines()
    begin_indexes = [index for index, line in enumerate(lines) if line == begin]
    end_indexes = [index for index, line in enumerate(lines) if line == end]
    if (
        len(begin_indexes) != len(end_indexes)
        or len(begin_indexes) > 1
        or (begin_indexes and begin_indexes[0] >= end_indexes[0])
    ):
        raise SetupError(f"Malformed managed block: {begin!r} / {end!r}")
    if any("\n" in line or "\r" in line or line in (begin, end) for line in managed_lines):
        raise SetupError("Managed content contains an invalid line or marker")
    output: list[str] = []
    in_managed = False
    for line in lines:
        if line == begin:
            in_managed = True
            continue
        if line == end:
            in_managed = False
            continue
        if not in_managed:
            output.append(line)
    while output and not output[-1].strip():
        output.pop()
    if output:
        output.append("")
    output.append(begin)
    output.extend(managed_lines)
    output.append(end)
    return "\n".join(output) + "\n"


def update_managed_env(existing: str, values: dict[str, Any]) -> str:
    return update_managed_block(
        existing,
        ENV_BEGIN,
        ENV_END,
        [f"{key}={_dotenv_quote(value, key)}" for key, value in values.items()],
    )


def configure_env_files(runner: Runner) -> None:
    for item in runner.manifest.get("env_files", []):
        path = runner.root / item["path"]
        existing = runner.read_existing(path)
        runner.write(path, update_managed_env(existing, item.get("values", {})), 0o600)


def install_python_projects(runner: Runner) -> None:
    for item in runner.manifest.get("python_projects", []):
        project = runner.root / item["path"]
        venv = runner.root / item["venv"]
        if not (venv / "bin" / "python").exists():
            runner.run(["uv", "venv", str(venv)])
        target = str(project)
        extras = str(item.get("extras", "")).strip()
        if extras:
            target = f"{target}[{extras}]"
        runner.run(
            ["uv", "pip", "install", "--python", str(venv / "bin" / "python"), "-e", target],
            cwd=project,
        )


def install_grilling(runner: Runner) -> None:
    if not runner.manifest.get("features", {}).get("default_grilling", True):
        return
    for relative in runner.manifest["folders"]:
        folder = runner.root / relative
        for agent_dir in (".claude", ".cursor"):
            runner.write(folder / agent_dir / "skills" / "grilling" / "SKILL.md", GRILLING_SKILL)
            runner.write(folder / agent_dir / "skills" / "grill-me" / "SKILL.md", GRILL_ME_SKILL)
        claude_path = folder / "CLAUDE.md"
        existing = runner.read_existing(claude_path)
        claude_content = update_managed_block(
            existing,
            CLAUDE_BEGIN,
            CLAUDE_END,
            CLAUDE_DEFAULT.rstrip().splitlines(),
        )
        runner.write(claude_path, claude_content)
        runner.write(folder / ".cursor" / "rules" / "default-grilling.mdc", CURSOR_DEFAULT)


def install_codex_review_gate(runner: Runner) -> None:
    if not runner.manifest.get("features", {}).get("codex_review_gate", False):
        return
    for relative in runner.manifest["folders"]:
        folder = runner.root / relative
        runner.run(
            [
                "claude",
                "plugin",
                "marketplace",
                "add",
                "openai/codex-plugin-cc",
                "--scope",
                "project",
            ],
            cwd=folder,
            env=runner.profile_env,
        )
        runner.run(
            ["claude", "plugin", "install", "codex@openai-codex", "--scope", "project"],
            cwd=folder,
            env=runner.profile_env,
        )
        runner.run(
            ["claude", "plugin", "enable", "codex@openai-codex", "--scope", "project"],
            cwd=folder,
            env=runner.profile_env,
        )
        if runner.dry_run:
            runner.log("  enable Codex stop-time review gate")
            continue
        result = runner.run(
            ["claude", "plugin", "list", "--json"],
            cwd=folder,
            env=runner.profile_env,
            capture=True,
        )
        plugins = json.loads(result.stdout)
        match = next(
            (
                plugin
                for plugin in plugins
                if plugin.get("id") == "codex@openai-codex"
                and plugin.get("enabled") is True
                and Path(plugin.get("projectPath", "")).resolve() == folder.resolve()
            ),
            None,
        )
        if not match:
            raise SetupError(f"Installed Codex plugin not found for {folder}")
        plugin_root = Path(match["installPath"])
        plugin_env = {
            **runner.profile_env,
            "CLAUDE_PLUGIN_DATA": str(
                Path(runner.profile_env["CLAUDE_CONFIG_DIR"])
                / "plugins"
                / "data"
                / "codex-openai-codex"
            ),
        }
        runner.run(
            [
                "node",
                str(plugin_root / "scripts" / "codex-companion.mjs"),
                "setup",
                "--json",
                "--enable-review-gate",
            ],
            cwd=folder,
            env=plugin_env,
        )


def run_setup(manifest: dict[str, Any], digest: str, dry_run: bool, force: bool) -> None:
    runner = Runner(manifest, digest, dry_run, force)
    runner.step("install tools", lambda: ensure_tools(runner))
    runner.step("create folders and scoped environment", lambda: create_folders(runner))
    runner.step("authenticate CLIs", lambda: authenticate(runner))
    runner.step("clone repositories", lambda: clone_repositories(runner))
    runner.step("configure managed environment files", lambda: configure_env_files(runner))
    runner.step("install local Python projects", lambda: install_python_projects(runner))
    runner.step("install default grilling workflows", lambda: install_grilling(runner))
    runner.step("install Codex review gates", lambda: install_codex_review_gate(runner))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true", help="rerun completed checkpointed steps")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        manifest, digest = load_manifest(args.manifest.resolve())
        run_setup(manifest, digest, args.dry_run, args.force)
    except (SetupError, subprocess.CalledProcessError, OSError, ValueError) as exc:
        print(f"setup failed: {exc}", file=sys.stderr)
        print("Fix the issue and rerun the same command; completed steps are checkpointed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# Workspace Setup Skill

One-command, manifest-driven setup for reproducible Claude Code and Cursor Agent
workspaces.

## What it configures

- Claude Code, Cursor Agent, GitHub CLI, Codex CLI, `direnv`, and `uv`
- isolated CLI profiles scoped to the workspace shell
- interactive authentication without storing credentials in manifests
- repository clones and shared virtual environments
- managed path values in existing `.env` files without replacing user content
- `grilling` and `grill-me` skills for Claude and Cursor
- always-loaded grilling instructions and Cursor rules
- OpenAI's official `codex-plugin-cc` stop-time review gate
- resumable checkpoints after every successful setup phase

Linux is the primary supported platform. Package installation supports
`apt-get`, `dnf`, and Homebrew.

## One-click setup

Clone this repository, copy an example manifest, preview it, then run it:

```bash
git clone https://github.com/tzhouam/workspace-setup-skill.git
cd workspace-setup-skill

cp manifests/example-zhoutaichang.json manifests/workspace.json
$EDITOR manifests/workspace.json

./setup --manifest manifests/workspace.json --dry-run

./setup --manifest manifests/workspace.json
```

If setup stops at an interactive login or another failure, resolve it and rerun
the same command. Completed phases are read from
`<workspace_root>/.workspace-setup/state-<manifest-hash>-<user-hash>.json`.

Use `--force` to rerun all phases for the current manifest.

## Manifest

Required fields:

- `version`: currently `1`
- `workspace_root`: absolute destination
- `profile`: suffix for isolated Claude, Cursor, and GitHub configuration
- `folders`: workspace roots where skills, rules, and review hooks are installed

Optional sections:

- `features`: enable tool installation, interactive login, grilling, and review gates
- `repositories`: GitHub repository plus destination path
- `env_files`: managed key/value blocks appended to `.env` files
- `python_projects`: editable projects installed into workspace virtual environments

Strings support `${workspace_root}`, `${home}`, and `${profile}` substitutions.
All repository, environment-file, project, and virtual-environment paths must
remain inside `workspace_root`.

## Authentication and secrets

Authentication is performed by each official CLI. The installer creates:

```text
GH_CONFIG_DIR=$XDG_CONFIG_HOME/gh-<profile>
CLAUDE_CONFIG_DIR=$XDG_CONFIG_HOME/claude-<profile>
CURSOR_CONFIG_DIR=$XDG_CONFIG_HOME/cursor-<profile>
CODEX_HOME=$XDG_CONFIG_HOME/codex-<profile>
```

Never place API keys, OAuth tokens, passwords, or private keys in a manifest.
Generated `.env` files are mode `0600`.

## Install as an agent skill

Copy or symlink this repository into your agent's skill directory:

```bash
ln -s "$PWD" ~/.claude/skills/workspace-setup
ln -s "$PWD" ~/.cursor/skills/workspace-setup
```

Then ask the agent to “set up a workspace from this manifest.”

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT

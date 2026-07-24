---
name: workspace-setup
description: Bootstrap reproducible Claude Code and Cursor Agent workspaces from a JSON manifest. Use when creating or rebuilding multi-folder coding workspaces, installing agent CLIs, configuring folder-scoped authentication, cloning repositories, creating managed .env path blocks, installing default grilling workflows, or enabling OpenAI Codex review gates.
---

# Workspace Setup

Use `scripts/setup_workspace.py` for setup. Do not reproduce its operations manually.

## Workflow

1. Copy `manifests/example-zhoutaichang.json` or `manifests/example-generic.json` to an untracked manifest.
2. Confirm repository destinations, authentication profile, managed environment values, and optional review-gate cost with the user.
3. Preview:

   ```bash
   ./setup --manifest manifests/workspace.json --dry-run
   ```

4. Run:

   ```bash
   ./setup --manifest manifests/workspace.json
   ```

The installer is idempotent. It records checkpoints under
`<workspace_root>/.workspace-setup/`; rerun the same command after resolving a
failure. Authentication is interactive and credentials are never copied into
the manifest or logs.

## Safety

- Never put API keys, OAuth tokens, passwords, or private keys in a manifest.
- Keep repository and generated-file paths inside `workspace_root`.
- Preserve user content outside explicitly managed files and managed `.env`
  blocks.
- The Codex stop-time review gate may consume substantial model quota. Enable
  it only when requested by the manifest owner.

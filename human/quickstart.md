# Run Backread

[简体中文](zh/quickstart.md) · [Home](../README.md)

Use Git, Python 3.9 or newer, Node.js and npm. The backend uses the Python standard library. Compressed Codex transcripts require `zstd`.

From the checkout, run `npm --prefix web ci` once. Pick one launch mode.

| Command | Use |
| --- | --- |
| `./scripts/dev.sh --prod` | Serve the built UI and API together. Builds missing or stale web assets. |
| `./scripts/dev.sh` | Run the API and Vite development server. Open the printed web address. |
| `./scripts/dev.sh --prod --repo /path/to/repo` | Select another local Git repository. |
| `./scripts/dev.sh --prod --mock-only` | Inspect sample data in a source checkout. |

Default API and development ports are 4318 and 5173. The launcher can select free ports. Specify `--port` or `--web-port` to require a particular port.

## First visit

Overview opens **Recent work** by default. Switch to **Overview → Activity** (`/?view=activity`) to inspect attention triage, select a recent session, and use the arrow buttons or drag the trace to check a call. Open Sessions and choose Sync to populate the searchable archive. Link a useful turn to a matter. In Matters, optionally enable a Goal Contract (or bind an existing repo `.md` read-only) to copy a structured prompt for your external agent and passively observe worktree, session, usage and verification side-effects. In Config, check the selected project before editing. Click `?` in the top bar for the in-app Guide (`/guide`).

## Goal handoff CLI

Use `backread goal <m-xxxx>` to inspect or generate read-only handoff prompts for Antigravity, Claude Code, Codex, Pi or Generic agents. Backread never launches runs or executes suggested verification commands.

```sh
./scripts/backread goal m-a1b2 --init
./scripts/backread goal m-a1b2 --agent claude --tier minimal
./scripts/backread goal m-a1b2 --path
./scripts/backread goal m-a1b2 --copy --agent codex --tier guarded
```

Default invocation prints the prompt without modifying files; `--init` idempotently creates `${XDG_DATA_HOME:-~/.local/share}/agent-lens/goals/<matter_code>.md`; `--inline` embeds the Markdown body for sandboxed agents; `--allow-local-only` explicitly overrides the `local_only` matter guard.

## Git checks

Run `./scripts/install_hooks.sh` in a checkout to install or update the repository hooks. The installer backs up its previous hooks and refuses to replace unrelated hooks or custom hook paths. The checks use local web dependencies and `ast-grep`.

| Operation | Checks |
| --- | --- |
| Local commit | Check protected paths, privacy and artifacts, Python syntax, static rules, both TypeScript projects and a small offline test suite. |
| Push | Build the proposed trees and run broader regression tests. Identical trees are checked once. |
| Merge or host release | Run `./.harness/merge_gate.sh` with the complete test suite and browser smoke checks. |

Local checks read the staged tree. Ordinary unstaged edits stay out of the check. Protected paths are also checked for unstaged or untracked changes. Non-interactive or automated runs cannot grant themselves an exemption by staging a protected edit.

For a merge commit, the hooks check the proposed result. A manual retry with `MERGE_HEAD` also requires full verification. Standard fast-forwards use Git’s prepared reference updates. They need a Git version with the `reference-transaction` hook. A Git host or another checkout needs its own enforcement. When loopback binding or browser automation is unavailable, full acceptance remains incomplete and blocks delivery. See `.gate_artifacts/last_gate_report.json`. Local checks leave that report intact.

## Standalone installation

`./scripts/backread release:host` runs full acceptance, then installs the verified build under `${AGENT_LENS_HOME:-~/.agent-lens}/host`. To try a separate install, pass `--home /path/to/installation`. Start `host/bin/backread serve --repo /path/to/repo` under that directory. The release excludes sample fixtures. The legacy `--skip-build` option cannot skip verification.

| Capability | Source checkout (`./scripts/backread`) | Installed host (`host/bin/backread`) | Notes |
| --- | --- | --- | --- |
| Workbench (`serve`), `goal`, `profile`, `recent`, `usage`, `matters`, `sync-sessions`, `replay` | Yes | Yes | Installed host serves prebuilt `web/dist` without Node.js. |
| Native menu bar (`menubar`) | Yes | Yes | Requires macOS 14+ and `swiftc` (`xcode-select --install`). `Backread Menu Bar.command` is checkout-only. |
| `--mock-only`, `release:host`, `./.harness/merge_gate.sh` | Yes | No | Source-checkout only (mock fixtures and acceptance harness are excluded from releases). |

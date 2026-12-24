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

Select a session in Overview. Use the arrow buttons or drag the trace to check a call. Open Sessions and choose Sync to populate the searchable archive. Link a useful turn to a matter. In Config, check the selected project before editing.

## Tasks

Run `./scripts/backread doctor --repo /path/to/repo` to inspect execution prerequisites. Review the target repository's verification command and protected paths. Run `./scripts/backread preflight plan.md` to check a plan without launching it. Use `import plan.md --dry-run` to preview an import. [Example plan](../.agents/skills/bounty-author/SKILL.md)

## Standalone installation

`./scripts/backread release:host` builds the UI and replaces the runtime under `${AGENT_LENS_HOME:-~/.agent-lens}/host`. To try a separate install, pass `--home /path/to/installation`. Start `host/bin/backread serve --repo /path/to/repo` under that directory. The release excludes sample fixtures.

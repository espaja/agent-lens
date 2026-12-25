# Backread interface

Help someone decide what to do next, then let them check the evidence behind that decision.

- **Overview.** Load matters and recent local activity independently. Put the next action beside the issue that needs investigation. Keep the selection while fresh data arrives.
- **Matters.** Present the latest recorded conclusion, its date, and the next action first. Separate past blockers, rejected paths and linked conversations. Preview a handoff before copying it.
- **Sessions.** Show the tool, the recorded result and when it happened. Distinguish a reported failure from a later reply. Keep incomplete or unavailable evidence visible as such. Reveal errors and diffs on demand.
- **Config.** Show where an item comes from and which project it affects. Let the user inspect a change before writing. Keep optional usage estimates out of the way.
- **Tasks.** Keep task cards compact and monochrome. Open logs and diffs only in the detail drawer.

Use the shared type sizes, colors, radii and spacing in [tokens.css](web/src/styles/tokens.css). Use the explicit `--text-reading-*` scale (`13px` / `15px` / `17px` / `24px`, `22px` below `960px`) only for long-form reading surfaces (`Matters` briefings and `Sessions` transcripts in `matters.css`), keeping telemetry views and shared chrome on the canonical `--text-*` scale. Prefer a list for scanning, a timeline for sequence and a comparison for changes. Use text alongside color. Make every interaction keyboard accessible.

Keep the shell at `100dvh`. Scroll inside the active view. Stack columns on small screens, keep actions reachable and check long labels, empty results, stale data and dark mode. English is the default. Switching to Simplified Chinese must preserve drafts, filters and selection.

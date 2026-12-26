# Backread interface

Help someone decide what to do next, then let them check the evidence behind that decision.

- **Overview.** Load matters and recent local activity independently. Put the next action beside the issue that needs investigation. Keep the selection while fresh data arrives.
- **Matters.** Present the latest recorded conclusion, its date, and the next action first. Separate past blockers, rejected paths and linked conversations. Preview a handoff before copying it.
- **Sessions.** Show the tool, the recorded result and when it happened. Distinguish a reported failure from a later reply. Keep incomplete or unavailable evidence visible as such. Reveal errors and diffs on demand.
- **Config.** Show where an item comes from and which project it affects. Let the user inspect a change before writing. Keep optional usage estimates out of the way.

Use the shared type sizes, colors, radii and spacing in [tokens.css](web/src/styles/tokens.css). Prefer a list for scanning, a timeline for sequence and a comparison for changes. Use text alongside color. Make every interaction keyboard accessible.

Establish hierarchy through spacing and proximity before reaching for dividers: tighten space inside a heading-body group and widen space between sibling blocks. Cap running prose at `--measure-prose` (`65ch` in English, `40ic` in Simplified Chinese) while letting data tables, grids and comparisons use the wider stage. Balance headings (`text-wrap: balance`), smooth body line breaks (`text-wrap: pretty`), keep numbers attached to their units with non-breaking spaces, and rely on `text-autospace: normal` (disabled in code and inputs) with locale-tuned leading and tracking rather than squeezing CJK headings or stretching Chinese section kickers.

Keep the shell at `100dvh`. Scroll inside the active view. Stack columns on small screens, keep actions reachable and check long labels, empty results, stale data and dark mode. English is the default. Switching to Simplified Chinese must preserve drafts, filters and selection.

# Backread interface

Help someone decide what to do next, then let them check the evidence behind that decision.

Choose the smallest useful interaction for the question. Use a short answer for a decision, ranked rows for a comparison and a timeline for sequence. Let a result open the source, filter the underlying records or start a local preview. Keep the user’s place when returning. A missing or stale signal should change the answer and offer a way to check again. Use the shared native controls and local evidence. Never run generated interface code.

- **Overview.** Start with the question. Bind a session only from an explicit ID or a selection. Compose the response from local records, carry the selected scope into follow-ups and let people check a source inline. A question never authorizes a write. Keep Recent work, Activity and Usage available for browsing.
- **Matters.** Present the latest recorded conclusion, its date, and the next action first. Separate past blockers, rejected paths and linked conversations. Preview a handoff before copying it.
- **Sessions.** Lead with elapsed time, turns, tool counts and named resources. Distinguish the observed span from time spent in turns. Keep outer calls, actions inside wrappers and resource links separate. Reveal individual calls, errors, diffs and conversation text on demand. Preserve direct links to original turns. A later reply cannot establish that a failed call succeeded. Mark gaps in the evidence.
- **Config.** Show where an item comes from and which project it affects. Let the user inspect a change before writing. Keep optional usage estimates out of the way.

Use the shared type sizes, colors, radii and spacing in [tokens.css](web/src/styles/tokens.css). Prefer a list for scanning, a timeline for sequence and a comparison for changes. Use text alongside color. Make every interaction keyboard accessible.

Establish hierarchy through spacing and proximity before reaching for dividers: tighten space inside a heading-body group and widen space between sibling blocks. Cap running prose at `--measure-prose` (`65ch` in English, `40ic` in Simplified Chinese) while letting data tables, grids and comparisons use the wider stage. Balance headings (`text-wrap: balance`), smooth body line breaks (`text-wrap: pretty`), keep numbers attached to their units with non-breaking spaces, and rely on `text-autospace: normal` (disabled in code and inputs) with locale-tuned leading and tracking rather than squeezing CJK headings or stretching Chinese section kickers.

Keep the shell at `100dvh`. Scroll inside the active view. Stack columns on small screens, keep actions reachable and check long labels, empty results, stale data and dark mode. English is the default. Switching to Simplified Chinese must preserve drafts, filters and selection.

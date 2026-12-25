---
name: bounty-author
description: Prepare and validate a Backread task bundle from an agreed plan.
license: Apache-2.0
---

# Prepare a task bundle

Read the target repository's `.harness/manifest.json` and inspect the affected files. Preserve protected paths. Identify the expected result and how the user can verify it.

Write a Markdown bundle with one front matter block per task, separated by a line containing `===`. Use `deliver` for changes or `explore` for investigation. Set `repo` when targeting another repository. Declare real dependencies in `depends_on`, restrict `touch_scope` to the files needed, and flag sensitive or protected files in `sensitive_paths`. Use the repository gate by default.

```markdown
---
id: dlv-show-source
title: Show the source of a session
mode: deliver
touch_scope:
  - web/src/components/SessionsWorkspace.tsx
---

## Objective
Show which agent recorded the selected session.

## Hard Invariants
- Preserve the selected session when switching languages.
```

Validate the bundle with `./scripts/backread preflight -` (also available as `./scripts/lens preflight -`). Report conflicts and unresolved choices. Importing, starting or merging tasks requires separate authorization.

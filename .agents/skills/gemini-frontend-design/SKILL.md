---
name: gemini-frontend-design
description: Design and visually verify changes to the Backread workbench.
license: Apache-2.0
metadata:
  author: Google Gemini
  origin: adapted for Backread
---

# Workbench design

Follow [DESIGN.md](../../../DESIGN.md). Start with the decision the user needs to make and the evidence they can inspect. Choose a control that answers that question directly.

Reuse existing components and tokens. Make partial results usable during loading. Preserve focus, selection and unsaved text across updates. Treat local content as data.

Inspect the rendered view with realistic content. Exercise keyboard and touch controls, long labels, empty results and failures. Check that the primary action and its consequence are clear in both languages.

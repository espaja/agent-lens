// Exercise the same layout validator the reader uses. No network or user profile.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

if (process.argv.length !== 3 || process.argv[2] !== "--mock-only") {
  throw new Error("Use --mock-only for the synthetic reading checks.");
}
const require = createRequire(new URL("../web/package.json", import.meta.url));
const { build } = require("esbuild");
const bundle = await build({
  absWorkingDir: fileURLToPath(new URL("../web/", import.meta.url)),
  entryPoints: ["src/utils/readingLayout.ts"],
  bundle: true,
  write: false,
  format: "esm",
  alias: { zod: "zod/v3" },
});
const { validatedLayouts } = await import(
  "data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].contents).toString("base64")
);

const item = {
  id: "example",
  now: { en: "Build checked", "zh-CN": "📦已检查" },
  events: [{ refs: ["a"] }, { refs: ["b", "c"] }],
};
const mark = { start: 0, end: 4, event: 0, source: 0 };
const sample = {
  version: "1.0",
  updateComponents: {
    surfaceId: item.id,
    components: [
      { id: "root", component: "Stack", children: ["result", "history"] },
      { id: "result", component: "Compare", children: ["now", "limit"] },
      {
        id: "now",
        component: "Fact",
        text: { "@path": "/now" },
        marks: { en: [{ ...mark, end: 5 }], "zh-CN": [mark] },
      },
      { id: "limit", component: "Fact", text: { "@path": "/boundary" } },
      { id: "history", component: "Fold", children: ["sequence"] },
      { id: "sequence", component: "Timeline", children: ["first", "second"] },
      { id: "first", component: "Fact", text: { "@path": "/event0" } },
      { id: "second", component: "Fact", text: { "@path": "/event1" } },
    ],
  },
};
const valid = (...messages) => validatedLayouts(messages, [item]).has(item.id);
assert(valid(sample));
assert(!valid(sample, sample));
const invalid = [
  (n) => n[0].children.push("root"),
  (n) => n[1].children.pop(),
  (n) => (n[1].component = "Fold"),
  (n) => (n[2].text = "New claim"),
  (n) => (n[2].action = "changeStatus"),
  (n) => (n[2].cue = "accepted"),
  (n) => (n[2].marks.en[0].event = 2),
  (n) => (n[2].marks.en[0].source = 1),
  (n) => n[2].marks.en.push(mark),
  (n) => (n[2].marks["zh-CN"][0].end = 5),
  (n) => (n[3].marks = n[2].marks),
  (n) => (n[4].children = ["root"]),
  (n) => (n[5].children = ["first", "first"]),
  (n) => (n[6].text["@path"] = "/other"),
  (n) => (n[7].component = "Button"),
  (n) => n.push(n[6]),
];
for (const mutate of invalid) {
  const changed = structuredClone(sample);
  mutate(changed.updateComponents.components);
  assert(!valid(changed), String(mutate));
}
console.log("Reading layout guard passed", invalid.length + 2, "synthetic checks.");

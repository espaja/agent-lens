import { z } from "zod";
import type { Item } from "../components/RecentWork";

// These are reading cues, never assertions that a check passed or work finished.
export const cueLabels = {
  delivery: { "zh-CN": "交付内容", en: "What was delivered" },
  adoption: { "zh-CN": "接入方验证", en: "Independent setup" },
  before: { "zh-CN": "复测前的修复", en: "Fix before testing" },
  test: { "zh-CN": "实机复测", en: "Device test" },
  changes: { "zh-CN": "复测后的改动", en: "Changes after testing" },
  limits: { "zh-CN": "测试限制", en: "Test limitations" },
  decision: { "zh-CN": "评审与合入", en: "Review and merge" },
  start: { "zh-CN": "最初的排查", en: "Initial investigation" },
  shift: { "zh-CN": "问题的转折", en: "What changed" },
  next: { "zh-CN": "后续衔接", en: "Handoff" },
} as const;
const index = z.number().int().min(0).max(1599);
// Character ranges are Unicode code points in the pinned bilingual summary.
// A marker can only link to an event's existing citation in this very item.
const marks = z
  .array(
    z.object({ start: index, end: z.number().int().min(1).max(1600), event: index, source: index }).strict(),
  )
  .min(1)
  .max(8);
export const annotation = {
  cue: z.enum(Object.keys(cueLabels) as [keyof typeof cueLabels, ...(keyof typeof cueLabels)[]]).optional(),
  marks: z.object({ "zh-CN": marks, en: marks }).strict().optional(),
};
const annotationSchema = z.object(annotation);
export type Annotation = z.infer<typeof annotationSchema>;

// A layout can arrange the host's facts. It cannot supply text, URLs, actions,
// data patches, session identifiers, or a state transition.
const id = z.string().regex(/^[a-z][a-z0-9_-]{0,63}$/);
const group = z
  .object({
    id,
    component: z.enum(["Stack", "Compare", "Steps", "Timeline", "Fold"]),
    children: z.array(id).min(1).max(84),
  })
  .strict();
const leaf = z
  .object({
    id,
    component: z.literal("Fact"),
    ...annotation,
    text: z.object({ "@path": z.string().regex(/^\/(now|boundary|event(0|[1-9][0-9]?))$/) }).strict(),
  })
  .strict();
const message = z
  .object({
    version: z.literal("1.0"),
    updateComponents: z
      .object({
        surfaceId: z.string().min(1).max(120),
        components: z
          .array(z.union([group, leaf]))
          .min(1)
          .max(200),
      })
      .strict(),
  })
  .strict();

export type ReadingLayout = z.infer<typeof message>;

export function validatedLayouts(messages: unknown[], items: Item[]) {
  const valid = new Map<string, ReadingLayout>();
  const seen = new Set<string>();
  const byItem = new Map(items.map((item) => [item.id, item]));
  for (const raw of messages) {
    const parsed = message.safeParse(raw);
    if (!parsed.success) continue;
    const { surfaceId, components } = parsed.data.updateComponents;
    const item = byItem.get(surfaceId);
    if (!item?.events.length) continue;
    const length = item.events.length;
    if (seen.has(surfaceId)) {
      valid.delete(surfaceId);
      continue;
    }
    seen.add(surfaceId);
    const index = new Map(components.map((node) => [node.id, node]));
    const remaining = new Set(["/now", "/boundary", ...Array.from({ length }, (_, i) => "/event" + i)]);
    const walk = (key: string, depth = 0, folded = false): boolean => {
      const node = index.get(key);
      if (!node || depth > 6) return false;
      index.delete(key); // A second parent and a cycle both fail here.
      if (node.component === "Fact") {
        const path = node.text["@path"];
        if (node.marks) {
          if (path !== "/now") return false;
          for (const lang of ["zh-CN", "en"] as const) {
            let cursor = 0;
            const text = Array.from(item.now[lang]);
            for (const mark of node.marks[lang]) {
              if (
                mark.start < cursor ||
                mark.start >= mark.end ||
                mark.end > text.length ||
                !text.slice(mark.start, mark.end).join("").trim() ||
                !item.events[mark.event]?.refs[mark.source]
              )
                return false;
              cursor = mark.end;
            }
          }
        }
        return (!folded || path.startsWith("/event")) && remaining.delete(path);
      }
      if (node.component === "Compare" && node.children.length !== 2) return false;
      if (node.component === "Steps" && node.children.length > 5) return false;
      if (node.component === "Fold" && folded) return false;
      return node.children.every((child) => walk(child, depth + 1, folded || node.component === "Fold"));
    };
    if (index.size === components.length && walk("root") && !index.size && !remaining.size)
      valid.set(surfaceId, parsed.data);
  }
  return valid;
}

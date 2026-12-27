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

export type CueKey = keyof typeof cueLabels;

export type TextMark = {
  start: number;
  end: number;
  event: number;
  source: number;
};

export type Annotation = {
  cue?: CueKey;
  marks?: {
    "zh-CN": TextMark[];
    en: TextMark[];
  };
};

export type ReadingGroupComponent = "Stack" | "Compare" | "Steps" | "Timeline" | "Fold";

export type ReadingGroupNode = {
  id: string;
  component: ReadingGroupComponent;
  children: string[];
};

export type ReadingLeafNode = Annotation & {
  id: string;
  component: "Fact";
  text: { "@path": string };
};

export type ReadingNode = ReadingGroupNode | ReadingLeafNode;

export type ReadingLayout = {
  version: "1.0";
  updateComponents: {
    surfaceId: string;
    components: ReadingNode[];
  };
};

const ID_RE = /^[a-z][a-z0-9_-]{0,63}$/;
const PATH_RE = /^\/(now|boundary|event(0|[1-9][0-9]?))$/;
const GROUP_COMPONENTS = new Set<string>(["Stack", "Compare", "Steps", "Timeline", "Fold"]);
const CUE_KEYS = new Set<string>(Object.keys(cueLabels));
const MARK_KEYS = new Set<string>(["start", "end", "event", "source"]);
const MARKS_LANG_KEYS = new Set<string>(["zh-CN", "en"]);
const GROUP_KEYS = new Set<string>(["id", "component", "children"]);
const LEAF_KEYS = new Set<string>(["id", "component", "text", "cue", "marks"]);
const TEXT_KEYS = new Set<string>(["@path"]);
const UPDATE_KEYS = new Set<string>(["surfaceId", "components"]);
const MESSAGE_KEYS = new Set<string>(["version", "updateComponents"]);

function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

function hasOnlyKeys(obj: Record<string, unknown>, allowed: Set<string>): boolean {
  const keys = Object.keys(obj);
  for (let i = 0; i < keys.length; i++) {
    if (!allowed.has(keys[i])) return false;
  }
  return true;
}

function isIntInRange(value: unknown, min: number, max: number): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= min && value <= max;
}

function parseMarkList(raw: unknown): TextMark[] | null {
  if (!Array.isArray(raw) || raw.length < 1 || raw.length > 8) return null;
  const out: TextMark[] = [];
  for (let i = 0; i < raw.length; i++) {
    const entry = raw[i];
    if (!isPlainObject(entry) || !hasOnlyKeys(entry, MARK_KEYS)) return null;
    const { start, end, event, source } = entry;
    if (
      !isIntInRange(start, 0, 1599) ||
      !isIntInRange(end, 1, 1600) ||
      !isIntInRange(event, 0, 1599) ||
      !isIntInRange(source, 0, 1599)
    ) {
      return null;
    }
    out.push({ start, end, event, source });
  }
  return out;
}

function parseMarks(raw: unknown): Annotation["marks"] | null {
  if (!isPlainObject(raw) || !hasOnlyKeys(raw, MARKS_LANG_KEYS)) return null;
  if (!Object.prototype.hasOwnProperty.call(raw, "zh-CN") || !Object.prototype.hasOwnProperty.call(raw, "en")) {
    return null;
  }
  const zh = parseMarkList(raw["zh-CN"]);
  const en = parseMarkList(raw.en);
  if (!zh || !en) return null;
  return { "zh-CN": zh, en };
}

function parseNode(raw: unknown): ReadingNode | null {
  if (!isPlainObject(raw)) return null;
  const id = raw.id;
  const component = raw.component;
  if (typeof id !== "string" || !ID_RE.test(id) || typeof component !== "string") return null;

  if (GROUP_COMPONENTS.has(component)) {
    if (!hasOnlyKeys(raw, GROUP_KEYS)) return null;
    const childrenRaw = raw.children;
    if (!Array.isArray(childrenRaw) || childrenRaw.length < 1 || childrenRaw.length > 84) return null;
    const children: string[] = [];
    for (let i = 0; i < childrenRaw.length; i++) {
      const child = childrenRaw[i];
      if (typeof child !== "string" || !ID_RE.test(child)) return null;
      children.push(child);
    }
    return {
      id,
      component: component as ReadingGroupComponent,
      children,
    };
  }

  if (component === "Fact") {
    if (!hasOnlyKeys(raw, LEAF_KEYS)) return null;
    const textRaw = raw.text;
    if (!isPlainObject(textRaw) || !hasOnlyKeys(textRaw, TEXT_KEYS)) return null;
    const path = textRaw["@path"];
    if (typeof path !== "string" || !PATH_RE.test(path)) return null;

    let cue: CueKey | undefined;
    if (raw.cue !== undefined) {
      if (typeof raw.cue !== "string" || !CUE_KEYS.has(raw.cue)) return null;
      cue = raw.cue as CueKey;
    }

    let marks: Annotation["marks"] | undefined;
    if (raw.marks !== undefined) {
      const parsedMarks = parseMarks(raw.marks);
      if (!parsedMarks) return null;
      marks = parsedMarks;
    }

    const leaf: ReadingLeafNode = {
      id,
      component: "Fact",
      text: { "@path": path },
    };
    if (cue !== undefined) leaf.cue = cue;
    if (marks !== undefined) leaf.marks = marks;
    return leaf;
  }

  return null;
}

// A layout can arrange the host's facts. It cannot supply text, URLs, actions,
// data patches, session identifiers, or a state transition.
function parseMessage(raw: unknown): ReadingLayout | null {
  if (!isPlainObject(raw) || !hasOnlyKeys(raw, MESSAGE_KEYS)) return null;
  if (raw.version !== "1.0") return null;
  const update = raw.updateComponents;
  if (!isPlainObject(update) || !hasOnlyKeys(update, UPDATE_KEYS)) return null;
  const { surfaceId, components: rawComponents } = update;
  if (typeof surfaceId !== "string" || surfaceId.length < 1 || surfaceId.length > 120) return null;
  if (!Array.isArray(rawComponents) || rawComponents.length < 1 || rawComponents.length > 200) return null;

  const components: ReadingNode[] = [];
  for (let i = 0; i < rawComponents.length; i++) {
    const node = parseNode(rawComponents[i]);
    if (!node) return null;
    components.push(node);
  }

  return {
    version: "1.0",
    updateComponents: {
      surfaceId,
      components,
    },
  };
}

export function validatedLayouts(messages: unknown[], items: Item[]) {
  const valid = new Map<string, ReadingLayout>();
  const seen = new Set<string>();
  const byItem = new Map(items.map((item) => [item.id, item]));
  for (const raw of messages) {
    const parsed = parseMessage(raw);
    if (!parsed) continue;
    const { surfaceId, components } = parsed.updateComponents;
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
      valid.set(surfaceId, parsed);
  }
  return valid;
}

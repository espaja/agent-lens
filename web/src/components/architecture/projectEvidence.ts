export interface SourceFile {
  name: string;
  symbol: string | null;
  role: string | null;
  related: string[];
  line: number | null;
  change: "staged" | "modified" | "untracked" | "deleted" | "conflict" | null;
  test: boolean;
  present: boolean;
}

export interface ProjectTopic {
  id: string;
  label: string;
  decision: string;
  check: string;
  pitfall: string;
  source: string;
  files: SourceFile[];
}

export type Project = {
  available: true;
  name: string;
  root: string;
  changeCount: number | null;
  matchedCount: number | null;
  uncovered: Record<string, number>;
  unlinked: { name: string; area: string; change: SourceFile["change"] }[];
  backread: boolean;
  count: number;
  topics: ProjectTopic[];
};

export const changed = (topic: ProjectTopic) => topic.files.filter((file) => file.change);

export function fileState(f: SourceFile, zh: boolean) {
  if (f.change === "conflict") return zh ? "有冲突" : "Conflict";
  if (f.change === "deleted") return zh ? "已删除" : "Deleted";
  if (!f.present) return zh ? "未找到文件" : "File missing";
  if (f.symbol && !f.line) return zh ? "定义待核对" : "Check definition";
  if (f.change === "untracked") return zh ? "未跟踪" : "Untracked";
  if (f.change === "modified") return zh ? "有改动" : "Edited";
  if (f.change === "staged") return zh ? "已暂存" : "Staged";
  return f.test ? (zh ? "测试" : "Test") : zh ? "源码" : "Source";
}

export function handoff(topic: ProjectTopic, zh: boolean) {
  return [
    zh
      ? "先核对当前实现，仅补实际缺口。以下项目记录需要复核。"
      : "Verify current code and implement only the remaining gap. Check the following project evidence.",
    topic.source,
    topic.decision,
    topic.pitfall,
    ...topic.files.map(
      (f) => `- ${f.role ? f.role + " · " : ""}${f.name}${f.line ? ":" + f.line : ""} · ${fileState(f, zh)}`,
    ),
    (zh ? "验收时核对 " : "Check during acceptance · ") + topic.check,
  ]
    .filter(Boolean)
    .join("\n");
}

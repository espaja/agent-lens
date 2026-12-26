export interface DiffFileSummary {
  path: string;
  oldPath: string | null;
  changeType: "added" | "modified" | "deleted" | "renamed";
  additions: number;
  deletions: number;
  isBinary: boolean;
  patch: string;
}

export interface DiffSummary {
  baseCommit: string;
  headCommit: string;
  filesChanged: number;
  totalAdditions: number;
  totalDeletions: number;
  truncated: boolean;
  files: DiffFileSummary[];
}

export type DiffLineKind = "add" | "del" | "ctx" | "meta";

export interface ParsedDiffLine {
  kind: DiffLineKind;
  oldLine: number | null;
  newLine: number | null;
  prefix: "+" | "-" | " " | "";
  text: string;
}

export interface ParsedDiffHunk {
  header: string;
  oldStart: number;
  newStart: number;
  lines: ParsedDiffLine[];
}

export interface ParsedDiffFile {
  path: string;
  oldPath: string | null;
  changeType: "added" | "modified" | "deleted" | "renamed";
  additions: number;
  deletions: number;
  isBinary: boolean;
  hunks: ParsedDiffHunk[];
  rawPatch: string;
}

const HUNK_HEADER_RE = /^@@\s+-(\d+)(?:,\d+)?\s+\+(\d+)(?:,\d+)?\s+@@(.*)$/;
const HEADER_PREFIXES = [
  "diff --git ", "index ", "--- ", "+++ ", "new file mode", "deleted file mode",
  "old mode", "new mode", "similarity index", "rename from ", "rename to ",
];

function stripDiffPrefix(rawPath: string): string {
  const cleaned = rawPath.trim().replace(/^"(.*)"$/, "$1");
  if (cleaned === "/dev/null") return "";
  return cleaned.startsWith("a/") || cleaned.startsWith("b/") ? cleaned.slice(2) : cleaned;
}

function parseFilePatchHunks(patch: string) {
  const normalized = (patch || "").replace(/\r\n/g, "\n");
  if (!normalized.trim()) return { hunks: [] as ParsedDiffHunk[], additions: 0, deletions: 0, isBinary: false };

  const lines = normalized.split("\n");
  if (lines[lines.length - 1] === "") lines.pop();

  const hunks: ParsedDiffHunk[] = [];
  let cur: ParsedDiffHunk | null = null;
  let oldCur = 0;
  let newCur = 0;
  let additions = 0;
  let deletions = 0;
  let isBinary = false;

  for (const line of lines) {
    if (line.startsWith("Binary files ") || line === "GIT binary patch") {
      isBinary = true;
      continue;
    }
    const hm = HUNK_HEADER_RE.exec(line);
    if (hm) {
      oldCur = Number.parseInt(hm[1], 10) || 1;
      newCur = Number.parseInt(hm[2], 10) || 1;
      cur = { header: line, oldStart: oldCur, newStart: newCur, lines: [] };
      hunks.push(cur);
      continue;
    }
    if (!cur) {
      if (HEADER_PREFIXES.some((p) => line.startsWith(p))) continue;
      oldCur = 1;
      newCur = 1;
      cur = { header: "@@ -1 +1 @@", oldStart: 1, newStart: 1, lines: [] };
      hunks.push(cur);
    }
    if (line.startsWith("+") && !line.startsWith("+++")) {
      additions += 1;
      cur.lines.push({ kind: "add", oldLine: null, newLine: newCur++, prefix: "+", text: line.slice(1) });
    } else if (line.startsWith("-") && !line.startsWith("---")) {
      deletions += 1;
      cur.lines.push({ kind: "del", oldLine: oldCur++, newLine: null, prefix: "-", text: line.slice(1) });
    } else if (line.startsWith("\\ No newline at end of file")) {
      cur.lines.push({ kind: "meta", oldLine: null, newLine: null, prefix: "", text: line });
    } else {
      cur.lines.push({ kind: "ctx", oldLine: oldCur++, newLine: newCur++, prefix: " ", text: line.startsWith(" ") ? line.slice(1) : line });
    }
  }
  return { hunks, additions, deletions, isBinary };
}

function parseUnifiedDiff(rawDiff: string): ParsedDiffFile[] {
  const normalized = (rawDiff || "").replace(/\r\n/g, "\n");
  if (!normalized.trim()) return [];
  const blocks: string[][] = [];
  let cur: string[] = [];
  for (const line of normalized.split("\n")) {
    if (line.startsWith("diff --git ")) {
      if (cur.length) blocks.push(cur);
      cur = [line];
    } else {
      cur.push(line);
    }
  }
  if (cur.length) blocks.push(cur);

  const results: ParsedDiffFile[] = [];
  for (const block of blocks) {
    const rawPatch = block.join("\n").trimEnd();
    if (!rawPatch.trim()) continue;
    let oldPath: string | null = null;
    let newPath: string | null = null;
    let changeType: ParsedDiffFile["changeType"] = "modified";
    let isBinary = false;
    for (const line of block) {
      if (line.startsWith("diff --git ")) {
        const m = /^diff --git\s+a\/(.+?)\s+b\/(.+)$/.exec(line);
        if (m) { oldPath = m[1]; newPath = m[2]; }
      } else if (line.startsWith("new file mode")) changeType = "added";
      else if (line.startsWith("deleted file mode")) changeType = "deleted";
      else if (line.startsWith("rename from ")) { changeType = "renamed"; oldPath = line.slice(12).trim(); }
      else if (line.startsWith("rename to ")) { changeType = "renamed"; newPath = line.slice(10).trim(); }
      else if (line.startsWith("--- ")) { const p = stripDiffPrefix(line.slice(4)); if (!p) changeType = "added"; else if (!oldPath) oldPath = p; }
      else if (line.startsWith("+++ ")) { const p = stripDiffPrefix(line.slice(4)); if (!p) changeType = "deleted"; else newPath = p; }
      else if (line.startsWith("Binary files ") || line === "GIT binary patch") isBinary = true;
    }
    const parsed = parseFilePatchHunks(rawPatch);
    results.push({
      path: newPath || oldPath || (results.length === 0 ? "patch.diff" : `patch-${results.length + 1}.diff`),
      oldPath: changeType === "renamed" ? oldPath : null,
      changeType,
      additions: parsed.additions,
      deletions: parsed.deletions,
      isBinary: isBinary || parsed.isBinary,
      hunks: parsed.hunks,
      rawPatch,
    });
  }
  return results;
}

export function normalizeDiffFiles(diffSummary: DiffSummary | null | undefined, rawDiff: string): ParsedDiffFile[] {
  const parsedFromRaw = parseUnifiedDiff(rawDiff);
  if (!diffSummary?.files?.length) return parsedFromRaw;
  const rawByPath = new Map(parsedFromRaw.map((item) => [item.path, item]));
  return diffSummary.files.map((file: DiffFileSummary) => {
    const rawPatch = file.patch?.trim() ? file.patch : rawByPath.get(file.path)?.rawPatch || "";
    const parsed = parseFilePatchHunks(rawPatch);
    return {
      path: file.path,
      oldPath: file.oldPath,
      changeType: file.changeType,
      additions: Number.isFinite(file.additions) ? file.additions : parsed.additions,
      deletions: Number.isFinite(file.deletions) ? file.deletions : parsed.deletions,
      isBinary: Boolean(file.isBinary || parsed.isBinary),
      hunks: parsed.hunks,
      rawPatch,
    };
  });
}

export function countFileLines(file: ParsedDiffFile): number {
  return file.hunks.reduce((sum, h) => sum + h.lines.length, 0);
}

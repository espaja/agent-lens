import { t, type Locale } from "../i18n/locale";

export interface AttemptDisplayInput {
  strike: number;
  kind?: string;
  maxStrikes?: number;
  verifyIndex?: number | null;
  rebaseIndex?: number | null;
  label?: string;
}

function resolveIndex(explicit: number | null | undefined, label: string | undefined): number {
  if (typeof explicit === "number" && explicit > 0) return Math.floor(explicit);
  const m = label?.match(/#\s*(\d+)/);
  const n = m ? Number.parseInt(m[1], 10) : 0;
  return Number.isFinite(n) && n > 0 ? n : 1;
}

export function formatAttempt(attempt: AttemptDisplayInput, locale?: Locale): string {
  const kind = (attempt.kind || "strike").toLowerCase();
  if (kind === "manual_verify") return t("bounty.attempt.verify", { n: resolveIndex(attempt.verifyIndex, attempt.label) }, locale);
  if (kind === "merge_rebase_gate") return t("bounty.attempt.rebase", { n: resolveIndex(attempt.rebaseIndex, attempt.label) }, locale);

  const oneBased = Math.max(1, (Number.isFinite(attempt.strike) ? Math.floor(attempt.strike) : 0) + 1);
  if (typeof attempt.maxStrikes === "number" && attempt.maxStrikes > 0) {
    const maxVal = Math.max(1, Math.floor(attempt.maxStrikes));
    return t("bounty.attempt.strikeOf", { n: Math.min(oneBased, maxVal), max: maxVal }, locale);
  }
  return t("bounty.attempt.strike", { n: oneBased }, locale);
}

export function plural(n: number, singular: string, pluralForm?: string): string {
  const count = Number.isFinite(n) ? n : 0;
  return `${count} ${Math.abs(count) === 1 ? singular : (pluralForm ?? `${singular}s`)}`;
}

export function cleanMarkdownLinks(text: string): string {
  if (!text) return "";
  return text
    .replace(/\[([^\]]+)\]\((file:\/\/[^)\s]*)(?:\)|$)/g, (_m, rawLabel: string, rawUrl: string) => {
      const label = rawLabel.trim();
      const lm = rawUrl.match(/#L(\d+)(?:-L?(\d+))?/i);
      const suffix = lm ? (lm[2] ? `:${lm[1]}-${lm[2]}` : `:${lm[1]}`) : "";
      if (label) return suffix && label.includes(":") ? label : `${label}${suffix}`;
      const base = rawUrl.replace(/#.*$/, "").split("/").filter(Boolean).pop() || rawUrl;
      return `${base}${suffix}`;
    })
    .replace(
      /file:\/\/\/[^\s)]+?\/([^/\s)#]+)(#L(\d+)(?:-L?(\d+))?)?/gi,
      (_m, base: string, _h: string | undefined, s: string | undefined, e: string | undefined) =>
        s ? (e ? `${base}:${s}-${e}` : `${base}:${s}`) : base,
    );
}

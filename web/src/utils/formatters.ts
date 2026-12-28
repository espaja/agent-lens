export function plural(n: number, singular: string, pluralForm?: string): string {
  const count = Number.isFinite(n) ? n : 0;
  return `${count}\u00A0${Math.abs(count) === 1 ? singular : (pluralForm ?? `${singular}s`)}`;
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

export function formatUtcMinute(iso?: string): string {
  const value = iso?.trim();
  if (!value) return "—";
  const time = new Date(value);
  if (!value.includes("T") || !Number.isFinite(+time)) return value;
  return time.toISOString().slice(0, 16).replace("T", " ") + " UTC";
}

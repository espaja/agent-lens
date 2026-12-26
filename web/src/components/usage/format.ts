import type { Locale } from "../../i18n/locale";
import type { UsageCurrency } from "../../types/usage";

const CURRENCY_SYMBOLS: Record<UsageCurrency, string> = {
  USD: "$",
  CNY: "¥",
  EUR: "€",
  JPY: "¥",
};

export function formatTokens(n: number | null | undefined): string {
  const val = Number(n ?? 0);
  if (!Number.isFinite(val) || val <= 0) return "0";
  if (val >= 1_000_000_000) return `${(val / 1_000_000_000).toFixed(2)}B`;
  if (val >= 1_000_000) return `${(val / 1_000_000).toFixed(val >= 100_000_000 ? 1 : 2)}M`;
  if (val >= 1_000) return `${(val / 1_000).toFixed(val >= 100_000 ? 0 : 1)}K`;
  return Math.round(val).toLocaleString();
}

export function formatCount(n: number | null | undefined): string {
  const val = Number(n ?? 0);
  if (!Number.isFinite(val)) return "0";
  return Math.round(val).toLocaleString();
}

export function formatCurrency(
  usd: number | null | undefined,
  currency: UsageCurrency,
  exchangeRates: Record<UsageCurrency, number>,
): string {
  const rawUsd = Number(usd ?? 0);
  if (!Number.isFinite(rawUsd)) return `${CURRENCY_SYMBOLS[currency]}0.00`;
  const fx = Number(exchangeRates?.[currency] ?? 1) || 1;
  const converted = rawUsd * fx;
  const sym = CURRENCY_SYMBOLS[currency] ?? "$";
  if (currency === "JPY") {
    return `${sym}${Math.round(converted).toLocaleString()}`;
  }
  if (converted > 0 && converted < 0.01) {
    return `${sym}${converted.toFixed(4)}`;
  }
  return `${sym}${converted.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

export function formatCountdown(seconds: number | null | undefined, locale: Locale): string {
  const zh = locale === "zh-CN";
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  if (seconds <= 0) return zh ? "已重置" : "now";
  const d = Math.floor(seconds / 86400);
  const h = Math.floor((seconds % 86400) / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  if (d > 0) return zh ? `${d}天\u00A0${h}小时` : `${d}d\u00A0${h}h`;
  if (h > 0) return zh ? `${h}小时\u00A0${m}分` : `${h}h\u00A0${m}m`;
  return zh ? `${Math.max(1, m)}分钟` : `${Math.max(1, m)}m`;
}

export function formatRemainingMinutes(minutes: number, locale: Locale): string {
  return formatCountdown(Math.max(0, minutes) * 60, locale);
}

export function formatLocalTimeShort(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

export function formatLocalDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  const mo = String(d.getMonth() + 1).padStart(2, "0");
  const da = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  return `${mo}-${da} ${hh}:${mm}:${ss}`;
}

export function agentDotClass(agent: string): string {
  if (agent === "antigravity") return "usg-dot usg-dot-ag";
  if (agent === "claude") return "usg-dot usg-dot-claude";
  if (agent === "codex") return "usg-dot usg-dot-codex";
  return "usg-dot usg-dot-pi";
}

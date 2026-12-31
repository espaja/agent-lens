import type { UsageCurrency, UsageMetricKey, UsageRangeKey } from "../../types/usage";
import type { UsageDetailTab } from "./UsageTables";

export const RANGE_OPTIONS = ["today", "24h", "7d", "14d", "30d", "all"] as const;
export const CURRENCIES = ["USD", "CNY", "EUR", "JPY"] as const;
const KEY = "backread-usage-prefs-v1";

interface Preferences {
  range: UsageRangeKey;
  currency?: UsageCurrency;
  metric?: UsageMetricKey;
  tab?: UsageDetailTab;
}

function storageFallback(err: unknown) {
  document.documentElement.dataset.usagePrefsFallback =
    err instanceof Error ? err.name : "storage_unavailable";
}

function stored(): Partial<Preferences> {
  try {
    const value = JSON.parse(window.localStorage.getItem(KEY) || "{}");
    return value && typeof value === "object" ? value : {};
  } catch (err) {
    storageFallback(err);
    return {};
  }
}

// Keep boot prefetch, in-app navigation and the mounted dashboard on one range.
export function readUsagePreferences(): Preferences {
  if (typeof window === "undefined") return { range: "7d" };
  const saved = stored();
  const params = new URLSearchParams(window.location.search);
  const range = RANGE_OPTIONS.find((key) => key === params.get("range"))
    ?? RANGE_OPTIONS.find((key) => key === saved.range) ?? "7d";
  const currency = CURRENCIES.find((key) => key === params.get("currency"))
    ?? CURRENCIES.find((key) => key === saved.currency);
  const tab = saved.tab && ["logs", "live", "calendar", "blocks", "pricing"].includes(saved.tab) ? saved.tab : "logs";
  const metric = saved.metric && ["cost", "tokens", "requests"].includes(saved.metric) ? saved.metric : "cost";
  return { ...saved, range, currency, tab, metric };
}

// Opening a menu bar link is temporary. Persist only explicit changes in this tab.
export function saveUsagePreference(change: Partial<Preferences>) {
  const url = new URL(window.location.href);
  for (const key of ["range", "currency"] as const) {
    if (key in change) url.searchParams.delete(key);
  }
  if (url.href !== window.location.href) window.history.replaceState(window.history.state, "", url);
  try {
    window.localStorage.setItem(KEY, JSON.stringify({ ...stored(), ...change }));
  } catch (err) {
    storageFallback(err);
  }
}

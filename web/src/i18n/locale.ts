import { useSyncExternalStore } from "react";
import type { ReadingArgs } from "./paired";
import { ATTENTION_EN } from "./dict/attention.en";
import { ATTENTION_ZH_CN } from "./dict/attention.zh-CN";
import { COMMON_EN } from "./dict/common.en";
import { COMMON_ZH_CN } from "./dict/common.zh-CN";
import { GOALS_EN } from "./dict/goals.en";
import { GOALS_ZH_CN } from "./dict/goals.zh-CN";
import { GUIDE_EN } from "./dict/guide.en";
import { GUIDE_ZH_CN } from "./dict/guide.zh-CN";
import { INTAKE_EN } from "./dict/intake.en";
import { INTAKE_ZH_CN } from "./dict/intake.zh-CN";
import { MANAGE_EN } from "./dict/manage.en";
import { MANAGE_ZH_CN } from "./dict/manage.zh-CN";
import { MATTERS_EN } from "./dict/matters.en";
import { MATTERS_ZH_CN } from "./dict/matters.zh-CN";
import { SESSIONS_EN } from "./dict/sessions.en";
import { SESSIONS_ZH_CN } from "./dict/sessions.zh-CN";
import { USAGE_EN } from "./dict/usage.en";
import { USAGE_ZH_CN } from "./dict/usage.zh-CN";

export type Locale = "en" | "zh-CN";
export const DEFAULT_LOCALE: Locale = "en";
export const LOCALE_STORAGE_KEY = "tp-lens-locale";

const DICTIONARIES: Record<Locale, Record<string, string>> = {
  en: { ...COMMON_EN, ...ATTENTION_EN, ...GOALS_EN, ...INTAKE_EN, ...MATTERS_EN, ...SESSIONS_EN, ...MANAGE_EN, ...GUIDE_EN, ...USAGE_EN },
  "zh-CN": { ...COMMON_ZH_CN, ...ATTENTION_ZH_CN, ...GOALS_ZH_CN, ...INTAKE_ZH_CN, ...MATTERS_ZH_CN, ...SESSIONS_ZH_CN, ...MANAGE_ZH_CN, ...GUIDE_ZH_CN, ...USAGE_ZH_CN },
};

export function normalizeLocale(raw: string | null | undefined): Locale | null {
  const cleaned = (raw || "").trim().toLowerCase();
  if (!cleaned) return null;
  if (cleaned === "zh" || cleaned === "zh-cn" || cleaned === "zh-hans" || cleaned.startsWith("zh-")) return "zh-CN";
  if (cleaned === "en" || cleaned.startsWith("en-")) return "en";
  return null;
}

function applyDocumentLang(locale: Locale): void {
  if (typeof document !== "undefined" && document.documentElement) document.documentElement.lang = locale;
}

function markStorageFallback(err: unknown): void {
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.dataset.localeStorageFallback = err instanceof Error ? err.name : "storage_unavailable";
  }
}

function readInitialLocale(): Locale {
  if (typeof window === "undefined") return DEFAULT_LOCALE;
  const urlLang = normalizeLocale(new URLSearchParams(window.location.search).get("lang"));
  if (urlLang) {
    applyDocumentLang(urlLang);
    return urlLang;
  }
  try {
    const resolved = normalizeLocale(window.localStorage?.getItem(LOCALE_STORAGE_KEY)) ?? DEFAULT_LOCALE;
    applyDocumentLang(resolved);
    return resolved;
  } catch (err) {
    markStorageFallback(err);
    applyDocumentLang(DEFAULT_LOCALE);
    return DEFAULT_LOCALE;
  }
}

let currentLocale: Locale = readInitialLocale();
const listeners = new Set<(locale: Locale) => void>();

export const getLocale = (): Locale => currentLocale;

export function setLocale(next: Locale): void {
  const resolved = normalizeLocale(next) ?? DEFAULT_LOCALE;
  const changed = resolved !== currentLocale;
  currentLocale = resolved;
  applyDocumentLang(resolved);
  if (typeof window !== "undefined") {
    try {
      window.localStorage?.setItem(LOCALE_STORAGE_KEY, resolved);
    } catch (err) {
      markStorageFallback(err);
    }
    const params = new URLSearchParams(window.location.search);
    if (params.has("lang")) {
      params.set("lang", resolved);
      const qs = params.toString();
      const nextUrl = `${window.location.pathname}${qs ? `?${qs}` : ""}${window.location.hash}`;
      if (nextUrl !== `${window.location.pathname}${window.location.search}${window.location.hash}`) {
        window.history.replaceState(window.history.state, "", nextUrl);
      }
    }
  }
  if (changed) listeners.forEach((fn) => fn(resolved));
}

export function subscribeLocale(listener: (locale: Locale) => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export const useLocale = (): Locale => useSyncExternalStore(subscribeLocale, getLocale, () => DEFAULT_LOCALE);

type ReadingMessages = typeof MATTERS_EN & typeof SESSIONS_EN;

export function t<const K extends string>(key: K, ...args: ReadingArgs<ReadingMessages, K, Locale>): string;
export function t(key: string, params?: Record<string, string | number>, localeOverride?: Locale): string {
  const dict = DICTIONARIES[localeOverride ?? currentLocale] ?? DICTIONARIES[DEFAULT_LOCALE];
  let out = dict[key] ?? DICTIONARIES.en[key] ?? key;
  if (params) {
    for (const [k, v] of Object.entries(params)) out = out.replace(new RegExp(`\\{${k}\\}`, "g"), String(v));
  }
  return out;
}

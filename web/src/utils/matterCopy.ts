import { ApiError } from "../api/client";
import { t, type Locale } from "../i18n/locale";
import type { MatterProfileItem, MatterTraceItem } from "../types/matters";

export function localized<T extends MatterProfileItem | MatterTraceItem>(value: T, locale: Locale): T {
  const result = { ...value };
  for (const [field, copy] of Object.entries(value.copy ?? {})) {
    if (copy && Object.hasOwn(value, field)) Object.assign(result, { [field]: copy[locale] });
  }
  return result;
}

export function matterError(error: unknown, locale: Locale): string {
  if (error instanceof ApiError) {
    if (error.code === "mock_only_read_only") return t("matters.notice.mockReadOnly", undefined, locale);
    if (error.code === "ERR_HUMAN_COPY_DRIFT") {
      const msg = error.serverMessage ?? "";
      return t(
        msg.includes("exceeds")
          ? "matters.error.length"
          : msg.includes("start with an action")
            ? "matters.error.action"
            : "matters.error.copy",
        undefined,
        locale,
      );
    }
    if (error.code === "ERR_INVALID_REF") return t("matters.drawer.noTurn", undefined, locale);
    if (error.code === "ERR_INVALID_URL") return t("matters.error.url", undefined, locale);
    if (error.code === "ERR_LINK_CYCLE") return t("matters.error.linkCycle", undefined, locale);
  }
  return t("matters.error.save", undefined, locale);
}

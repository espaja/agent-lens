import { t, type Locale } from "../i18n/locale";

export interface BilingualLabelProps {
  k: string;
  params?: Record<string, string | number>;
  locale: Locale;
  altKeys?: ReadonlyArray<string>;
  className?: string;
}

/**
 * Reserves the intrinsic max width across English and Simplified Chinese
 * (plus any alternate state keys such as Light/Dark or Refresh/Syncing)
 * using zero-height hidden sizer spans in a single-cell inline grid.
 * Prevents horizontal and vertical layout jitter during instant locale toggles.
 */
export function BilingualLabel({
  k,
  params,
  locale,
  altKeys,
  className,
}: BilingualLabelProps) {
  const keys = altKeys && altKeys.length > 0 ? altKeys : [k];
  const sizers: string[] = [];
  for (const key of keys) {
    const enVal = t(key, params, "en");
    const zhVal = t(key, params, "zh-CN");
    if (!sizers.includes(enVal)) sizers.push(enVal);
    if (!sizers.includes(zhVal)) sizers.push(zhVal);
  }

  return (
    <span className={className ? `bh-i18n-slot ${className}` : "bh-i18n-slot"}>
      <span className="bh-i18n-live">{t(k, params, locale)}</span>
      {sizers.map((sample) => (
        <span key={sample} className="bh-i18n-sizer" aria-hidden="true">
          {sample}
        </span>
      ))}
    </span>
  );
}

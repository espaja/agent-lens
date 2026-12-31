import { useEffect, useId, useRef, useState, type MouseEvent } from "react";
import { createPortal } from "react-dom";
import {
  CircleHelp,
  LayoutDashboard,
  ListChecks,
  MessagesSquare,
  Moon,
  Search,
  Settings,
  SlidersHorizontal,
  Sun,
  type LucideIcon,
} from "lucide-react";
import { hasUrlMockStateParam } from "../api/bootFetch";
import type { OverrideSource } from "../api/observabilityClient";
import { t, type Locale } from "../i18n/locale";
import type { TpTheme } from "../types/lens";
import {
  syncObservabilityConfig,
  trackAction,
  updateTelemetryPreference,
  useObservabilityConfig,
} from "../utils/observability";
import { useDialogSurface } from "./ui/useDialogSurface";
import { BilingualLabel } from "./BilingualLabel";

export type TopNavRoute = "overview" | "matters" | "sessions" | "manage" | "guide";

export interface BountyTopBarProps {
  activeRoute: TopNavRoute;
  onAsk?: () => void;
  onNavigate: (route: TopNavRoute) => void;
  theme: TpTheme;
  onChangeTheme: (next: TpTheme) => void;
  locale: Locale;
  onChangeLocale: (next: Locale) => void;
}

const PRIMARY_NAV_ITEMS: ReadonlyArray<{
  route: TopNavRoute;
  labelKey: string;
  href: string;
  icon: LucideIcon;
}> = [
  { route: "overview", icon: LayoutDashboard, labelKey: "common.nav.overview", href: "/" },
  { route: "matters", icon: ListChecks, labelKey: "common.nav.matters", href: "/matters" },
  { route: "sessions", icon: MessagesSquare, labelKey: "common.nav.sessions", href: "/sessions" },
  { route: "manage", icon: SlidersHorizontal, labelKey: "common.nav.manage", href: "/manage" },
];

export function BountyTopBar({
  activeRoute,
  onAsk,
  onNavigate,
  theme,
  onChangeTheme,
  locale,
  onChangeLocale,
}: BountyTopBarProps) {
  const zh = locale === "zh-CN";
  const [settings, setSettings] = useState(false);
  const preserveFeedbackOnCloseRef = useRef(false);
  const [telemetryFeedback, setTelemetryFeedback] = useState<
    | { kind: "save_failed" }
    | { kind: "overridden"; source: OverrideSource; effectiveEnabled: boolean }
    | null
  >(null);
  const obs = useObservabilityConfig();
  const preferences = useId();
  const { surfaceRef, backdropProps } = useDialogSurface({
    open: settings,
    onClose: () => setSettings(false),
  });
  const guideLabel = t("common.nav.guide", undefined, locale);
  const isGuideActive = activeRoute === "guide";

  const urlMock = hasUrlMockStateParam();

  useEffect(() => {
    if (!settings) {
      if (preserveFeedbackOnCloseRef.current) {
        preserveFeedbackOnCloseRef.current = false;
      } else {
        setTelemetryFeedback(null);
      }
      return;
    }
    if (!obs.configLoaded && !urlMock) {
      void syncObservabilityConfig();
    }
  }, [settings, obs.configLoaded, urlMock]);

  const telemetryLockedByMock = obs.mockOnly || obs.urlMockState || urlMock;
  const telemetryLockedByOverride = obs.telemetrySource === "cli" || obs.telemetrySource === "env";
  const telemetryDisabled = obs.saving || telemetryLockedByMock || telemetryLockedByOverride || !obs.configLoaded;

  const telemetryCaption = telemetryLockedByMock
    ? zh
      ? "示例模式下已停用，不写入任何本地文件。"
      : "Disabled in sample mode. No local files are written."
    : obs.telemetrySource === "cli"
      ? zh
        ? "由启动命令行参数控制；数据仅存本机，不上传。"
        : "Controlled by CLI flag. Stored locally only, never uploaded."
      : obs.telemetrySource === "env"
        ? zh
          ? "由环境变量控制；数据仅存本机，不上传。"
          : "Controlled by environment variable. Stored locally only, never uploaded."
        : zh
          ? "仅保存在本机日志目录，绝不向外部网络发送。"
          : "Stored locally only. Never sent over the network.";

  const handleToggleTelemetry = async (next: boolean) => {
    if (telemetryDisabled || obs.telemetryEnabled === next) return;
    setTelemetryFeedback(null);
    try {
      const res = await updateTelemetryPreference(next);
      if (res.overriddenFields.includes("telemetryEnabled")) {
        setTelemetryFeedback({
          kind: "overridden",
          source: res.config.telemetrySource,
          effectiveEnabled: res.config.telemetryEnabled,
        });
      }
    } catch {
      setTelemetryFeedback({ kind: "save_failed" });
    }
  };

  const telemetryFeedbackText = (() => {
    if (!telemetryFeedback) return null;
    if (telemetryFeedback.kind === "save_failed") {
      return zh ? "未能保存本地统计设置，请稍后重试。" : "Could not save telemetry setting. Please retry.";
    }
    const effective = telemetryFeedback.effectiveEnabled
      ? zh
        ? "开启"
        : "On"
      : zh
        ? "关闭"
        : "Off";
    const bySource =
      telemetryFeedback.source === "cli"
        ? zh
          ? "命令行参数"
          : "CLI flag"
        : zh
          ? "环境变量"
          : "environment variable";
    return zh
      ? `已写入配置文件，但当前运行受${bySource}覆盖（生效值：${effective}）。`
      : `Saved to settings.json, but overridden at runtime by ${bySource} (effective: ${effective}).`;
  })();

  const handleNavClick = (route: TopNavRoute) => (e: MouseEvent<HTMLAnchorElement>) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    setSettings(false);
    onNavigate(route);
  };

  return (
    <header data-slot="topbar" className="bh-topbar" aria-label={t("common.topbar.aria", undefined, locale)}>
      <div className="bh-topbar-left">
        <a href="/" className="bh-brand" aria-label="Backread" onClick={handleNavClick("overview")}>
          <svg width="24" height="24" viewBox="0 0 28 28" fill="currentColor" aria-hidden="true">
            <rect x="1" y="2" width="22" height="5.5" rx="2.75" />
            <path d="M4 11.25H11L8.4 14 11 16.75H4a2.75 2.75 0 1 1 0-5.5ZM14 11.25H24a2.75 2.75 0 1 1 0 5.5H14L11.4 14Z" />
            <rect x="1" y="20.5" width="18" height="5.5" rx="2.75" />
          </svg>
          <span className="bh-brand-text">{t("common.brand", undefined, locale)}</span>
        </a>
      </div>

      <nav className="bh-nav-group" aria-label={t("common.topbar.navAria", undefined, locale)}>
        {PRIMARY_NAV_ITEMS.map((item) => {
          const isActive = activeRoute === item.route;
          return (
            <a
              key={item.route}
              href={item.href}
              data-nav-tab={item.route}
              aria-current={isActive ? "page" : undefined}
              className={`bh-nav-tab${isActive ? " is-active" : ""}`}
              onClick={handleNavClick(item.route)}
            >
              <item.icon size={15} aria-hidden="true" />
              <BilingualLabel k={item.labelKey} locale={locale} />
            </a>
          );
        })}
      </nav>

      <div data-slot="topbar-controls" className="bh-topbar-right">
        {onAsk && (
          <button
            type="button"
            data-action="ask"
            className="bh-theme-toggle ask-trigger"
            onClick={onAsk}
            title={locale === "zh-CN" ? "查记录  /" : "Look up records  /"}
            aria-label={locale === "zh-CN" ? "查记录" : "Look up records"}
            aria-keyshortcuts="/"
          >
            <Search size={15} aria-hidden="true" />
            <span>{locale === "zh-CN" ? "查记录" : "Look up records"}</span>
            <kbd aria-hidden="true">/</kbd>
          </button>
        )}
        <button
          type="button"
          data-action="settings"
          className="bh-theme-toggle"
          aria-label={zh ? "设置" : "Settings"}
          title={zh ? "设置" : "Settings"}
          aria-haspopup="dialog"
          aria-controls={settings ? preferences : undefined}
          aria-expanded={settings}
          onClick={() => setSettings((open) => !open)}
        >
          <Settings size={16} aria-hidden="true" />
        </button>
        {settings &&
          createPortal(
            <div className="bh-preference-layer" {...backdropProps}>
              <div
                id={preferences}
                ref={surfaceRef}
                className="bh-preferences"
                role="dialog"
                aria-label={zh ? "设置" : "Settings"}
                tabIndex={-1}
              >
                <div className="bh-option-row">
                  <span>{zh ? "语言" : "Language"}</span>
                  <div
                    role="group"
                    className="bh-options"
                    aria-label={t("common.locale.aria", undefined, locale)}
                  >
                    {(["en", "zh-CN"] as const).map((loc) => (
                      <button
                        key={loc}
                        type="button"
                        lang={loc}
                        data-locale-btn={loc}
                        aria-pressed={locale === loc}
                        onClick={() => {
                          preserveFeedbackOnCloseRef.current = true;
                          onChangeLocale(loc);
                          trackAction("locale_change", loc);
                          setSettings(false);
                        }}
                      >
                        {loc === "en" ? "English" : "简体中文"}
                      </button>
                    ))}
                  </div>
                </div>
                <div className="bh-option-row">
                  <span>{zh ? "外观" : "Appearance"}</span>
                  <div role="group" className="bh-options" aria-label={zh ? "外观" : "Appearance"}>
                    {(["paper", "dark-film"] as const).map((option) => (
                      <button
                        key={option}
                        type="button"
                        data-theme-toggle={option}
                        aria-pressed={theme === option}
                        onClick={() => {
                          onChangeTheme(option);
                          trackAction("theme_change", option);
                          setSettings(false);
                        }}
                      >
                        {option === "paper" ? <Sun size={14} /> : <Moon size={14} />}
                        {t(
                          option === "paper" ? "common.theme.light" : "common.theme.dark",
                          undefined,
                          locale,
                        )}
                      </button>
                    ))}
                  </div>
                </div>
                <div className="bh-option-group">
                  <div className="bh-option-row">
                    <span>{zh ? "本地使用统计" : "Local telemetry"}</span>
                    <div
                      role="group"
                      className="bh-options"
                      aria-label={zh ? "本地使用统计" : "Local telemetry"}
                    >
                      <button
                        type="button"
                        data-telemetry-toggle="off"
                        aria-pressed={!obs.telemetryEnabled}
                        disabled={telemetryDisabled}
                        onClick={() => void handleToggleTelemetry(false)}
                      >
                        {zh ? "关闭" : "Off"}
                      </button>
                      <button
                        type="button"
                        data-telemetry-toggle="on"
                        aria-pressed={obs.telemetryEnabled}
                        disabled={telemetryDisabled}
                        onClick={() => void handleToggleTelemetry(true)}
                      >
                        {zh ? "开启" : "On"}
                      </button>
                    </div>
                  </div>
                  <p className="bh-option-note">{telemetryCaption}</p>
                  {telemetryFeedbackText && (
                    <p
                      role={telemetryFeedback?.kind === "save_failed" ? "alert" : "status"}
                      className={
                        telemetryFeedback?.kind === "save_failed" ? "bh-option-error" : "bh-option-note"
                      }
                    >
                      {telemetryFeedbackText}
                    </p>
                  )}
                </div>
              </div>
            </div>,
            document.body,
          )}
        <a
          href="/guide"
          data-nav-tab="guide"
          aria-current={isGuideActive ? "page" : undefined}
          aria-label={guideLabel}
          title={guideLabel}
          className={`bh-theme-toggle${isGuideActive ? " is-active-icon" : ""}`}
          onClick={handleNavClick("guide")}
        >
          <CircleHelp size={16} className="icon-shrink" aria-hidden="true" />
        </a>
      </div>
    </header>
  );
}

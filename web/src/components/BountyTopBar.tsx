import type { MouseEvent } from "react";
import { CircleHelp, MessageSquareText, Moon, Sun } from "lucide-react";
import { t, type Locale } from "../i18n/locale";
import type { TpTheme } from "../types/lens";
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

const PRIMARY_NAV_ITEMS: ReadonlyArray<{ route: TopNavRoute; labelKey: string; href: string }> = [
  { route: "overview", labelKey: "common.nav.overview", href: "/" },
  { route: "matters", labelKey: "common.nav.matters", href: "/matters" },
  { route: "sessions", labelKey: "common.nav.sessions", href: "/sessions" },
  { route: "manage", labelKey: "common.nav.manage", href: "/manage" },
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
  const isDark = theme === "dark-film";
  const guideLabel = t("common.nav.guide", undefined, locale);
  const isGuideActive = activeRoute === "guide";

  const handleNavClick = (route: TopNavRoute) => (e: MouseEvent<HTMLAnchorElement>) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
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
              <BilingualLabel k={item.labelKey} locale={locale} />
            </a>
          );
        })}
      </nav>

      <div data-slot="topbar-controls" className="bh-topbar-right">
        {onAsk && <button type="button" data-action="ask" className="bh-theme-toggle ask-trigger"
           onClick={onAsk} title={locale==="zh-CN" ? "问 Backread  /" : "Ask Backread  /"}
           aria-label={locale==="zh-CN" ? "问 Backread" : "Ask Backread"}>
           <MessageSquareText size={15}/><span>{locale==="zh-CN"?"提问":"Ask"}</span>
        </button>}
        <div className="bh-locale-switch" role="group" aria-label={t("common.locale.aria", undefined, locale)}>
          {(["en", "zh-CN"] as const).map((loc) => (
            <button
              key={loc}
              type="button"
              lang={loc}
              data-locale-btn={loc}
              aria-pressed={locale === loc}
              className={`bh-locale-btn${locale === loc ? " is-active" : ""}`}
              onClick={() => onChangeLocale(loc)}
            >
              {t(loc === "en" ? "common.lang.en" : "common.lang.zh", undefined, locale)}
            </button>
          ))}
        </div>
        <button
          type="button"
          data-theme-toggle={theme}
          aria-pressed={isDark}
          aria-label={t("common.theme.toggleAria", undefined, locale)}
          title={t("common.theme.toggleAria", undefined, locale)}
          className="bh-theme-toggle"
          onClick={() => onChangeTheme(isDark ? "paper" : "dark-film")}
        >
          {isDark ? (
            <Moon size={16} className="icon-shrink" aria-hidden="true" />
          ) : (
            <Sun size={16} className="icon-shrink" aria-hidden="true" />
          )}
        </button>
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

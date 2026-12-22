import type { MouseEvent } from "react";
import { Lock, Moon, Settings, Sun } from "lucide-react";
import { t, type Locale } from "../i18n/locale";
import type { BountyMetrics } from "../types/bounty";
import type { TpTheme } from "../types/lens";
import { formatMetricPercent } from "../utils/bountyProjection";
import { BilingualLabel } from "./BilingualLabel";

export type TopNavRoute = "bounties" | "matters" | "sessions" | "manage" | "guide";

export interface BountyTopBarProps {
  metrics: BountyMetrics;
  activeRoute: TopNavRoute;
  onNavigate: (route: TopNavRoute) => void;
  theme: TpTheme;
  onChangeTheme: (next: TpTheme) => void;
  locale: Locale;
  onChangeLocale: (next: Locale) => void;
}

const PRIMARY_NAV_ITEMS: ReadonlyArray<{ route: TopNavRoute; labelKey: string; href: string }> = [
  { route: "bounties", labelKey: "common.nav.bounties", href: "/" },
  { route: "matters", labelKey: "common.nav.matters", href: "/matters" },
  { route: "sessions", labelKey: "common.nav.sessions", href: "/sessions" },
];

export function BountyTopBar({
  metrics,
  activeRoute,
  onNavigate,
  theme,
  onChangeTheme,
  locale,
  onChangeLocale,
}: BountyTopBarProps) {
  const isDark = theme === "dark-film";
  const locked = Boolean(metrics.entryLocked) || metrics.revertRate > 0.1;
  const manageLabel = t("common.nav.manage", undefined, locale);
  const isManageActive = activeRoute === "manage";

  const handleNavClick = (route: TopNavRoute) => (e: MouseEvent<HTMLAnchorElement>) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    onNavigate(route);
  };

  return (
    <header data-slot="topbar" className="bh-topbar" aria-label={t("bounty.topbar.aria", undefined, locale)}>
      <div className="bh-topbar-left">
        <div className="bh-brand">
          <span className="bh-brand-mark" aria-hidden="true" />
          <span className="bh-brand-text">{t("common.brand", undefined, locale)}</span>
        </div>
        {locked && (
          <div
            role="status"
            data-metric="entry-locked"
            aria-label={t("bounty.topbar.metricsAria", undefined, locale)}
            title={t("bounty.metric.lockedTip", undefined, locale)}
          >
            <span className="bh-lock-indicator">
              <Lock size={11} className="icon-shrink" aria-hidden="true" />
              <span className="bh-lock-text">
                {t(
                  "bounty.metric.lockedBanner",
                  { rate: formatMetricPercent(metrics.revertRate, metrics.revertRatePct) },
                  locale,
                )}
              </span>
            </span>
          </div>
        )}
      </div>

      <nav className="bh-nav-group" aria-label={t("bounty.topbar.navAria", undefined, locale)}>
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
        <div className="bh-locale-switch" role="group" aria-label={t("common.locale.aria", undefined, locale)}>
          {(["en", "zh-CN"] as const).map((loc) => (
            <button
              key={loc}
              type="button"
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
            <Moon size={13} className="icon-shrink" aria-hidden="true" />
          ) : (
            <Sun size={13} className="icon-shrink" aria-hidden="true" />
          )}
        </button>
        <a
          href="/manage"
          data-nav-tab="manage"
          aria-current={isManageActive ? "page" : undefined}
          aria-label={manageLabel}
          title={manageLabel}
          className={`bh-theme-toggle${isManageActive ? " is-active-icon" : ""}`}
          onClick={handleNavClick("manage")}
        >
          <Settings size={13} className="icon-shrink" aria-hidden="true" />
        </a>
      </div>
    </header>
  );
}

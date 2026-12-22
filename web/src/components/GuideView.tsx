import { useCallback, useEffect, useRef, useState } from "react";
import { ArrowUpRight, Clock, Minus, ShieldAlert, XCircle } from "lucide-react";
import { t, useLocale } from "../i18n/locale";
import type { TopNavRoute } from "./BountyTopBar";

export interface GuideViewProps { onNavigate?: (route: TopNavRoute) => void; }
type GuideSectionId = "quick-start" | "diagnostics" | "config" | "advanced";

const GUIDE_SECTIONS: ReadonlyArray<{ id: GuideSectionId; labelKey: string }> = [
  { id: "quick-start", labelKey: "guide.section.quickStart" },
  { id: "diagnostics", labelKey: "guide.section.diagnostics" },
  { id: "config", labelKey: "guide.section.config" },
  { id: "advanced", labelKey: "guide.section.advanced" },
];
const QUICK_STEPS = [1, 2, 3, 4].map((n) => [`guide.quickStart.step${n}Title`, `guide.quickStart.step${n}Body`] as const);
const DIAG_CARDS = [
  { cls: "is-error", Icon: XCircle, title: "guide.diagnostics.errorTitle", desc: "guide.diagnostics.errorDesc" },
  { cls: "is-timeout", Icon: Clock, title: "guide.diagnostics.timeoutTitle", desc: "guide.diagnostics.timeoutDesc" },
  { cls: "is-permission", Icon: ShieldAlert, title: "guide.diagnostics.permissionTitle", desc: "guide.diagnostics.permissionDesc" },
  { cls: "is-benign", Icon: Minus, title: "guide.diagnostics.benignTitle", desc: "guide.diagnostics.benignDesc" },
] as const;
const CONFIG_ITEMS = ["skills", "rules", "hooks", "cleanup"].map((k) => [`guide.config.${k}Title`, `guide.config.${k}Body`] as const);
const ADVANCED_OPTS: ReadonlyArray<[string, string]> = [
  ["bounty.modal.mode", "bounty.modal.modeHint"], ["bounty.modal.engine", "guide.advanced.engineHint"],
  ["bounty.modal.policy", "bounty.modal.policyHint"], ["bounty.modal.maxStrikes", "bounty.modal.maxStrikesHint"],
  ["bounty.modal.idleTimeout", "bounty.modal.idleTimeoutHint"], ["bounty.modal.hardCeiling", "bounty.modal.hardCeilingHint"],
  ["bounty.dag.isolationMode", "bounty.modal.isolationHint"], ["bounty.dag.dependsOn", "bounty.modal.dependsOnHint"],
  ["guide.advanced.resumeSteerLabel", "guide.advanced.resumeSteerHint"],
];
const SHORTCUT_ROWS: ReadonlyArray<[string, string]> = [
  ["Cmd/Ctrl+K", "guide.kbd.quickLaunch"],
  ["n", "bounty.kbd.new"],
  ["Enter / Space", "guide.kbd.inspectCard"],
  ["?", "guide.kbd.openGuide"],
  ["Esc", "bounty.kbd.close"],
];

export function GuideView({ onNavigate }: GuideViewProps) {
  const locale = useLocale();
  const [activeSection, setActiveSection] = useState<GuideSectionId>("quick-start");
  const contentRef = useRef<HTMLDivElement | null>(null);
  const scrollRafRef = useRef<number | null>(null);
  const tx = (k: string) => t(k, undefined, locale);

  useEffect(() => () => { if (scrollRafRef.current !== null) window.cancelAnimationFrame(scrollRafRef.current); }, []);
  const handleJumpSection = (sectionId: GuideSectionId) => {
    setActiveSection(sectionId);
    contentRef.current?.querySelector<HTMLElement>(`[data-guide-section="${sectionId}"]`)?.scrollIntoView({ behavior: "auto", block: "start" });
  };
  const handleContentScroll = useCallback(() => {
    if (scrollRafRef.current !== null) return;
    scrollRafRef.current = window.requestAnimationFrame(() => {
      scrollRafRef.current = null;
      const c = contentRef.current;
      if (!c) return;
      const top = c.getBoundingClientRect().top;
      let current: GuideSectionId = "quick-start";
      for (const sec of GUIDE_SECTIONS) {
        const el = c.querySelector<HTMLElement>(`[data-guide-section="${sec.id}"]`);
        if (el && el.getBoundingClientRect().top - top <= 72) current = sec.id;
      }
      setActiveSection((prev) => (prev === current ? prev : current));
    });
  }, []);

  return (
    <section data-slot="guide-view" className="bh-view-shell guide-shell" aria-label={tx("guide.aria")}>
      <nav className="guide-nav" aria-label={tx("guide.navAria")}>
        {GUIDE_SECTIONS.map((sec) => (
          <button key={sec.id} type="button" data-guide-nav={sec.id} aria-current={activeSection === sec.id ? "location" : undefined} className={`guide-nav-btn${activeSection === sec.id ? " is-active" : ""}`} onClick={() => handleJumpSection(sec.id)}>
            {tx(sec.labelKey)}
          </button>
        ))}
      </nav>
      <div ref={contentRef} className="guide-content" onScroll={handleContentScroll}>
        <div className="guide-prose">
          <header className="guide-header"><h1 className="guide-h1">{tx("guide.title")}</h1><p className="guide-lead">{tx("guide.subtitle")}</p></header>
          <article className="guide-section" data-guide-section="quick-start">
            <div className="guide-section-head">
              <h2 className="guide-h2">{tx("guide.section.quickStart")}</h2>
              {onNavigate && (
                <button type="button" className="guide-jump-btn" data-guide-jump="bounties" onClick={() => onNavigate("bounties")}>
                  <span>{tx("guide.jump.focus")}</span>
                  <ArrowUpRight size={12} className="icon-shrink" aria-hidden="true" />
                </button>
              )}
            </div>
            <p className="guide-p">{tx("guide.quickStart.lead")}</p>
            <div className="guide-list">{QUICK_STEPS.map(([tk, bk]) => <div key={tk} className="guide-item"><h3 className="guide-h3">{tx(tk)}</h3><p className="guide-p">{tx(bk)}</p></div>)}</div>
          </article>
          <article className="guide-section" data-guide-section="diagnostics">
            <div className="guide-section-head">
              <h2 className="guide-h2">{tx("guide.section.diagnostics")}</h2>
              {onNavigate && (
                <button type="button" className="guide-jump-btn" data-guide-jump="sessions" onClick={() => onNavigate("sessions")}>
                  <span>{tx("guide.jump.sessions")}</span>
                  <ArrowUpRight size={12} className="icon-shrink" aria-hidden="true" />
                </button>
              )}
            </div>
            <p className="guide-p">{tx("guide.diagnostics.lead")}</p>
            <h3 className="guide-h3">{tx("guide.diagnostics.legendHeading")}</h3>
            <div className="guide-diag-grid">
              {DIAG_CARDS.map(({ cls, Icon, title, desc }) => (
                <div key={cls} className="guide-diag-card">
                  <span className={`diag-pill ${cls}`}><Icon size={13} aria-hidden="true" /><span>{tx(title)}</span></span>
                  <p className="guide-p">{tx(desc)}</p>
                </div>
              ))}
            </div>
            <div className="guide-item"><h3 className="guide-h3">{tx("guide.diagnostics.timelineTitle")}</h3><p className="guide-p">{tx("guide.diagnostics.timelineBody")}</p></div>
          </article>
          <article className="guide-section" data-guide-section="config">
            <div className="guide-section-head">
              <h2 className="guide-h2">{tx("guide.section.config")}</h2>
              {onNavigate && (
                <button type="button" className="guide-jump-btn" data-guide-jump="manage" onClick={() => onNavigate("manage")}>
                  <span>{tx("guide.jump.config")}</span>
                  <ArrowUpRight size={12} className="icon-shrink" aria-hidden="true" />
                </button>
              )}
            </div>
            <p className="guide-p">{tx("guide.config.lead")}</p>
            <div className="guide-list">{CONFIG_ITEMS.map(([tk, bk]) => <div key={tk} className="guide-item"><h3 className="guide-h3">{tx(tk)}</h3><p className="guide-p">{tx(bk)}</p></div>)}</div>
          </article>
          <article className="guide-section" data-guide-section="advanced">
            <h2 className="guide-h2">{tx("guide.section.advanced")}</h2><p className="guide-p">{tx("guide.advanced.lead")}</p>
            <h3 className="guide-h3">{tx("guide.advanced.optionsHeading")}</h3>
            <table className="guide-table">
              <thead><tr><th>{tx("guide.advanced.colOption")}</th><th>{tx("guide.advanced.colBehavior")}</th></tr></thead>
              <tbody>{ADVANCED_OPTS.map(([ok, hk]) => <tr key={ok}><td>{tx(ok)}</td><td>{tx(hk)}</td></tr>)}</tbody>
            </table>
            <h3 className="guide-h3">{tx("guide.advanced.shortcutsHeading")}</h3>
            <table className="guide-table">
              <thead><tr><th>{tx("guide.advanced.colKey")}</th><th>{tx("guide.advanced.colAction")}</th></tr></thead>
              <tbody>{SHORTCUT_ROWS.map(([k, lk]) => <tr key={k}><td><kbd className="guide-kbd">{k}</kbd></td><td>{tx(lk)}</td></tr>)}</tbody>
            </table>
          </article>
        </div>
      </div>
    </section>
  );
}

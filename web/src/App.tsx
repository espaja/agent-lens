import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useState,
  type FocusEvent,
  type PointerEvent,
} from "react";
import { prefetchManageInventory, prefetchSnapshot } from "./api/client";
import { prefetchMatters } from "./api/mattersClient";
import { Overview } from "./components/Overview";
import { BountyTopBar, type TopNavRoute } from "./components/BountyTopBar";
import type { ManageIntent, TpTheme } from "./types/lens";
import { t, normalizeLocale, setLocale, useLocale, type Locale } from "./i18n/locale";

const MattersView = lazy(() =>
  import("./components/MattersView").then((module) => ({ default: module.MattersView })),
);
const ReplayView = lazy(() =>
  import("./components/ReplayView").then((module) => ({ default: module.ReplayView })),
);
const IntakeView = lazy(() =>
  import("./components/intake/IntakeView").then((module) => ({ default: module.IntakeView })),
);
const ConversationArchive = lazy(() =>
  import("./components/ConversationArchive").then((module) => ({ default: module.ConversationArchive })),
);
const ManageView = lazy(() =>
  import("./components/ManageView").then((module) => ({ default: module.ManageView })),
);
const GuideView = lazy(() =>
  import("./components/GuideView").then((module) => ({ default: module.GuideView })),
);

export { setLocale, useLocale };
export type { Locale };

const THEME_STORAGE_KEY = "tp-lens-theme";

interface LocationState {
  pathname: string;
  search: string;
}

const ROUTE_PATHS: Record<TopNavRoute, string> = {
  overview: "/",
  matters: "/matters",
  sessions: "/sessions",
  manage: "/manage",
  guide: "/guide",
};

const readLocationState = (): LocationState =>
  typeof window === "undefined"
    ? { pathname: "/", search: "" }
    : { pathname: window.location.pathname || "/", search: window.location.search || "" };

const resolveRoute = (p: string): TopNavRoute => {
  const c = p.replace(/\/+$/, "") || "/";
  if (c === "/matters" || c.startsWith("/matters/")) return "matters";
  if (c === "/sessions" || c.startsWith("/sessions/")) return "sessions";
  if (c === "/manage" || c.startsWith("/manage/")) return "manage";
  if (c === "/guide" || c.startsWith("/guide/")) return "guide";
  return "overview";
};

function readInitialTheme(): TpTheme {
  if (typeof window === "undefined") return "paper";
  try {
    return window.localStorage?.getItem(THEME_STORAGE_KEY) === "dark-film" ? "dark-film" : "paper";
  } catch (err) {
    if (typeof document !== "undefined") {
      document.documentElement.dataset.themeStorageFallback =
        err instanceof Error ? err.name : "storage_unavailable";
    }
    return "paper";
  }
}

function buildRouteUrl(
  route: TopNavRoute,
  opts: {
    mockState: string | null;
    lang?: string | null;
    sessionId?: string | null;
    diagnose?: boolean;
    event?: string;
    reading?: { ref: string; revision: string };
    turn?: number | null;
    matterCode?: string | null;
    matterView?: "intake" | null;
  },
): string {
  const params = new URLSearchParams();
  const add = (k: string, v?: string | null) => {
    if (v && v.trim()) params.set(k, v.trim());
  };
  if (route === "sessions") {
    add("session", opts.sessionId);
    if (opts.diagnose) params.set("diagnose", "1");
    add("event", opts.event);
    add("ref", opts.reading?.ref);
    add("revision", opts.reading?.revision);
    if (typeof opts.turn === "number" && Number.isFinite(opts.turn) && opts.turn > 0) {
      params.set("turn", String(Math.floor(opts.turn)));
    }
  } else if (route === "matters") {
    add("view", opts.matterView);
    add("matter", opts.matterCode);
  }
  add("mockState", opts.mockState);
  add("lang", opts.lang);
  const qs = params.toString();
  return qs ? `${ROUTE_PATHS[route]}?${qs}` : ROUTE_PATHS[route];
}

function scheduleIdleTask(fn: () => void, timeoutMs = 400): () => void {
  if (typeof window === "undefined") return () => undefined;
  const win = window as Window & {
    requestIdleCallback?: (cb: () => void, o?: { timeout: number }) => number;
    cancelIdleCallback?: (id: number) => void;
  };
  if (typeof win.requestIdleCallback === "function") {
    const id = win.requestIdleCallback(fn, { timeout: timeoutMs });
    return () => {
      win.cancelIdleCallback?.(id);
    };
  }
  const timer = window.setTimeout(fn, 0);
  return () => window.clearTimeout(timer);
}

const readTrimParam = (search: string, key: string): string | null => {
  const v = new URLSearchParams(search).get(key)?.trim();
  return v || null;
};

const parseTurnParam = (search: string): number | null => {
  const raw = readTrimParam(search, "turn");
  if (!raw || !/^\d+$/.test(raw)) return null;
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 ? n : null;
};

export function App() {
  const locale = useLocale();
  const [theme, setTheme] = useState<TpTheme>(readInitialTheme);
  const [loc, setLoc] = useState<LocationState>(readLocationState);
  const [manageIntent, setManageIntent] = useState<ManageIntent | null>(null);
  const [sessionsRefreshTick, setSessionsRefreshTick] = useState(0);

  const activeRoute = useMemo(() => resolveRoute(loc.pathname), [loc.pathname]);
  useEffect(() => {
    document.title = "Backread · " + t(`common.nav.${activeRoute}`, undefined, locale);
  }, [activeRoute, locale]);
  const { mockState, langParam, sessionFilter, turnFilter, matterFilter } = useMemo(
    () => ({
      mockState: readTrimParam(loc.search, "mockState"),
      langParam: normalizeLocale(readTrimParam(loc.search, "lang")) === "zh-CN" ? "zh-CN" : null,
      sessionFilter: readTrimParam(loc.search, "session"),
      turnFilter: parseTurnParam(loc.search),
      matterFilter: readTrimParam(loc.search, "matter"),
    }),
    [loc.search],
  );

  useEffect(() => {
    const isDark = theme === "dark-film";
    document.documentElement.classList.toggle("dark-film", isDark);
    document.documentElement.dataset.theme = isDark ? "dark" : "light";
    try {
      window.localStorage?.setItem(THEME_STORAGE_KEY, theme);
    } catch (err) {
      document.documentElement.dataset.themeStorageFallback =
        err instanceof Error ? err.name : "storage_unavailable";
    }
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content", isDark ? "#111110" : "#FAF9F6");
  }, [theme]);

  useEffect(() => {
    const onPop = () => {
      const nextLoc = readLocationState();
      setLoc(nextLoc);
      const popLang = normalizeLocale(readTrimParam(nextLoc.search, "lang"));
      if (popLang) setLocale(popLang);
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  const handleChangeLocale = useCallback((next: Locale) => {
    setLocale(next);
    if (typeof window !== "undefined") setLoc(readLocationState());
  }, []);

  const prefetchRouteData = useCallback(
    (route: TopNavRoute) => {
      if (route === "matters") {
        void prefetchMatters(mockState, true);
      } else if (route === "sessions" && mockState) {
        void prefetchSnapshot({ includeSystem: true, mockState });
      } else if (route === "manage") {
        void prefetchManageInventory();
      }
    },
    [mockState],
  );

  useEffect(() => {
    return scheduleIdleTask(() => {
      if (activeRoute !== "matters" && activeRoute !== "overview") void prefetchMatters(mockState, true);
      if (mockState && activeRoute !== "sessions") void prefetchSnapshot({ includeSystem: true, mockState });
    });
  }, [activeRoute, mockState]);

  const prefetchTarget = useCallback(
    (target: EventTarget | null) => {
      const route =
        target instanceof Element
          ? target.closest<HTMLElement>("[data-nav-tab]")?.getAttribute("data-nav-tab")
          : null;
      if (
        route === "overview" ||
        route === "matters" ||
        route === "sessions" ||
        route === "manage" ||
        route === "guide"
      ) {
        prefetchRouteData(route);
      }
    },
    [prefetchRouteData],
  );

  const sourceRef = readTrimParam(loc.search, "ref");
  const revision = readTrimParam(loc.search, "revision");
  const reading = sourceRef || revision ? { ref: sourceRef ?? "", revision: revision ?? "" } : undefined;

  const navigate = useCallback(
    (
      route: TopNavRoute,
      opts?: {
        sessionId?: string | null;
        diagnose?: boolean;
        event?: string;
        reading?: { ref: string; revision: string };
        turn?: number | null;
        matterCode?: string | null;
        matterView?: "intake" | null;
      },
    ) => {
      const nextUrl = buildRouteUrl(route, { mockState, lang: langParam, ...opts });
      if (nextUrl !== `${window.location.pathname}${window.location.search}`) {
        if (opts?.reading && window.history.state?.fromReading && window.location.pathname === "/sessions") {
          window.history.replaceState(window.history.state, "", nextUrl);
        } else {
          window.history.pushState(
            { route, fromReading: Boolean(opts?.reading && window.location.pathname === "/") },
            "",
            nextUrl,
          );
        }
      }
      setLoc(readLocationState());
    },
    [mockState, langParam],
  );

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || e.key !== "?") return;
      const target = e.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable)
      ) {
        return;
      }
      if (document.querySelector('[role="dialog"], .bh-modal-backdrop, .tp-sheet-backdrop')) {
        return;
      }
      e.preventDefault();
      navigate("guide");
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [navigate]);

  return (
    <div
      className="al-shell"
      data-route={activeRoute}
      onPointerOver={(e: PointerEvent<HTMLDivElement>) => prefetchTarget(e.target)}
      onFocus={(e: FocusEvent<HTMLDivElement>) => prefetchTarget(e.target)}
    >
      <BountyTopBar
        activeRoute={activeRoute}
        onNavigate={(r) => navigate(r)}
        theme={theme}
        onChangeTheme={setTheme}
        locale={locale}
        onChangeLocale={handleChangeLocale}
      />
      <main className="al-stage">
        <Suspense
          fallback={
            <div className="state-panel" role="status">
              {t("common.status.loading")}
            </div>
          }
        >
          {activeRoute === "overview" && (
            <section className="bh-shell">
              <div className="bh-stage">
                <Overview
                  mockState={mockState}
                  onMatter={(matterCode) => navigate("matters", { matterCode })}
                  onSession={(sessionId, diagnose, event, turn, citation) =>
                    navigate("sessions", { sessionId, diagnose, event, turn, reading: citation })
                  }
                />
              </div>
            </section>
          )}
          {activeRoute === "matters" &&
            (new URLSearchParams(loc.search).has("replay") && !mockState ? (
              <ReplayView onExit={() => navigate("matters")} />
            ) : new URLSearchParams(loc.search).get("view") === "intake" ? (
              <IntakeView mockState={mockState} onExitToMatters={() => navigate("matters")} />
            ) : (
              <MattersView
                mockState={mockState}
                initialMatterCode={matterFilter}
                onClearInitialMatter={() => navigate("matters")}
                onSelectMatter={(matterCode) => navigate("matters", { matterCode })}
                onOpenIntake={() => navigate("matters", { matterView: "intake" })}
                onJumpToSessionTurn={(sessionId, turnIndex) =>
                  navigate("sessions", { sessionId, turn: turnIndex ?? null })
                }
              />
            ))}
          {activeRoute === "sessions" && (
            <ConversationArchive
              eventFocus={readTrimParam(loc.search, "event")}
              diagnose={readTrimParam(loc.search, "diagnose") === "1"}
              mockState={mockState}
              sessionFilter={sessionFilter}
              turnFilter={turnFilter}
              refreshTick={sessionsRefreshTick}
              onClearFilter={() => navigate("sessions")}
              reading={reading}
              onBackToReading={() => {
                if (window.history.state?.fromReading) window.history.back();
                else navigate("overview");
              }}
              onChooseTurn={(sessionId, turn) => navigate("sessions", { sessionId, turn, reading })}
              onJumpToManage={(intent) => {
                setManageIntent(intent);
                navigate("manage");
              }}
              onJumpToMatter={(code) => navigate("matters", { matterCode: code ?? null })}
            />
          )}
          {activeRoute === "manage" && (
            <ManageView
              active={true}
              escapeSuppressed={false}
              refreshTick={0}
              intent={manageIntent}
              onConsumeIntent={() => setManageIntent(null)}
              onMutated={() => setSessionsRefreshTick((n) => n + 1)}
              onBackToCockpit={() => navigate("overview")}
            />
          )}
          {activeRoute === "guide" && <GuideView onNavigate={(r) => navigate(r)} />}
        </Suspense>
      </main>
    </div>
  );
}

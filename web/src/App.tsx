import {
  startTransition,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type FocusEvent,
  type PointerEvent,
} from "react";
import {
  advanceNavToken,
  clearBootFetches,
  clearCommitStaging,
  hasUrlMockStateParam,
  raceShort,
  startNavHandoffFetch,
} from "./api/bootFetch";
import type { MatterPlace } from "./components/MattersView";
import type { ActivityPlace } from "./components/OverviewActivity";
import type { AskState } from "./components/ask/AskWorkspace";
import { readUsagePreferences } from "./components/usage/preferences";
import type { UsagePlace } from "./components/usage/UsageDashboard";
import { useDialogSurface } from "./components/ui/useDialogSurface";
import { ObservabilityErrorBoundary } from "./components/ui/ObservabilityErrorBoundary";
import { BountyTopBar, type TopNavRoute } from "./components/BountyTopBar";
import type { ManageIntent, TpTheme } from "./types/lens";
import { t, getLocale, normalizeLocale, setLocale, useLocale, type Locale } from "./i18n/locale";
import { initObservability, trackAction, trackRouteView } from "./utils/observability";
import {
  areRouteChunksLoaded,
  resolveOverviewMode,
  type ActivityFilter,
  type OverviewMode,
  cancelPendingPostSettlePreload,
  preloadRoute,
  resolveRoute,
  resolveRouteChunkKeys,
  useRouteChunkState,
  type RouteChunkKey,
} from "./routeRegistry";

export { setLocale, useLocale };
export type { Locale };

const THEME_STORAGE_KEY = "tp-lens-theme";

type SessionOrigin = "home" | "review" | "usage" | "activity";

interface LocationState {
  sessionOrigin?: SessionOrigin;
  matterVisit?: string;
  usageVisit?: string;
  activityVisit?: string;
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
    : {
        pathname: window.location.pathname || "/",
        search: window.location.search || "",
        matterVisit: window.history.state?.matterVisit,
        usageVisit: window.history.state?.usageVisit,
        activityVisit: window.history.state?.activityVisit,
        sessionOrigin: window.history.state?.sessionOrigin,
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
    rawMockState?: string | null;
    lang?: string | null;
    sessionId?: string | null;
    runView?: boolean;
    diagnose?: boolean;
    event?: string;
    attention?: string;
    clearing?: string;
    reading?: { ref: string; revision: string };
    turn?: number | "latest" | null;
    matterCode?: string | null;
    matterView?: "intake" | null;
    overviewMode?: OverviewMode;
    activityFilter?: ActivityFilter;
  },
): string {
  const params = new URLSearchParams();
  const add = (k: string, v?: string | null) => {
    if (v && v.trim()) params.set(k, v.trim());
  };
  if (route === "overview") {
    if (opts.overviewMode === "activity") add("filter", opts.activityFilter);
    if (opts.overviewMode !== "ask" || opts.rawMockState != null || opts.mockState) add("view", opts.overviewMode);
  } else if (route === "sessions") {
    add("session", opts.sessionId);
    if (opts.runView) add("view", "run");
    if (opts.diagnose) params.set("diagnose", "1");
    add("event", opts.event);
    add("attention", opts.attention);
    add("clearing", opts.clearing);
    add("ref", opts.reading?.ref);
    add("revision", opts.reading?.revision);
    if (opts.turn === "latest" && !opts.reading) params.set("turn", "latest");
    if (typeof opts.turn === "number" && Number.isFinite(opts.turn) && opts.turn > 0) {
      params.set("turn", String(Math.floor(opts.turn)));
    }
  } else if (route === "matters") {
    add("view", opts.matterView);
    add("matter", opts.matterCode);
  }
  if (opts.rawMockState !== undefined && opts.rawMockState !== null) {
    params.set("mockState", opts.rawMockState);
  } else {
    add("mockState", opts.mockState);
  }
  add("lang", opts.lang);
  const qs = params.toString();
  return qs ? `${ROUTE_PATHS[route]}?${qs}` : ROUTE_PATHS[route];
}

const readTrimParam = (search: string, key: string): string | null => {
  const v = new URLSearchParams(search).get(key)?.trim();
  return v || null;
};

function invalidAttentionLink(search: string) {
  const params = new URLSearchParams(search);
  if (!params.has("attention") && !params.has("clearing")) return false;
  const exact = (key: string) => params.getAll(key).length === 1 ? params.get(key)! : "";
  const digest = /^[0-9a-f]{40}$/;
  return !exact("session").trim() || !/^[1-9]\d*$/.test(exact("turn")) || !digest.test(exact("attention")) ||
    (params.has("clearing") && !digest.test(exact("clearing"))) ||
    ["ref", "revision", "mockState", "diagnose", "event"].some((key) => params.has(key));
}

export function App() {
  const locale = useLocale();
  const [theme, setTheme] = useState<TpTheme>(readInitialTheme);
  // Keep the most recent source visit in this tab only. History gets an opaque
  // key, never the search text, expanded content or unsaved matter drafts.
  const matterOrigin = useRef<{ key: string; session: string; place: MatterPlace } | null>(null);
  const usageOrigin = useRef<{ key: string; place: UsagePlace } | null>(null);
  const activityOrigin = useRef<{ key: string; place: ActivityPlace } | null>(null);
  const [loc, setLoc] = useState<LocationState>(readLocationState);
  const [tabRoute, setTabRoute] = useState<TopNavRoute>(() => resolveRoute(readLocationState().pathname));
  const [manageIntent, setManageIntent] = useState<ManageIntent | null>(() =>
    tabRoute === "manage" && new URLSearchParams(loc.search).get("view") === "checkup" ? { tab: "health" } : null,
  );
  const [sessionsRefreshTick, setSessionsRefreshTick] = useState(0);
  const navSeqRef = useRef(0);
  const localeChanged = useRef(false);
  const pendingCommitTokenRef = useRef(0);

  // Flush staged handoffs synchronously right AFTER the newly mounted child route
  // has committed (and its useState + useLayoutEffect have consumed them) — 0 ms
  // post-mount retention AND 0 duplicate SPA API fetches!
  useLayoutEffect(() => {
    const tok = pendingCommitTokenRef.current;
    if (tok) {
      pendingCommitTokenRef.current = 0;
      clearCommitStaging(tok);
    }
  }, [loc]);

  const activeRoute = useMemo(() => resolveRoute(loc.pathname), [loc.pathname]);
  const activeRouteRef = useRef<TopNavRoute>(activeRoute);
  const themeRef = useRef<TpTheme>(theme);
  const prevTrackedViewRef = useRef<string | null>(null);
  activeRouteRef.current = activeRoute;
  themeRef.current = theme;

  useEffect(() => {
    setTabRoute(activeRoute);
  }, [activeRoute]);

  useEffect(() => {
    return initObservability({
      getRoute: () => activeRouteRef.current,
      getLocale: () => getLocale(),
      getTheme: () => themeRef.current,
    });
  }, []);

  useEffect(() => {
    document.title = "Backread · " + t(`common.nav.${tabRoute}`, undefined, locale);
  }, [tabRoute, locale]);

  const {
    mockState,
    rawMockState,
    langParam,
    sessionFilter,
    turnFilter,
    matterFilter,
    isReplay,
    isIntake,
  } = useMemo(() => {
    const params = new URLSearchParams(loc.search);
    const hasMs = params.has("mockState");
    const rawMs = hasMs ? (params.get("mockState") ?? "") : null;
    const ms = rawMs?.trim() || null;
    const rawLang = params.get("lang")?.trim() || null;
    const normLang = normalizeLocale(rawLang);
    const rawTurn = params.get("turn")?.trim() || null;
    const parsedTurn =
      rawTurn && /^\d+$/.test(rawTurn) && Number(rawTurn) > 0 ? Number(rawTurn) : null;
    return {
      mockState: ms,
      rawMockState: rawMs,
      langParam: normLang ?? rawLang,
      sessionFilter: params.getAll("session").length === 1 ? params.get("session")?.trim() || null : null,
      turnFilter: parsedTurn,
      matterFilter: params.get("matter")?.trim() || null,
      isReplay: params.has("replay") && !ms,
      isIntake: params.get("view")?.trim() === "intake",
    };
  }, [loc.search]);

  const overviewMode = resolveOverviewMode(loc.search);
  const home = activeRoute === "overview" && overviewMode === "ask";

  useEffect(() => {
    const viewKey = activeRoute === "overview" ? `overview:${overviewMode}` : activeRoute;
    const prev = prevTrackedViewRef.current;
    if (prev !== viewKey) {
      const fromRoute = prev ? prev.split(":")[0] : undefined;
      prevTrackedViewRef.current = viewKey;
      trackRouteView(activeRoute, fromRoute, activeRoute === "overview" ? overviewMode : undefined);
    }
  }, [activeRoute, overviewMode]);
  const askState = useRef<AskState | null>(null);
  const [askSelection, setAskSelection] = useState<string | null>(null);
  const [asking, setAsking] = useState(false);
  const closeAsk = useCallback(() => setAsking(false), []);
  const askDialog = useDialogSurface({open: asking, onClose: closeAsk});
  const askChunk = useRouteChunkState(asking ? "ask" : null);
  const QuestionView = askChunk.Component;
  const activeChunkKey: RouteChunkKey = useMemo(() => {
    if (home) return "ask";
    if (activeRoute === "matters") {
      if (isReplay) return "replay";
      if (isIntake) return "intake";
      return "matters";
    }
    return activeRoute;
  }, [home, activeRoute, isReplay, isIntake]);

  const {
    Component: ActiveViewComponent,
    error: activeChunkError,
    retry: retryActiveChunk,
  } = useRouteChunkState(activeChunkKey);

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
      setAsking(false);
      navSeqRef.current += 1;
      const popSeq = navSeqRef.current;
      advanceNavToken();
      clearBootFetches();
      cancelPendingPostSettlePreload();
      // A language chosen in this tab should survive Back to an earlier link.
      if (localeChanged.current) {
        const url = new URL(window.location.href);
        if (url.searchParams.has("lang") && url.searchParams.get("lang") !== getLocale()) {
          url.searchParams.set("lang", getLocale());
          window.history.replaceState(window.history.state, "", url);
        }
      }
      const nextLoc = readLocationState();
      const nextRoute = resolveRoute(nextLoc.pathname);
      setTabRoute(nextRoute);
      void preloadRoute(nextRoute, nextLoc.search);
      startTransition(() => {
        if (popSeq !== navSeqRef.current) return;
        setLoc(nextLoc);
      });
      const popLang = normalizeLocale(readTrimParam(nextLoc.search, "lang"));
      if (popLang) setLocale(popLang);
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  const handleChangeLocale = useCallback((next: Locale) => {
    localeChanged.current = true;
    setLocale(next);
    if (typeof window !== "undefined") setLoc(readLocationState());
  }, []);

  const prefetchRouteData = useCallback(
    (route: TopNavRoute) => {
      void preloadRoute(route, mockState ? `?mockState=${encodeURIComponent(mockState)}` : "");
    },
    [mockState],
  );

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
  const reading = useMemo(
    () => (sourceRef || revision ? { ref: sourceRef ?? "", revision: revision ?? "" } : undefined),
    [sourceRef, revision],
  );

  const navigate = useCallback(
    (
      route: TopNavRoute,
      opts?: {
        sessionId?: string | null;
        runView?: boolean;
        sessionOrigin?: SessionOrigin;
        diagnose?: boolean;
        event?: string;
        attention?: string;
        clearing?: string;
        reading?: { ref: string; revision: string };
        turn?: number | "latest" | null;
        matterCode?: string | null;
        matterView?: "intake" | null;
        matterVisit?: string;
        overviewMode?: OverviewMode;
        activityFilter?: ActivityFilter;
      },
    ) => {
      setAsking(false);
      const nextUrl = buildRouteUrl(route, { mockState, rawMockState, lang: langParam, ...opts });
      const currentUrl = `${window.location.pathname}${window.location.search}`;
      // Re-clicking the already-active URL/route must not trigger unconsumed handoff fetches
      if (
        (nextUrl === currentUrl && route === tabRoute) ||
        (!opts && route === activeRoute && route === tabRoute && (route === "manage" || route === "guide"))
      ) {
        return;
      }
      clearBootFetches();
      cancelPendingPostSettlePreload();
      const navToken = advanceNavToken();
      if (nextUrl !== currentUrl) {
        const recovered = opts?.attention && !opts.clearing && window.location.pathname === "/sessions" &&
          new URLSearchParams(window.location.search).get("attention") === opts.attention &&
          new URLSearchParams(window.location.search).has("clearing");
        const sameSource = route === "sessions" && window.location.pathname === "/sessions" &&
          matterOrigin.current && matterOrigin.current.key === window.history.state?.matterVisit &&
          matterOrigin.current.session === opts?.sessionId;
        const source = window.history.state?.sessionOrigin;
        const pagingFromSource = route === "sessions" && window.location.pathname === "/sessions" &&
          (source === "activity" || (["review", "usage"].includes(source) && !!opts?.turn)) &&
          !!opts?.sessionId && !opts.sessionOrigin && readTrimParam(window.location.search, "session") === opts.sessionId;
        if (recovered || sameSource || pagingFromSource || (opts?.reading && window.history.state?.fromReading && window.location.pathname === "/sessions")) {
          window.history.replaceState(window.history.state, "", nextUrl);
        } else {
          window.history.pushState(
            { route, sessionOrigin: opts?.sessionOrigin, matterVisit: opts?.matterVisit, fromReading: Boolean(opts?.reading && window.location.pathname === "/") },
            "",
            nextUrl,
          );
        }
      }
      const nextLoc = readLocationState();
      const seq = ++navSeqRef.current;
      const chunkKeys = resolveRouteChunkKeys(nextLoc.pathname, nextLoc.search);
      const chunksReady = areRouteChunksLoaded(chunkKeys);

      // Kick strictly nav-bound in-flight fetches in parallel with any chunk loading
      let dataPromise: Promise<unknown> | null = null;
      if (!mockState && !hasUrlMockStateParam(nextLoc.search)) {
        const view = resolveOverviewMode(nextLoc.search);
        if (route === "overview" && view !== "ask") {
          const requests = [];
          if (activeRoute !== "overview" || home)
            requests.push(startNavHandoffFetch("/api/checkup?view=summary", navToken));
          if (view === "usage") {
            const range = readUsagePreferences().range;
            requests.push(startNavHandoffFetch(`/api/usage?range=${range}&limit=50`, navToken));
          } else if (view === "activity") {
            void startNavHandoffFetch("/api/bridge/capabilities", navToken);
            for (const url of ["/api/activity", "/api/attention", "/api/matters"])
              requests.push(startNavHandoffFetch(url, navToken));
          } else {
            requests.push(startNavHandoffFetch("/api/recent-work?view=reading", navToken));
          }
          dataPromise = Promise.all(requests);
        } else if (route === "matters" && activeChunkKey !== "matters" && !opts?.matterView) {
          void startNavHandoffFetch("/api/matters/playbooks", navToken);
          dataPromise = startNavHandoffFetch("/api/matters", navToken);
        } else if (route === "sessions" && activeRoute !== "sessions" && !opts?.diagnose && !opts?.reading) {
          // The mounted archive already owns its index and links while moving
          // between a review, its transcript, and run details.
          void startNavHandoffFetch("/api/matters", navToken);
          void startNavHandoffFetch("/api/replay/links", navToken);
          dataPromise = startNavHandoffFetch("/api/conversations?q=&app=&system=0&offset=0", navToken);
        } else if (route === "manage") {
          void startNavHandoffFetch("/api/manage/usage-telemetry", navToken);
          dataPromise = Promise.all([
            startNavHandoffFetch("/api/manage/inventory?usage=0", navToken),
            startNavHandoffFetch("/api/checkup?view=summary", navToken),
          ]);
        }
      }

      if (route === "sessions" && opts?.sessionId) {
        trackAction("session_open", opts.sessionOrigin || "direct");
      } else if (route === "matters" && opts?.matterView === "intake") {
        trackAction("intake_open");
      } else if (route === "matters" && opts?.matterCode) {
        trackAction("matter_open");
      } else if (route === "matters" && new URLSearchParams(nextLoc.search).has("replay")) {
        trackAction("replay_open");
      }

      // Guardrail 5: update active tab & aria-current IMMEDIATELY before view swap
      setTabRoute(route);

      if (chunksReady && !dataPromise) {
        pendingCommitTokenRef.current = navToken;
        startTransition(() => {
          if (seq !== navSeqRef.current) return;
          setLoc(nextLoc);
        });
        return;
      }

      const chunkPromise = chunksReady
        ? Promise.resolve()
        : preloadRoute(route, nextLoc.search);
      const waitTarget = dataPromise ? Promise.all([chunkPromise, dataPromise]) : chunkPromise;

      void raceShort(waitTarget, 45).then(() => {
        if (seq !== navSeqRef.current) return;
        pendingCommitTokenRef.current = navToken;
        if (areRouteChunksLoaded(chunkKeys)) {
          setLoc(nextLoc);
        } else {
          startTransition(() => {
            if (seq !== navSeqRef.current) return;
            setLoc(nextLoc);
          });
        }
      });
    },
    [mockState, rawMockState, langParam, activeRoute, activeChunkKey, tabRoute, home],
  );

  const selectMode = useCallback((overviewMode: OverviewMode, activityFilter?: ActivityFilter) => {
    navigate("overview", { overviewMode, activityFilter });
  }, [navigate]);
  const focusAsk = useRef(false);
  const openAsk = useCallback(() => {
    if (home) document.querySelector<HTMLTextAreaElement>(".ask-form textarea")?.focus();
    else if (activeRoute === "overview") {
      focusAsk.current = true;
      navigate("overview", { overviewMode: "ask" });
    } else setAsking(true);
  }, [activeRoute, home, navigate]);
  useEffect(() => {
    if (!focusAsk.current || !ActiveViewComponent) return;
    if (home) document.querySelector<HTMLTextAreaElement>(".ask-form textarea")?.focus();
    focusAsk.current = false;
  }, [home, ActiveViewComponent]);

  const handleOverviewMatter = useCallback(
    (matterCode?: string) => navigate("matters", { matterCode }),
    [navigate],
  );
  const handleOverviewSession = useCallback(
    (
      sessionId?: string,
      diagnose?: boolean,
      event?: string,
      turn?: number | "latest",
      citation?: { ref: string; revision: string },
      attention?: string,
      clearing?: string,
    ) => navigate("sessions", { sessionId, diagnose, event, turn, reading: citation, attention, clearing }),
    [navigate],
  );
  const openFromHome = useCallback((sessionId?: string) => {
    navigate("sessions", { sessionId, sessionOrigin: sessionId ? "home" : undefined });
  }, [navigate]);
  const openFromActivity = useCallback((place: ActivityPlace, turn?: number) => {
    const key = String(performance.timeOrigin + performance.now());
    activityOrigin.current = { key, place };
    window.history.replaceState({ ...window.history.state, activityVisit: key }, "");
    navigate("sessions", { sessionId: place.id, turn, sessionOrigin: "activity" });
  }, [navigate]);
  const openFromUsage = useCallback((sessionId: string, place: UsagePlace, turn?: "latest") => {
    const key = String(performance.timeOrigin + performance.now());
    usageOrigin.current = { key, place };
    window.history.replaceState({ ...window.history.state, usageVisit: key }, "");
    navigate("sessions", { sessionId, turn, sessionOrigin: "usage" });
  }, [navigate]);
  const openReviewDetail = useCallback((sessionId: string, destination: number | "run") => {
    navigate("sessions", {
      sessionId, sessionOrigin: "review", runView: destination === "run",
      turn: destination === "run" ? undefined : destination,
    });
  }, [navigate]);
  const handleOverviewCheckup = useCallback(() => {
    setManageIntent({ tab: "health" });
    navigate("manage");
  }, [navigate]);
  const handleExitToMatters = useCallback(() => navigate("matters"), [navigate]);
  const handleSelectMatter = useCallback(
    (matterCode: string) => navigate("matters", { matterCode }),
    [navigate],
  );
  const handleOpenIntake = useCallback(
    () => navigate("matters", { matterView: "intake" }),
    [navigate],
  );
  const place = loc.matterVisit && loc.matterVisit === matterOrigin.current?.key
    ? matterOrigin.current.place : undefined;
  const backToMatter = place && sessionFilter === matterOrigin.current?.session
    ? () => window.history.back() : undefined;
  const handleJumpToSessionTurn = useCallback(
    (sessionId: string, turnIndex: number | null | undefined, place: MatterPlace) => {
      const key = String(performance.timeOrigin + performance.now());
      matterOrigin.current = { key, session: sessionId, place };
      window.history.replaceState({ ...window.history.state, matterVisit: key }, "");
      navigate("sessions", { sessionId, turn: turnIndex ?? null, matterVisit: key });
    },
    [navigate],
  );
  const handleClearSessionFilter = useCallback(() => navigate("sessions"), [navigate]);
  const handleBackToReading = useCallback(() => {
    if (window.history.state?.fromReading) window.history.back();
    else navigate("overview", { overviewMode: "recent" });
  }, [navigate]);
  const handleChooseTurn = useCallback(
    (sessionId: string, turn?: number) => navigate("sessions", { sessionId, turn, reading }),
    [navigate, reading],
  );
  const handleJumpToManage = useCallback(
    (intent: ManageIntent) => {
      setManageIntent(intent);
      navigate("manage");
    },
    [navigate],
  );
  const handleJumpToMatter = useCallback(
    (code?: string | null) => navigate("matters", { matterCode: code ?? null }),
    [navigate],
  );
  const handleConsumeManageIntent = useCallback(() => setManageIntent(null), []);
  const handleManageMutated = useCallback(() => setSessionsRefreshTick((n) => n + 1), []);
  const handleBackToCockpit = useCallback(() => navigate("overview"), [navigate]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || !["?", "/"].includes(e.key)) return;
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
      if (document.querySelector('[role="dialog"], .bh-modal-backdrop')) {
        return;
      }
      e.preventDefault();
      if (e.key === "/") openAsk();
      else navigate("guide");
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [navigate, openAsk]);

  const loadingFallback = activeChunkError ? (
    <div className="state-panel" role="alert">
      <p>{locale === "zh-CN" ? "视图加载失败，请重试。" : "Could not load this view. Please retry."}</p>
      <button type="button" className="mt-btn" onClick={retryActiveChunk}>
        {t("common.action.retry", undefined, locale)}
      </button>
    </div>
  ) : (
    <div className="state-panel" role="status">
      {t("common.status.loading", undefined, locale)}
    </div>
  );

  const errorBoundaryResetKey = useMemo(() => {
    const params = new URLSearchParams(loc.search);
    params.delete("lang");
    const qs = params.toString();
    return qs ? `${loc.pathname}?${qs}` : loc.pathname;
  }, [loc.pathname, loc.search]);

  return (
    <div
      className="al-shell"
      data-route={tabRoute}
      onPointerOver={(e: PointerEvent<HTMLDivElement>) => prefetchTarget(e.target)}
      onFocus={(e: FocusEvent<HTMLDivElement>) => prefetchTarget(e.target)}
    >
      <BountyTopBar
        activeRoute={tabRoute}
        onAsk={activeRoute === "overview" ? undefined : asking ? closeAsk : openAsk}
        onNavigate={(r) => r === "overview" ? selectMode("ask") : navigate(r)}
        theme={theme}
        onChangeTheme={setTheme}
        locale={locale}
        onChangeLocale={handleChangeLocale}
      />
      <main className="al-stage">
        <ObservabilityErrorBoundary resetKey={errorBoundaryResetKey} locale={locale}>
        {activeRoute === "overview" ? (
          <section className="bh-shell">
            <div className={home ? "br-ask-stage" : "bh-stage"}>
              {!ActiveViewComponent ? loadingFallback : home ? (
                <ActiveViewComponent key={sessionFilter || "home"} sessionId={sessionFilter}
                  onBrowse={selectMode}
                  onOpenSession={openFromHome}
                  saved={!sessionFilter && readTrimParam(loc.search, "view") !== "run" ? askState : undefined} direct={readTrimParam(loc.search,"view")==="run"} />
              ) : (
                <ActiveViewComponent
                  viewMode={overviewMode}
                  activityVisit={{
                    onOpen: openFromActivity,
                    saved: loc.activityVisit && loc.activityVisit === activityOrigin.current?.key
                      ? activityOrigin.current.place : undefined,
                  }}
                  usageVisit={{
                    onOpenSession: openFromUsage,
                    saved: loc.usageVisit && loc.usageVisit === usageOrigin.current?.key
                      ? usageOrigin.current.place : undefined,
                  }}
                  mockState={mockState}
                  onMatter={handleOverviewMatter}
                  onSession={handleOverviewSession}
                  onSessionContext={setAskSelection}
                  onOpenCheckup={handleOverviewCheckup}
                />
              )}
            </div>
          </section>
        ) : !ActiveViewComponent ? loadingFallback : activeChunkKey === "replay" ? (
          <ActiveViewComponent onExit={handleExitToMatters} />
        ) : activeChunkKey === "intake" ? (
          <ActiveViewComponent mockState={mockState} onExitToMatters={handleExitToMatters} />
        ) : activeChunkKey === "matters" ? (
          <ActiveViewComponent
            mockState={mockState}
            initialMatterCode={matterFilter}
            restorePlace={place}
            onClearInitialMatter={handleExitToMatters}
            onSelectMatter={handleSelectMatter}
            onOpenIntake={handleOpenIntake}
            onJumpToSessionTurn={handleJumpToSessionTurn}
          />
        ) : activeChunkKey === "sessions" && invalidAttentionLink(loc.search) ? (
          <div className="state-panel" role="alert">
            <p>{locale === "zh-CN" ? "请求链接不完整或有冲突，无法核实原轮次。" :
              "The request link is incomplete or conflicting. The original turn couldn’t be verified."}</p>
            <a className="mt-btn" href={"/?view=activity&" +
              (new URLSearchParams(loc.search).has("clearing") ? "panel=cleared&" : "") + "lang=" + locale}>
              {locale === "zh-CN" ? "返回注意力队列" : "Back to Attention"}
            </a>
          </div>
        ) : activeChunkKey === "sessions" ? (
          <ActiveViewComponent
            key={readTrimParam(loc.search, "attention") ? [sessionFilter, turnFilter, readTrimParam(loc.search, "attention"),
              readTrimParam(loc.search, "clearing")].join("|") : "sessions"}
            eventFocus={readTrimParam(loc.search, "event")}
            diagnose={readTrimParam(loc.search, "diagnose") === "1"}
            mockState={mockState}
            sessionFilter={sessionFilter}
            turnFilter={turnFilter}
            attentionId={!reading ? readTrimParam(loc.search, "attention") : null}
            clearingId={!reading ? readTrimParam(loc.search, "clearing") : null}
            onRecovered={handleOverviewSession}
            latestTurn={!reading && readTrimParam(loc.search, "turn") === "latest"}
            refreshTick={sessionsRefreshTick}
            onClearFilter={handleClearSessionFilter}
            reading={reading}
            onBackToReading={handleBackToReading}
            onBackToMatter={backToMatter}
            onChooseTurn={handleChooseTurn}
            onOpenReviewDetail={openReviewDetail}
            sessionOrigin={loc.sessionOrigin}
            runView={!reading && readTrimParam(loc.search, "view") === "run" && !turnFilter}
            onSessionContext={setAskSelection}
            onJumpToManage={handleJumpToManage}
            onJumpToMatter={backToMatter
              ? (code: string) => code === place?.selectedCode ? backToMatter() : handleJumpToMatter(code)
              : handleJumpToMatter}
          />
        ) : activeChunkKey === "manage" ? (
          <ActiveViewComponent
            active={true}
            escapeSuppressed={asking}
            refreshTick={0}
            intent={manageIntent}
            onConsumeIntent={handleConsumeManageIntent}
            onMutated={handleManageMutated}
            onBackToCockpit={handleBackToCockpit}
          />
        ) : activeChunkKey === "guide" ? (
          <ActiveViewComponent onNavigate={navigate} />
        ) : null}
        </ObservabilityErrorBoundary>
        {asking && <div ref={askDialog.surfaceRef} className="ask-layer" tabIndex={-1} role="dialog" aria-modal="true"
          aria-label={locale==="zh-CN"?"问 Backread":"Ask Backread"}>
          {QuestionView ? <QuestionView sessionId={activeRoute==="sessions" ? sessionFilter ?? askSelection : askSelection} onExit={closeAsk} context={activeRoute}/> :
            askChunk.error ? <button className="mt-btn" type="button" onClick={askChunk.retry}>{t("common.action.retry",undefined,locale)}</button> :
            <p role="status">{t("common.status.loading",undefined,locale)}</p>}
        </div>}
      </main>
    </div>
  );
}

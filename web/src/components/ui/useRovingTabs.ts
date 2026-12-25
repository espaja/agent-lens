import { useCallback, useId, useRef } from "react";
import type { KeyboardEvent as ReactKeyboardEvent } from "react";

export interface UseRovingTabsOptions<T extends string> {
  tabs: readonly T[];
  activeTab: T | null;
  onSelect: (tab: T) => void;
  idPrefix?: string;
  hasPanel?: boolean;
}

export interface RovingTabProps {
  id: string;
  role: "tab";
  "aria-selected": boolean;
  "aria-controls": string | undefined;
  tabIndex: number;
  ref: (el: HTMLButtonElement | null) => void;
  onFocus: () => void;
  onKeyDown: (e: ReactKeyboardEvent<HTMLButtonElement>) => void;
}

export interface RovingPanelProps {
  id: string;
  role: "tabpanel";
  "aria-labelledby": string;
}

export interface UseRovingTabsResult<T extends string> {
  tablistProps: {
    role: "tablist";
    onKeyDown: (e: ReactKeyboardEvent<HTMLElement>) => void;
  };
  getTabId: (tab: T) => string;
  getPanelId: (tab: T) => string;
  tabId: (tab: T) => string;
  panelId: (tab: T) => string;
  getTabProps: (tab: T, opts?: { hasPanel?: boolean }) => RovingTabProps;
  getPanelProps: (tab: T) => RovingPanelProps;
}

function sanitizeIdPart(raw: string): string {
  return raw.replace(/[^a-zA-Z0-9_-]/g, "_");
}

export function useRovingTabs<T extends string>({
  tabs,
  activeTab,
  onSelect,
  idPrefix,
  hasPanel = true,
}: UseRovingTabsOptions<T>): UseRovingTabsResult<T> {
  const reactId = useId();
  const baseId = idPrefix ? `${idPrefix}-${reactId}` : `tabs-${reactId}`;
  const tabRefs = useRef<Map<T, HTMLButtonElement>>(new Map());
  const lastFocusedRef = useRef<T | null>(null);

  const getTabId = useCallback(
    (tab: T) => `${baseId}-tab-${sanitizeIdPart(tab)}`,
    [baseId],
  );

  const getPanelId = useCallback(
    (tab: T) => `${baseId}-panel-${sanitizeIdPart(tab)}`,
    [baseId],
  );

  const focusAndSelect = useCallback(
    (target: T) => {
      lastFocusedRef.current = target;
      onSelect(target);
      const btn = tabRefs.current.get(target);
      if (btn) {
        btn.focus();
      } else {
        requestAnimationFrame(() => {
          tabRefs.current.get(target)?.focus();
        });
      }
    },
    [onSelect],
  );

  const navigateFromIndex = useCallback(
    (e: ReactKeyboardEvent<HTMLElement>, currentIdx: number) => {
      if (tabs.length === 0) return;

      let nextIdx = -1;
      if (e.key === "ArrowRight") {
        nextIdx = (currentIdx + 1) % tabs.length;
      } else if (e.key === "ArrowLeft") {
        nextIdx = (currentIdx - 1 + tabs.length) % tabs.length;
      } else if (e.key === "Home") {
        nextIdx = 0;
      } else if (e.key === "End") {
        nextIdx = tabs.length - 1;
      } else {
        return;
      }

      e.preventDefault();
      e.stopPropagation();
      const target = tabs[nextIdx];
      if (target !== undefined) {
        focusAndSelect(target);
      }
    },
    [tabs, focusAndSelect],
  );

  const handleTablistKeyDown = useCallback(
    (e: ReactKeyboardEvent<HTMLElement>) => {
      if (tabs.length === 0) return;

      const currentEl = document.activeElement;
      let currentIdx = -1;
      for (let i = 0; i < tabs.length; i += 1) {
        if (tabRefs.current.get(tabs[i]) === currentEl) {
          currentIdx = i;
          break;
        }
      }
      if (currentIdx === -1 && activeTab !== null) {
        currentIdx = tabs.indexOf(activeTab);
      }
      if (currentIdx === -1) {
        currentIdx = 0;
      }

      navigateFromIndex(e, currentIdx);
    },
    [tabs, activeTab, navigateFromIndex],
  );

  const effectiveTabStop: T | null =
    (activeTab !== null && tabs.includes(activeTab) ? activeTab : null) ??
    (lastFocusedRef.current !== null && tabs.includes(lastFocusedRef.current)
      ? lastFocusedRef.current
      : null) ??
    tabs[0] ??
    null;

  const getTabProps = useCallback(
    (tab: T, opts?: { hasPanel?: boolean }): RovingTabProps => {
      const isSelected = activeTab === tab;
      const controlsPanel = (opts?.hasPanel ?? hasPanel) && isSelected;
      return {
        id: getTabId(tab),
        role: "tab",
        "aria-selected": isSelected,
        "aria-controls": controlsPanel ? getPanelId(tab) : undefined,
        tabIndex: effectiveTabStop === tab ? 0 : -1,
        ref: (el: HTMLButtonElement | null) => {
          if (el) {
            tabRefs.current.set(tab, el);
          } else {
            tabRefs.current.delete(tab);
          }
        },
        onFocus: () => {
          lastFocusedRef.current = tab;
        },
        onKeyDown: (e: ReactKeyboardEvent<HTMLButtonElement>) => {
          const idx = tabs.indexOf(tab);
          if (idx >= 0) {
            navigateFromIndex(e, idx);
          }
        },
      };
    },
    [activeTab, effectiveTabStop, hasPanel, tabs, getTabId, getPanelId, navigateFromIndex],
  );

  const getPanelProps = useCallback(
    (tab: T): RovingPanelProps => ({
      id: getPanelId(tab),
      role: "tabpanel",
      "aria-labelledby": getTabId(tab),
    }),
    [getPanelId, getTabId],
  );

  return {
    tablistProps: {
      role: "tablist",
      onKeyDown: handleTablistKeyDown,
    },
    getTabId,
    getPanelId,
    tabId: getTabId,
    panelId: getPanelId,
    getTabProps,
    getPanelProps,
  };
}

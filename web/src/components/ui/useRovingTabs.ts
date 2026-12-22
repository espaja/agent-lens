import { useCallback, useId, useRef } from "react";
import type { KeyboardEvent as ReactKeyboardEvent } from "react";

export interface UseRovingTabsOptions<T extends string> {
  tabs: readonly T[];
  activeTab: T | null;
  onSelect: (tab: T) => void;
  idPrefix?: string;
}

export interface RovingTabProps {
  id: string;
  role: "tab";
  "aria-selected": boolean;
  "aria-controls": string;
  tabIndex: number;
  ref: (el: HTMLButtonElement | null) => void;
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
  getTabProps: (tab: T) => RovingTabProps;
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
}: UseRovingTabsOptions<T>): UseRovingTabsResult<T> {
  const reactId = useId();
  const baseId = idPrefix ? `${idPrefix}-${reactId}` : `tabs-${reactId}`;
  const tabRefs = useRef<Map<T, HTMLButtonElement>>(new Map());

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

  const handleKeyDown = useCallback(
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
    [tabs, activeTab, focusAndSelect],
  );

  const tabbableTab =
    activeTab !== null && tabs.includes(activeTab) ? activeTab : (tabs[0] ?? null);

  const getTabProps = useCallback(
    (tab: T): RovingTabProps => ({
      id: getTabId(tab),
      role: "tab",
      "aria-selected": activeTab === tab,
      "aria-controls": getPanelId(tab),
      tabIndex: tabbableTab === tab ? 0 : -1,
      ref: (el: HTMLButtonElement | null) => {
        if (el) {
          tabRefs.current.set(tab, el);
        } else {
          tabRefs.current.delete(tab);
        }
      },
    }),
    [activeTab, tabbableTab, getTabId, getPanelId],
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
      onKeyDown: handleKeyDown,
    },
    getTabId,
    getPanelId,
    getTabProps,
    getPanelProps,
  };
}

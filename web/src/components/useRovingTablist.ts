import { useCallback, useId, useRef, useState } from "react";
import type { FocusEvent, KeyboardEvent } from "react";

export interface UseRovingTablistOptions<T extends string> {
  tabs: readonly T[];
  activeTab: T | null;
  onSelect: (tab: T) => void;
  idPrefix?: string;
}

export interface RovingTabProps {
  id: string;
  role: "tab";
  tabIndex: 0 | -1;
  "aria-selected": boolean;
  "aria-controls": string | undefined;
  ref: (el: HTMLButtonElement | null) => void;
  onKeyDown: (e: KeyboardEvent<HTMLButtonElement>) => void;
  onFocus: (e: FocusEvent<HTMLButtonElement>) => void;
}

export interface RovingTabPanelProps {
  id: string;
  role: "tabpanel";
  "aria-labelledby": string;
}

function sanitizeIdPart(raw: string): string {
  return raw.replace(/[^a-zA-Z0-9_-]/g, "_");
}

export function useRovingTablist<T extends string>({
  tabs,
  activeTab,
  onSelect,
  idPrefix,
}: UseRovingTablistOptions<T>) {
  const reactId = useId();
  const baseId = idPrefix ? `${idPrefix}-${reactId}` : `tablist-${reactId}`;
  const tabRefs = useRef<Map<T, HTMLButtonElement | null>>(new Map());
  const [lastFocusedTab, setLastFocusedTab] = useState<T | null>(null);

  const focusableTab: T | null =
    activeTab !== null && tabs.includes(activeTab)
      ? activeTab
      : lastFocusedTab !== null && tabs.includes(lastFocusedTab)
        ? lastFocusedTab
        : (tabs[0] ?? null);

  const tabId = useCallback(
    (tab: T) => `${baseId}-tab-${sanitizeIdPart(tab)}`,
    [baseId],
  );

  const panelId = useCallback(
    (tab: T) => `${baseId}-panel-${sanitizeIdPart(tab)}`,
    [baseId],
  );

  const focusTab = useCallback((tab: T) => {
    setLastFocusedTab(tab);
    const el = tabRefs.current.get(tab);
    if (el) {
      el.focus();
    }
  }, []);

  const getTabProps = useCallback(
    (
      tab: T,
      options?: {
        hasPanel?: boolean;
        isSelected?: boolean;
      },
    ): RovingTabProps => {
      const isSelected = options?.isSelected ?? activeTab === tab;
      const hasPanel = options?.hasPanel ?? isSelected;

      return {
        id: tabId(tab),
        role: "tab",
        tabIndex: focusableTab === tab ? 0 : -1,
        "aria-selected": isSelected,
        "aria-controls": hasPanel ? panelId(tab) : undefined,
        ref: (el: HTMLButtonElement | null) => {
          if (el) {
            tabRefs.current.set(tab, el);
          } else {
            tabRefs.current.delete(tab);
          }
        },
        onFocus: () => {
          setLastFocusedTab(tab);
        },
        onKeyDown: (e: KeyboardEvent<HTMLButtonElement>) => {
          if (tabs.length === 0) return;
          const currentIndex = tabs.indexOf(tab);
          if (currentIndex < 0) return;

          let nextIndex: number | null = null;
          if (e.key === "ArrowRight") {
            nextIndex = (currentIndex + 1) % tabs.length;
          } else if (e.key === "ArrowLeft") {
            nextIndex = (currentIndex - 1 + tabs.length) % tabs.length;
          } else if (e.key === "Home") {
            nextIndex = 0;
          } else if (e.key === "End") {
            nextIndex = tabs.length - 1;
          }

          if (nextIndex === null) return;
          e.preventDefault();
          const nextTab = tabs[nextIndex];
          setLastFocusedTab(nextTab);
          onSelect(nextTab);
          const nextEl = tabRefs.current.get(nextTab);
          if (nextEl) {
            nextEl.focus();
          }
        },
      };
    },
    [activeTab, focusableTab, onSelect, panelId, tabId, tabs],
  );

  const getPanelProps = useCallback(
    (tab: T): RovingTabPanelProps => ({
      id: panelId(tab),
      role: "tabpanel",
      "aria-labelledby": tabId(tab),
    }),
    [panelId, tabId],
  );

  return {
    tabId,
    panelId,
    focusTab,
    getTabProps,
    getPanelProps,
  };
}

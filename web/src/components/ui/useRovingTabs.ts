import { useId, useRef, type KeyboardEvent } from "react";

export interface UseRovingTabsOptions<T extends string> {
  tabs: readonly T[];
  activeTab: T | null;
  onSelect: (tab: T) => void;
  hasPanel?: boolean;
}

export function useRovingTabs<T extends string>({
  tabs,
  activeTab,
  onSelect,
  hasPanel = true,
}: UseRovingTabsOptions<T>) {
  const baseId = useId();
  const refs = useRef<Map<T, HTMLButtonElement | null>>(new Map());
  const lastFocusedRef = useRef<T | null>(null);

  const tabId = (tab: T) => `${baseId}-tab-${tab}`;
  const panelId = (tab: T) => `${baseId}-panel-${tab}`;

  const effectiveTabStop: T | null =
    (activeTab && tabs.includes(activeTab) ? activeTab : null) ??
    (lastFocusedRef.current && tabs.includes(lastFocusedRef.current) ? lastFocusedRef.current : null) ??
    tabs[0] ??
    null;

  const focusTab = (tab: T) => {
    lastFocusedRef.current = tab;
    refs.current.get(tab)?.focus();
  };

  const focusAndSelect = (next: T) => {
    lastFocusedRef.current = next;
    onSelect(next);
    refs.current.get(next)?.focus();
  };

  const getTabProps = (tab: T, opts?: { hasPanel?: boolean; isSelected?: boolean }) => {
    const isSelected = opts?.isSelected ?? activeTab === tab;
    const controlsPanel = (opts?.hasPanel ?? hasPanel) && isSelected;
    return {
      ref: (el: HTMLButtonElement | null) => {
        if (el) refs.current.set(tab, el);
        else refs.current.delete(tab);
      },
      id: tabId(tab),
      role: "tab" as const,
      "aria-selected": isSelected,
      "aria-controls": controlsPanel ? panelId(tab) : undefined,
      tabIndex: effectiveTabStop === tab ? 0 : -1,
      onFocus: () => {
        lastFocusedRef.current = tab;
      },
      onKeyDown: (e: KeyboardEvent<HTMLButtonElement>) => {
        if (tabs.length === 0) return;
        const idx = tabs.indexOf(tab);
        if (idx < 0) return;
        if (e.key === "ArrowRight") {
          e.preventDefault();
          focusAndSelect(tabs[(idx + 1) % tabs.length]);
        } else if (e.key === "ArrowLeft") {
          e.preventDefault();
          focusAndSelect(tabs[(idx - 1 + tabs.length) % tabs.length]);
        } else if (e.key === "Home") {
          e.preventDefault();
          focusAndSelect(tabs[0]);
        } else if (e.key === "End") {
          e.preventDefault();
          focusAndSelect(tabs[tabs.length - 1]);
        }
      },
    };
  };

  const getPanelProps = (tab: T) => ({
    id: panelId(tab),
    role: "tabpanel" as const,
    "aria-labelledby": tabId(tab),
  });

  return { getTabProps, getPanelProps, focusTab, tabId, panelId };
}

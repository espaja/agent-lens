import { useEffect, useLayoutEffect, useRef, type MouseEvent as ReactMouseEvent, type RefObject } from "react";

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "area[href]",
  "button:not([disabled])",
  "input:not([disabled]):not([type='hidden'])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  "summary",
  "[tabindex]:not([tabindex='-1'])",
  "[contenteditable='true']",
].join(",");

const ACTIVE_DIALOG_STACK: symbol[] = [];

function isElementVisible(el: HTMLElement): boolean {
  if (el.hidden || el.getAttribute("aria-hidden") === "true" || el.closest("[inert]")) return false;
  const closedDetails = el.closest("details:not([open])");
  if (closedDetails) {
    const directSummary = closedDetails.querySelector(":scope > summary");
    if (el !== directSummary && !directSummary?.contains(el)) return false;
  }
  const style = window.getComputedStyle(el);
  return style.display !== "none" && style.visibility !== "hidden";
}

function getFocusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
    (el) => el.tabIndex >= 0 && isElementVisible(el),
  );
}

function isInPersistentTopbar(node: EventTarget | null): boolean {
  return node instanceof HTMLElement && Boolean(node.closest('[data-slot="topbar"]'));
}

export interface UseDialogSurfaceOptions {
  open: boolean;
  onClose: () => void;
  canClose?: boolean;
  escapeDisabled?: boolean;
  initialFocusRef?: RefObject<HTMLElement | null>;
  contentKey?: string | number | null;
  onBeforeEscape?: () => boolean;
  onBeforeBackdropDismiss?: () => boolean;
}

export function useDialogSurface<T extends HTMLElement = HTMLDivElement>({
  open,
  onClose,
  canClose = true,
  escapeDisabled = false,
  initialFocusRef,
  contentKey,
  onBeforeEscape,
  onBeforeBackdropDismiss,
}: UseDialogSurfaceOptions) {
  const surfaceRef = useRef<T | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const backdropMouseDownRef = useRef(false);
  const tokenRef = useRef<symbol | null>(null);

  const onCloseRef = useRef(onClose);
  const canCloseRef = useRef(canClose);
  const escapeDisabledRef = useRef(escapeDisabled);
  const onBeforeEscapeRef = useRef(onBeforeEscape);
  const onBeforeBackdropRef = useRef(onBeforeBackdropDismiss);
  onCloseRef.current = onClose;
  canCloseRef.current = canClose;
  escapeDisabledRef.current = escapeDisabled;
  onBeforeEscapeRef.current = onBeforeEscape;
  onBeforeBackdropRef.current = onBeforeBackdropDismiss;

  useLayoutEffect(() => {
    if (!open) return;
    const token = Symbol("dialog");
    tokenRef.current = token;
    ACTIVE_DIALOG_STACK.push(token);
    openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;

    const container = surfaceRef.current;
    if (container) {
      const preferred = initialFocusRef?.current;
      if (preferred && container.contains(preferred) && isElementVisible(preferred)) {
        preferred.focus({ preventScroll: true });
      } else {
        const first = getFocusableElements(container)[0];
        (first ?? container).focus({ preventScroll: true });
      }
    }

    return () => {
      const idx = ACTIVE_DIALOG_STACK.lastIndexOf(token);
      if (idx >= 0) ACTIVE_DIALOG_STACK.splice(idx, 1);
      tokenRef.current = null;
      const opener = openerRef.current;
      openerRef.current = null;
      if (opener?.isConnected) {
        opener.focus({ preventScroll: true });
      } else {
        const mainEl = document.querySelector<HTMLElement>("main, [role='main']");
        if (mainEl && mainEl.isConnected) {
          if (!mainEl.hasAttribute("tabindex")) mainEl.setAttribute("tabindex", "-1");
          mainEl.focus({ preventScroll: true });
        }
      }
    };
  }, [open, initialFocusRef]);

  useEffect(() => {
    if (!open) return;
    const isTopmost = () =>
      tokenRef.current !== null && ACTIVE_DIALOG_STACK[ACTIVE_DIALOG_STACK.length - 1] === tokenRef.current;

    const focusWithinDialog = (container: HTMLElement) => {
      const preferred = initialFocusRef?.current;
      if (preferred && preferred.isConnected && container.contains(preferred) && isElementVisible(preferred)) {
        preferred.focus({ preventScroll: true });
        return;
      }
      const first = getFocusableElements(container)[0];
      (first ?? container).focus({ preventScroll: true });
    };

    const onKeyDown = (e: KeyboardEvent) => {
      if (!isTopmost()) return;
      const container = surfaceRef.current;
      if (!container) return;

      if (e.key === "Escape") {
        if (e.defaultPrevented || escapeDisabledRef.current) return;
        e.preventDefault();
        if (onBeforeEscapeRef.current?.()) return;
        if (canCloseRef.current) onCloseRef.current();
        return;
      }

      if (e.key === "Tab") {
        // Allow keyboard users operating inside the persistent topbar (e.g. EN | 中文 toggle)
        // to navigate topbar controls without getting yanked mid-toggle.
        if (isInPersistentTopbar(document.activeElement)) return;
        const focusables = getFocusableElements(container);
        if (focusables.length === 0) {
          e.preventDefault();
          container.focus({ preventScroll: true });
          return;
        }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const active = document.activeElement;
        if (e.shiftKey) {
          if (active === first || !container.contains(active)) {
            e.preventDefault();
            last.focus({ preventScroll: true });
          }
        } else if (active === last || !container.contains(active)) {
          e.preventDefault();
          first.focus({ preventScroll: true });
        }
      }
    };

    const onFocusIn = (e: FocusEvent) => {
      if (!isTopmost()) return;
      const container = surfaceRef.current;
      if (!container) return;
      const target = e.target;
      if (target instanceof Node && (container.contains(target) || isInPersistentTopbar(target))) {
        return;
      }
      const first = getFocusableElements(container)[0];
      (first ?? container).focus({ preventScroll: true });
    };

    const container = surfaceRef.current;
    const observer =
      container && typeof MutationObserver !== "undefined"
        ? new MutationObserver(() => {
            if (!isTopmost()) return;
            const cur = surfaceRef.current;
            if (!cur) return;
            const active = document.activeElement;
            if (!active || active === document.body || active === document.documentElement) {
              focusWithinDialog(cur);
            }
          })
        : null;
    observer?.observe(container!, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["disabled", "hidden", "inert"],
    });

    window.addEventListener("keydown", onKeyDown);
    document.addEventListener("focusin", onFocusIn);
    return () => {
      observer?.disconnect();
      window.removeEventListener("keydown", onKeyDown);
      document.removeEventListener("focusin", onFocusIn);
    };
  }, [open, initialFocusRef]);

  const prevContentKeyRef = useRef<string | number | null | undefined>(contentKey);
  useEffect(() => {
    const prevKey = prevContentKeyRef.current;
    prevContentKeyRef.current = contentKey;
    if (!open || prevKey === contentKey) return;
    const container = surfaceRef.current;
    if (!container) return;
    const active = document.activeElement;
    if (!(active instanceof HTMLElement) || !container.contains(active)) {
      const preferred = initialFocusRef?.current;
      if (preferred && preferred.isConnected && container.contains(preferred) && isElementVisible(preferred)) {
        preferred.focus({ preventScroll: true });
      } else {
        const first = getFocusableElements(container)[0];
        (first ?? container).focus({ preventScroll: true });
      }
    }
  }, [open, contentKey, initialFocusRef]);

  const onBackdropMouseDown = (e: ReactMouseEvent<HTMLElement>) => {
    backdropMouseDownRef.current = e.target === e.currentTarget;
  };

  const onBackdropClick = (e: ReactMouseEvent<HTMLElement>) => {
    const startedOnBackdrop = backdropMouseDownRef.current;
    backdropMouseDownRef.current = false;
    if (!startedOnBackdrop || e.target !== e.currentTarget) return;
    if (!canCloseRef.current) return;
    if (onBeforeBackdropRef.current?.()) return;
    onCloseRef.current();
  };

  return {
    surfaceRef,
    backdropProps: {
      onMouseDown: onBackdropMouseDown,
      onClick: onBackdropClick,
    },
  };
}

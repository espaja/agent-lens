import { useEffect, useRef, type RefObject } from "react";

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "area[href]",
  "button:not([disabled])",
  'input:not([disabled]):not([type="hidden"])',
  "select:not([disabled])",
  "textarea:not([disabled])",
  "iframe",
  "object",
  "embed",
  '[contenteditable]:not([contenteditable="false"])',
  '[tabindex]:not([tabindex="-1"])',
].join(", ");

const activeTrapStack: symbol[] = [];

function isElementVisible(el: HTMLElement): boolean {
  if (el.hasAttribute("hidden") || el.getAttribute("aria-hidden") === "true") {
    return false;
  }
  if (el.closest("[inert], [hidden], [aria-hidden='true']")) {
    return false;
  }
  if (typeof window !== "undefined") {
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") {
      return false;
    }
  }
  return el.getClientRects().length > 0;
}

export function getFocusableElements(container: HTMLElement): HTMLElement[] {
  const nodes = Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
  return nodes.filter((el) => {
    if (el.tabIndex < 0) return false;
    if ((el as HTMLButtonElement).disabled) return false;
    return isElementVisible(el);
  });
}

function isInsideAnotherModalDialog(node: EventTarget | null, currentContainer: HTMLElement): boolean {
  if (!(node instanceof Element)) return false;
  const dialog = node.closest('[role="dialog"][aria-modal="true"]');
  return Boolean(dialog && dialog !== currentContainer);
}

export interface UseFocusTrapOptions {
  active: boolean;
  containerRef: RefObject<HTMLElement | null>;
  initialFocusRef?: RefObject<HTMLElement | null>;
  restoreFocus?: boolean;
  onAfterCapture?: () => void;
  onBeforeRestore?: () => void;
}

export function useFocusTrap({
  active,
  containerRef,
  initialFocusRef,
  restoreFocus = true,
  onAfterCapture,
  onBeforeRestore,
}: UseFocusTrapOptions): void {
  const openerRef = useRef<HTMLElement | null>(null);
  const trapIdRef = useRef<symbol | null>(null);
  const callbacksRef = useRef({ onAfterCapture, onBeforeRestore });
  callbacksRef.current = { onAfterCapture, onBeforeRestore };

  useEffect(() => {
    if (!active || typeof document === "undefined") return;

    const trapId = Symbol("focus-trap");
    trapIdRef.current = trapId;
    activeTrapStack.push(trapId);

    openerRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;

    callbacksRef.current.onAfterCapture?.();

    const container = containerRef.current;
    if (container) {
      const preferred = initialFocusRef?.current;
      if (
        preferred &&
        preferred.isConnected &&
        container.contains(preferred) &&
        !(preferred as HTMLButtonElement).disabled &&
        isElementVisible(preferred)
      ) {
        preferred.focus({ preventScroll: true });
      } else {
        const focusables = getFocusableElements(container);
        if (focusables.length > 0) {
          focusables[0].focus({ preventScroll: true });
        } else {
          container.focus({ preventScroll: true });
        }
      }
    }

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Tab") return;
      if (activeTrapStack[activeTrapStack.length - 1] !== trapId) return;

      const currentContainer = containerRef.current;
      if (!currentContainer) return;

      const focusables = getFocusableElements(currentContainer);
      if (focusables.length === 0) {
        e.preventDefault();
        currentContainer.focus({ preventScroll: true });
        return;
      }

      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const activeEl = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      if (isInsideAnotherModalDialog(activeEl, currentContainer)) return;

      if (e.shiftKey) {
        if (!activeEl || activeEl === first || !currentContainer.contains(activeEl)) {
          e.preventDefault();
          last.focus({ preventScroll: true });
        }
      } else if (!activeEl || activeEl === last || !currentContainer.contains(activeEl)) {
        e.preventDefault();
        first.focus({ preventScroll: true });
      }
    };

    const onFocusIn = (e: FocusEvent) => {
      if (activeTrapStack[activeTrapStack.length - 1] !== trapId) return;
      const currentContainer = containerRef.current;
      if (!currentContainer) return;
      const target = e.target;
      if (isInsideAnotherModalDialog(target, currentContainer)) return;
      if (target instanceof Node && !currentContainer.contains(target)) {
        const focusables = getFocusableElements(currentContainer);
        if (focusables.length > 0) {
          focusables[0].focus({ preventScroll: true });
        } else {
          currentContainer.focus({ preventScroll: true });
        }
      }
    };

    document.addEventListener("keydown", onKeyDown);
    document.addEventListener("focusin", onFocusIn);

    return () => {
      document.removeEventListener("keydown", onKeyDown);
      document.removeEventListener("focusin", onFocusIn);
      const idx = activeTrapStack.lastIndexOf(trapId);
      if (idx !== -1) {
        activeTrapStack.splice(idx, 1);
      }
      if (trapIdRef.current === trapId) {
        trapIdRef.current = null;
      }

      callbacksRef.current.onBeforeRestore?.();

      const opener = openerRef.current;
      openerRef.current = null;
      if (restoreFocus && opener?.isConnected) {
        opener.focus({ preventScroll: true });
      }
    };
  }, [active, containerRef, initialFocusRef, restoreFocus]);
}

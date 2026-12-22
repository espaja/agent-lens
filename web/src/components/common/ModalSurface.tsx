import {
  useEffect,
  useLayoutEffect,
  useRef,
  type HTMLAttributes,
  type MouseEvent as ReactMouseEvent,
  type ReactNode,
  type RefObject,
} from "react";

const useIsomorphicLayoutEffect =
  typeof window !== "undefined" ? useLayoutEffect : useEffect;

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
  "audio[controls]",
  "video[controls]",
  "summary",
].join(",");

const SKIP_INERT_TAGS = new Set(["SCRIPT", "STYLE", "LINK", "TEMPLATE", "NOSCRIPT"]);

interface BackgroundSiblingState {
  count: number;
  prevInert: boolean;
  prevAriaHidden: string | null;
  appliedInert: boolean;
}

const activeModalStack: HTMLElement[] = [];
const backgroundStates = new Map<HTMLElement, BackgroundSiblingState>();

function isInsideClosedDetails(el: HTMLElement): boolean {
  let details = el.closest("details:not([open])");
  while (details) {
    const summary = el.closest("summary");
    if (summary && summary.parentElement === details) {
      details = details.parentElement?.closest("details:not([open])") ?? null;
      continue;
    }
    return true;
  }
  return false;
}

function isElementVisible(el: HTMLElement): boolean {
  if (el.hidden || el.closest("[hidden]") || el.closest("[inert]") || isInsideClosedDetails(el)) {
    return false;
  }
  const style = window.getComputedStyle(el);
  if (style.display === "none" || style.visibility === "hidden") {
    return false;
  }
  return el.getClientRects().length > 0;
}

export function getFocusableElements(container: HTMLElement): HTMLElement[] {
  const candidates = container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR);
  const result: HTMLElement[] = [];
  for (const el of candidates) {
    if (el.tabIndex < 0) continue;
    if ((el as HTMLButtonElement).disabled) continue;
    if (!isElementVisible(el)) continue;
    result.push(el);
  }
  return result;
}

function focusElement(el: HTMLElement): void {
  el.focus({ preventScroll: true });
}

function focusInitialTarget(
  container: HTMLElement,
  initialFocusRef?: RefObject<HTMLElement | null>,
): void {
  const explicit = initialFocusRef?.current;
  if (
    explicit &&
    explicit.isConnected &&
    container.contains(explicit) &&
    !(explicit as HTMLButtonElement).disabled &&
    isElementVisible(explicit)
  ) {
    focusElement(explicit);
    return;
  }
  const focusables = getFocusableElements(container);
  if (focusables.length > 0) {
    focusElement(focusables[0]);
    return;
  }
  focusElement(container);
}

function restoreFocusOnClose(opener: HTMLElement | null): void {
  if (opener && opener.isConnected && !opener.closest("[inert]")) {
    focusElement(opener);
    return;
  }
  const mainEl = document.querySelector<HTMLElement>("main, [role='main']");
  if (mainEl && mainEl.isConnected) {
    if (!mainEl.hasAttribute("tabindex")) {
      mainEl.setAttribute("tabindex", "-1");
    }
    focusElement(mainEl);
  }
}

function lockBackgroundSubtrees(boundaryEl: HTMLElement): HTMLElement[] {
  const locked: HTMLElement[] = [];
  let current: HTMLElement | null = boundaryEl;
  while (current && current.parentElement && current !== document.body) {
    const parent: HTMLElement = current.parentElement;
    for (const child of Array.from(parent.children)) {
      if (child === current || !(child instanceof HTMLElement)) continue;
      if (SKIP_INERT_TAGS.has(child.tagName)) continue;
      locked.push(child);
      const existing = backgroundStates.get(child);
      if (existing) {
        existing.count += 1;
      } else {
        // Keep the persistent topbar clickable (e.g. reactive EN/zh-CN switch above top: var(--topbar-height))
        // while hiding it from assistive tech and keeping Tab trapped inside the dialog.
        const shouldApplyInert = !child.matches('[data-slot="topbar"]');
        const prevInert = child.hasAttribute("inert") || Boolean(child.inert);
        const prevAriaHidden = child.getAttribute("aria-hidden");
        backgroundStates.set(child, {
          count: 1,
          prevInert,
          prevAriaHidden,
          appliedInert: shouldApplyInert,
        });
        child.setAttribute("aria-hidden", "true");
        if (shouldApplyInert) {
          child.inert = true;
          child.setAttribute("inert", "");
        }
      }
    }
    current = parent;
  }
  return locked;
}

function unlockBackgroundSubtrees(locked: HTMLElement[]): void {
  for (const el of locked) {
    const state = backgroundStates.get(el);
    if (!state) continue;
    state.count -= 1;
    if (state.count <= 0) {
      backgroundStates.delete(el);
      if (state.prevAriaHidden === null) {
        el.removeAttribute("aria-hidden");
      } else {
        el.setAttribute("aria-hidden", state.prevAriaHidden);
      }
      if (state.appliedInert) {
        el.inert = state.prevInert;
        if (!state.prevInert) {
          el.removeAttribute("inert");
        }
      }
    }
  }
}

export interface UseModalDialogOptions {
  open: boolean;
  onClose: () => void;
  initialFocusRef?: RefObject<HTMLElement | null>;
  contentKey?: string | number | null;
  canClose?: boolean;
  escapeDisabled?: boolean;
  onBeforeEscape?: () => boolean;
}

export interface UseModalDialogResult {
  backdropRef: RefObject<HTMLDivElement | null>;
  dialogRef: RefObject<HTMLElement | null>;
}

export function useModalDialog({
  open,
  onClose,
  initialFocusRef,
  contentKey,
  canClose = true,
  escapeDisabled = false,
  onBeforeEscape,
}: UseModalDialogOptions): UseModalDialogResult {
  const backdropRef = useRef<HTMLDivElement | null>(null);
  const dialogRef = useRef<HTMLElement | null>(null);
  const latestRef = useRef({
    onClose,
    initialFocusRef,
    canClose,
    escapeDisabled,
    onBeforeEscape,
  });
  latestRef.current = {
    onClose,
    initialFocusRef,
    canClose,
    escapeDisabled,
    onBeforeEscape,
  };

  useIsomorphicLayoutEffect(() => {
    if (!open) return;
    const dialogEl = dialogRef.current;
    if (!dialogEl) return;

    const activeEl = document.activeElement;
    const opener =
      activeEl instanceof HTMLElement && !dialogEl.contains(activeEl)
        ? activeEl
        : null;

    activeModalStack.push(dialogEl);
    const boundaryEl = backdropRef.current ?? dialogEl;
    const lockedSiblings = lockBackgroundSubtrees(boundaryEl);

    focusInitialTarget(dialogEl, latestRef.current.initialFocusRef);

    const isTopmost = () => activeModalStack[activeModalStack.length - 1] === dialogEl;

    const handleKeyDown = (e: KeyboardEvent) => {
      if (!isTopmost()) return;

      if (e.key === "Tab") {
        const focusables = getFocusableElements(dialogEl);
        if (focusables.length === 0) {
          e.preventDefault();
          focusElement(dialogEl);
          return;
        }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const current = document.activeElement instanceof HTMLElement ? document.activeElement : null;

        if (e.shiftKey) {
          if (!current || !dialogEl.contains(current) || current === first || current === dialogEl) {
            e.preventDefault();
            focusElement(last);
          }
        } else if (!current || !dialogEl.contains(current) || current === last) {
          e.preventDefault();
          focusElement(first);
        }
        return;
      }

      if (e.key === "Escape" && !e.defaultPrevented) {
        const {
          escapeDisabled: isEscDisabled,
          canClose: allowClose,
          onBeforeEscape: beforeEsc,
          onClose: closeModal,
        } = latestRef.current;
        if (isEscDisabled) return;
        if (beforeEsc?.()) {
          e.preventDefault();
          return;
        }
        if (!allowClose) return;
        e.preventDefault();
        closeModal();
      }
    };

    window.addEventListener("keydown", handleKeyDown);

    const observer =
      typeof MutationObserver !== "undefined"
        ? new MutationObserver(() => {
            if (!isTopmost()) return;
            const active = document.activeElement;
            if (!active || active === document.body || active === document.documentElement) {
              focusInitialTarget(dialogEl, latestRef.current.initialFocusRef);
            }
          })
        : null;
    observer?.observe(dialogEl, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["disabled", "hidden", "inert"],
    });

    return () => {
      observer?.disconnect();
      window.removeEventListener("keydown", handleKeyDown);
      unlockBackgroundSubtrees(lockedSiblings);
      const stackIdx = activeModalStack.lastIndexOf(dialogEl);
      if (stackIdx >= 0) {
        activeModalStack.splice(stackIdx, 1);
      }
      restoreFocusOnClose(opener);
    };
  }, [open]);

  const prevContentKeyRef = useRef<string | number | null | undefined>(contentKey);
  useEffect(() => {
    const prevKey = prevContentKeyRef.current;
    prevContentKeyRef.current = contentKey;
    if (!open || prevKey === contentKey) return;
    const dialogEl = dialogRef.current;
    if (!dialogEl) return;
    const active = document.activeElement;
    if (!(active instanceof HTMLElement) || !dialogEl.contains(active)) {
      focusInitialTarget(dialogEl, latestRef.current.initialFocusRef);
    }
  }, [open, contentKey]);

  return { backdropRef, dialogRef };
}

type AccessibleNameProps =
  | { ariaLabel: string; ariaLabelledBy?: string }
  | { ariaLabel?: string; ariaLabelledBy: string };

export type ModalSurfaceProps = AccessibleNameProps & {
  open: boolean;
  onClose: () => void;
  as?: "div" | "aside";
  backdropClassName: string;
  className: string;
  initialFocusRef?: RefObject<HTMLElement | null>;
  contentKey?: string | number | null;
  canClose?: boolean;
  escapeDisabled?: boolean;
  closeOnBackdrop?: boolean;
  backdropDismissEvent?: "click" | "mousedown";
  onBeforeEscape?: () => boolean;
  surfaceProps?: HTMLAttributes<HTMLElement> & Record<`data-${string}`, string | boolean | number | undefined>;
  children: ReactNode;
};

export function ModalSurface({
  open,
  onClose,
  as = "div",
  backdropClassName,
  className,
  ariaLabel,
  ariaLabelledBy,
  initialFocusRef,
  contentKey,
  canClose = true,
  escapeDisabled = false,
  closeOnBackdrop = true,
  backdropDismissEvent = "click",
  onBeforeEscape,
  surfaceProps,
  children,
}: ModalSurfaceProps) {
  const { backdropRef, dialogRef } = useModalDialog({
    open,
    onClose,
    initialFocusRef,
    contentKey,
    canClose,
    escapeDisabled,
    onBeforeEscape,
  });

  if (!open) return null;

  const handleBackdropDismiss = (e: ReactMouseEvent<HTMLDivElement>) => {
    if (e.target === e.currentTarget && closeOnBackdrop && canClose) {
      onClose();
    }
  };

  const sharedSurfaceProps = {
    ...surfaceProps,
    role: "dialog" as const,
    "aria-modal": true as const,
    "aria-label": ariaLabel,
    "aria-labelledby": ariaLabelledBy,
    tabIndex: -1,
    className,
  };

  return (
    <div
      ref={backdropRef}
      className={backdropClassName}
      role="presentation"
      onClick={backdropDismissEvent === "click" ? handleBackdropDismiss : undefined}
      onMouseDown={backdropDismissEvent === "mousedown" ? handleBackdropDismiss : undefined}
    >
      {as === "aside" ? (
        <aside
          ref={dialogRef as RefObject<HTMLElement | null>}
          {...sharedSurfaceProps}
        >
          {children}
        </aside>
      ) : (
        <div
          ref={dialogRef as RefObject<HTMLDivElement | null>}
          {...sharedSurfaceProps}
        >
          {children}
        </div>
      )}
    </div>
  );
}

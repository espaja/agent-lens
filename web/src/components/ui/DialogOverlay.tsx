import { useCallback, useEffect, useRef, type ReactNode, type RefObject } from "react";
import { createPortal } from "react-dom";
import { useFocusTrap } from "./useFocusTrap";

let openOverlayCount = 0;
const openOverlayStack: symbol[] = [];

function getRootElement(): HTMLElement | null {
  if (typeof document === "undefined") return null;
  return document.getElementById("root");
}

function acquireRootInert(): void {
  openOverlayCount += 1;
  if (openOverlayCount === 1) {
    const root = getRootElement();
    if (root) {
      root.inert = true;
    }
  }
}

function releaseRootInert(): void {
  openOverlayCount = Math.max(0, openOverlayCount - 1);
  if (openOverlayCount === 0) {
    const root = getRootElement();
    if (root) {
      root.inert = false;
    }
  }
}

type AccessibleDialogName =
  | { ariaLabel: string; ariaLabelledBy?: string }
  | { ariaLabel?: string; ariaLabelledBy: string };

export type DialogOverlayProps = AccessibleDialogName & {
  open: boolean;
  onClose: () => void;
  variant?: "modal" | "drawer";
  as?: "div" | "aside";
  backdropClassName?: string;
  dialogClassName?: string;
  backdropRole?: string;
  closeOnBackdrop?: boolean;
  busy?: boolean;
  escapeSuppressed?: boolean;
  onBeforeEscape?: () => boolean;
  initialFocusRef?: RefObject<HTMLElement | null>;
  restoreFocus?: boolean;
  dataSlot?: string;
  dataOpen?: string;
  dataModal?: string;
  children: ReactNode;
};

export function DialogOverlay({
  open,
  onClose,
  variant = "modal",
  as,
  ariaLabel,
  ariaLabelledBy,
  backdropClassName,
  dialogClassName,
  backdropRole = "presentation",
  closeOnBackdrop = true,
  busy = false,
  escapeSuppressed = false,
  onBeforeEscape,
  initialFocusRef,
  restoreFocus = true,
  dataSlot,
  dataOpen,
  dataModal,
  children,
}: DialogOverlayProps) {
  const dialogRef = useRef<HTMLElement | null>(null);
  const backdropPointerDownRef = useRef(false);
  const overlayIdRef = useRef<symbol | null>(null);
  const inertAcquiredRef = useRef(false);
  const onBeforeEscapeRef = useRef(onBeforeEscape);
  onBeforeEscapeRef.current = onBeforeEscape;

  const handleAfterCapture = useCallback(() => {
    if (!inertAcquiredRef.current) {
      inertAcquiredRef.current = true;
      acquireRootInert();
    }
  }, []);

  const handleBeforeRestore = useCallback(() => {
    if (inertAcquiredRef.current) {
      inertAcquiredRef.current = false;
      releaseRootInert();
    }
  }, []);

  useFocusTrap({
    active: open,
    containerRef: dialogRef,
    initialFocusRef,
    restoreFocus,
    onAfterCapture: handleAfterCapture,
    onBeforeRestore: handleBeforeRestore,
  });

  useEffect(() => {
    if (!open || typeof window === "undefined") return;

    const overlayId = Symbol("dialog-overlay");
    overlayIdRef.current = overlayId;
    openOverlayStack.push(overlayId);

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented || busy || escapeSuppressed) return;
      if (openOverlayStack[openOverlayStack.length - 1] !== overlayId) return;
      e.preventDefault();
      if (onBeforeEscapeRef.current?.()) return;
      onClose();
    };

    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      const idx = openOverlayStack.lastIndexOf(overlayId);
      if (idx !== -1) {
        openOverlayStack.splice(idx, 1);
      }
      if (overlayIdRef.current === overlayId) {
        overlayIdRef.current = null;
      }
    };
  }, [open, busy, escapeSuppressed, onClose]);

  if (!open || typeof document === "undefined") return null;

  const SurfaceTag = as ?? (variant === "drawer" ? "aside" : "div");
  const resolvedBackdropClass =
    backdropClassName ?? (variant === "drawer" ? "tp-sheet-backdrop" : "bh-modal-backdrop");
  const resolvedDialogClass =
    dialogClassName ?? (variant === "drawer" ? "tp-sheet" : "bh-modal");

  return createPortal(
    <div
      className={resolvedBackdropClass}
      role={backdropRole}
      onMouseDown={(e) => {
        backdropPointerDownRef.current = e.target === e.currentTarget;
      }}
      onClick={(e) => {
        const shouldClose =
          closeOnBackdrop &&
          !busy &&
          e.target === e.currentTarget &&
          backdropPointerDownRef.current;
        backdropPointerDownRef.current = false;
        if (shouldClose) {
          onClose();
        }
      }}
    >
      <SurfaceTag
        ref={(node: HTMLElement | null) => {
          dialogRef.current = node;
        }}
        role="dialog"
        aria-modal="true"
        aria-label={ariaLabel}
        aria-labelledby={ariaLabelledBy}
        tabIndex={-1}
        data-slot={dataSlot}
        data-open={dataOpen}
        data-modal={dataModal}
        className={resolvedDialogClass}
        onClick={(e) => e.stopPropagation()}
      >
        {children}
      </SurfaceTag>
    </div>,
    document.body,
  );
}

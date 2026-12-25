import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";

export interface FloatingTipProps {
  content: ReactNode;
  children: ReactNode;
  placement?: "top" | "bottom";
  disabled?: boolean;
}

/**
 * Viewport-aware smart floating tooltip inspired by floating-ui.
 * Automatically flips top/bottom and clamps horizontal coordinates within the viewport.
 */
export function FloatingTip({
  content,
  children,
  placement = "top",
  disabled = false,
}: FloatingTipProps) {
  const tipId = useId();
  const anchorRef = useRef<HTMLSpanElement | null>(null);
  const tipRef = useRef<HTMLDivElement | null>(null);
  const [open, setOpen] = useState(false);
  const [coords, setCoords] = useState<{ top: number; left: number; side: "top" | "bottom" }>({
    top: -9999,
    left: -9999,
    side: placement,
  });

  const reposition = useCallback(() => {
    const anchor = anchorRef.current;
    const tip = tipRef.current;
    if (!anchor || !tip) return;
    const a = anchor.getBoundingClientRect();
    const t = tip.getBoundingClientRect();
    const gap = 8;
    const pad = 10;
    const vw = window.innerWidth;
    const vh = window.innerHeight;

    let side: "top" | "bottom" = placement;
    if (side === "top" && a.top - t.height - gap < pad) {
      side = "bottom";
    } else if (side === "bottom" && a.bottom + t.height + gap > vh - pad) {
      side = "top";
    }

    const top = side === "top" ? a.top - t.height - gap : a.bottom + gap;
    const rawLeft = a.left + a.width / 2 - t.width / 2;
    const left = Math.max(pad, Math.min(vw - t.width - pad, rawLeft));
    setCoords({ top, left, side });
  }, [placement]);

  useLayoutEffect(() => {
    if (!open) return;
    reposition();
  }, [open, content, reposition]);

  useEffect(() => {
    if (!open) return;
    const onScrollOrResize = () => reposition();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("scroll", onScrollOrResize, true);
    window.addEventListener("resize", onScrollOrResize);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("scroll", onScrollOrResize, true);
      window.removeEventListener("resize", onScrollOrResize);
      window.removeEventListener("keydown", onKey);
    };
  }, [open, reposition]);

  if (disabled || !content) return <>{children}</>;

  return (
    <>
      <span
        ref={anchorRef}
        className="usg-tip-anchor"
        aria-describedby={open ? tipId : undefined}
        onMouseEnter={() => setOpen(true)}
        onMouseLeave={() => setOpen(false)}
        onFocus={() => setOpen(true)}
        onBlur={() => setOpen(false)}
      >
        {children}
      </span>
      {open &&
        typeof document !== "undefined" &&
        createPortal(
          <div
            ref={tipRef}
            id={tipId}
            role="tooltip"
            data-side={coords.side}
            className="usg-float-tip"
            style={{ top: `${coords.top}px`, left: `${coords.left}px` }}
          >
            {content}
          </div>,
          document.body,
        )}
    </>
  );
}

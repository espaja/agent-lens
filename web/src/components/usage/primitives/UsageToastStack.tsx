import { useCallback, useRef, useState } from "react";
import { X } from "lucide-react";

export interface UsageToastItem {
  id: number;
  tone: "info" | "success" | "warn" | "error";
  title: string;
  detail?: string;
}

export function useUsageToasts() {
  const [toasts, setToasts] = useState<UsageToastItem[]>([]);
  const seqRef = useRef(0);
  const timersRef = useRef<Map<number, number>>(new Map());

  const dismiss = useCallback((id: number) => {
    const timer = timersRef.current.get(id);
    if (timer !== undefined) {
      window.clearTimeout(timer);
      timersRef.current.delete(id);
    }
    setToasts((prev) => prev.filter((item) => item.id !== id));
  }, []);

  const push = useCallback(
    (title: string, opts?: { detail?: string; tone?: UsageToastItem["tone"]; durationMs?: number }) => {
      const id = ++seqRef.current;
      const item: UsageToastItem = {
        id,
        tone: opts?.tone ?? "info",
        title,
        detail: opts?.detail,
      };
      setToasts((prev) => [...prev.slice(-2), item]);
      const timer = window.setTimeout(() => {
        timersRef.current.delete(id);
        setToasts((prev) => prev.filter((x) => x.id !== id));
      }, opts?.durationMs ?? 3200);
      timersRef.current.set(id, timer);
    },
    [],
  );

  return { toasts, push, dismiss };
}

/**
 * Stacked minimalist toast container inspired by emilkowalski/sonner.
 */
export function UsageToastStack({
  toasts,
  onDismiss,
}: {
  toasts: UsageToastItem[];
  onDismiss: (id: number) => void;
}) {
  if (toasts.length === 0) return null;
  return (
    <div className="usg-sonner-stack" role="region" aria-live="polite" aria-label="Notifications">
      {toasts.map((toast) => (
        <div key={toast.id} className={`usg-sonner-toast is-${toast.tone}`}>
          <span className={`usg-sonner-dot is-${toast.tone}`} aria-hidden="true" />
          <div className="usg-sonner-copy">
            <strong>{toast.title}</strong>
            {toast.detail && <span>{toast.detail}</span>}
          </div>
          <button
            type="button"
            className="usg-sonner-close"
            aria-label="Dismiss"
            onClick={() => onDismiss(toast.id)}
          >
            <X size={12} aria-hidden="true" />
          </button>
        </div>
      ))}
    </div>
  );
}

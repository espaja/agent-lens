import { useCallback, useEffect, useRef, useState } from "react";
import type { CopyHandler } from "./types";

export function useClipboardCopy(resetMs = 1800): {
  copiedKey: string | null;
  handleCopyText: CopyHandler;
} {
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const copyTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  const handleCopyText = useCallback(
    (key: string, text: string) => {
      if (!text) return;
      const markCopied = () => {
        setCopiedKey(key);
        if (copyTimerRef.current !== null) {
          window.clearTimeout(copyTimerRef.current);
        }
        copyTimerRef.current = window.setTimeout(() => {
          setCopiedKey((prev) => (prev === key ? null : prev));
        }, resetMs);
      };

      const fallbackCopy = () => {
        const el = document.createElement("textarea");
        el.value = text;
        el.style.position = "fixed";
        el.style.opacity = "0";
        document.body.appendChild(el);
        el.select();
        try {
          document.execCommand("copy");
          markCopied();
        } finally {
          el.remove();
        }
      };

      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard
          .writeText(text)
          .then(markCopied)
          .catch(fallbackCopy);
      } else {
        fallbackCopy();
      }
    },
    [resetMs],
  );

  return { copiedKey, handleCopyText };
}

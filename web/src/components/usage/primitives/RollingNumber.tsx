import { memo } from "react";

export interface RollingNumberProps {
  value: string;
  className?: string;
}

const DIGITS = ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9"] as const;

/**
 * Odometer-style rolling number component inspired by barvian/number-flow.
 * Uses GPU-composited translateY digit reels with tabular-nums and screen-reader-clean aria-label.
 */
export const RollingNumber = memo(function RollingNumber({ value, className }: RollingNumberProps) {
  const chars = Array.from(value);
  return (
    <span className={className ? `usg-nf ${className}` : "usg-nf"} aria-label={value}>
      {chars.map((ch, idx) => {
        const digit = ch >= "0" && ch <= "9" ? Number(ch) : -1;
        // Anchor key from right so digit columns stay aligned as numbers grow/shrink
        const key = `${chars.length - idx}-${digit >= 0 ? "d" : ch}`;
        if (digit < 0) {
          return (
            <span key={key} className="usg-nf-static" aria-hidden="true">
              {ch}
            </span>
          );
        }
        return (
          <span key={key} className="usg-nf-slot" aria-hidden="true">
            <span className="usg-nf-reel" style={{ transform: `translateY(${-digit * 10}%)` }}>
              {DIGITS.map((d) => (
                <span key={d} className="usg-nf-digit">
                  {d}
                </span>
              ))}
            </span>
          </span>
        );
      })}
    </span>
  );
});

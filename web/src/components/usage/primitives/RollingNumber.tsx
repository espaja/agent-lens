import { memo, useRef } from "react";

export interface RollingNumberProps {
  value: string;
  className?: string;
}

const DIGITS = ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9"] as const;

/**
 * Odometer-style rolling number component inspired by barvian/number-flow.
 * On initial mount renders each digit directly inside `.usg-nf-slot > .usg-nf-digit`
 * (pixel-identical with zero hidden 10-digit reels or GPU compositor layers),
 * then activates GPU-composited translateY digit reels when `value` updates.
 */
export const RollingNumber = memo(function RollingNumber({ value, className }: RollingNumberProps) {
  const initialRef = useRef(value);
  const animatedRef = useRef(false);
  if (value !== initialRef.current) {
    animatedRef.current = true;
  }
  const animate = animatedRef.current;
  const chars = Array.from(value);

  return (
    <span className={className ? `usg-nf ${className}` : "usg-nf"} aria-label={value}>
      {chars.map((ch, idx) => {
        const digit = ch >= "0" && ch <= "9" ? Number(ch) : -1;
        const key = `${chars.length - idx}-${digit >= 0 ? "d" : ch}`;
        if (digit < 0) {
          return (
            <span key={key} className="usg-nf-static" aria-hidden="true">
              {ch}
            </span>
          );
        }
        if (!animate) {
          return (
            <span key={key} className="usg-nf-slot" aria-hidden="true">
              <span className="usg-nf-digit">{ch}</span>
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

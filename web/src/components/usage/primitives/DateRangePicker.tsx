import { useEffect, useMemo, useRef, useState } from "react";
import { CalendarDays, ChevronLeft, ChevronRight } from "lucide-react";
import { t, type Locale } from "../../../i18n/locale";

export interface DateRangePickerProps {
  startDate: string;
  endDate: string;
  locale: Locale;
  onApply: (startDate: string, endDate: string) => void;
}

function isoFromDate(d: Date): string {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const da = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${da}`;
}

function parseIsoLocal(iso: string): Date {
  const parts = iso.split("-").map(Number);
  if (parts.length === 3 && parts.every((n) => Number.isFinite(n))) {
    return new Date(parts[0], parts[1] - 1, parts[2]);
  }
  return new Date();
}

/**
 * Tactile calendar range popover inspired by gpbl/react-day-picker.
 */
export function DateRangePicker({
  startDate,
  endDate,
  locale,
  onApply,
}: DateRangePickerProps) {
  const [open, setOpen] = useState(false);
  const [draftStart, setDraftStart] = useState(startDate);
  const [draftEnd, setDraftEnd] = useState(endDate);
  const [hoverDay, setHoverDay] = useState<string | null>(null);
  const [pickingEnd, setPickingEnd] = useState(false);
  const wrapRef = useRef<HTMLDivElement | null>(null);

  const todayIso = useMemo(() => isoFromDate(new Date()), []);
  const initialMonth = useMemo(() => parseIsoLocal(endDate || todayIso), [endDate, todayIso]);
  const [viewYear, setViewYear] = useState(initialMonth.getFullYear());
  const [viewMonth, setViewMonth] = useState(initialMonth.getMonth());

  useEffect(() => {
    setDraftStart(startDate);
    setDraftEnd(endDate);
  }, [startDate, endDate]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const monthGrid = useMemo(() => {
    if (!open) return [];
    const first = new Date(viewYear, viewMonth, 1);
    const startWeekday = first.getDay();
    const daysInMonth = new Date(viewYear, viewMonth + 1, 0).getDate();
    const cells: Array<{ iso: string; day: number } | null> = [];
    for (let i = 0; i < startWeekday; i++) cells.push(null);
    for (let d = 1; d <= daysInMonth; d++) {
      cells.push({ iso: isoFromDate(new Date(viewYear, viewMonth, d)), day: d });
    }
    return cells;
  }, [open, viewYear, viewMonth]);

  const shiftMonth = (delta: number) => {
    const next = new Date(viewYear, viewMonth + delta, 1);
    setViewYear(next.getFullYear());
    setViewMonth(next.getMonth());
  };

  const applyPreset = (days: number) => {
    const end = new Date();
    const start = new Date();
    start.setDate(end.getDate() - (days - 1));
    const sIso = isoFromDate(start);
    const eIso = isoFromDate(end);
    setDraftStart(sIso);
    setDraftEnd(eIso);
    setPickingEnd(false);
    setOpen(false);
    onApply(sIso, eIso);
  };

  const applyThisMonth = () => {
    const now = new Date();
    const sIso = isoFromDate(new Date(now.getFullYear(), now.getMonth(), 1));
    const eIso = isoFromDate(now);
    setDraftStart(sIso);
    setDraftEnd(eIso);
    setPickingEnd(false);
    setOpen(false);
    onApply(sIso, eIso);
  };

  const handleDayClick = (iso: string) => {
    if (!pickingEnd) {
      setDraftStart(iso);
      setDraftEnd(iso);
      setPickingEnd(true);
      return;
    }
    const [a, b] = draftStart <= iso ? [draftStart, iso] : [iso, draftStart];
    setDraftStart(a);
    setDraftEnd(b);
    setPickingEnd(false);
    setOpen(false);
    onApply(a, b);
  };

  const previewStart = pickingEnd && hoverDay ? (draftStart <= hoverDay ? draftStart : hoverDay) : draftStart;
  const previewEnd = pickingEnd && hoverDay ? (draftStart <= hoverDay ? hoverDay : draftStart) : draftEnd;
  const weekdays =
    locale === "zh-CN" ? ["日", "一", "二", "三", "四", "五", "六"] : ["Su", "Mo", "Tu", "We", "Th", "Fr", "Sa"];
  const monthHeader = `${viewYear}-${String(viewMonth + 1).padStart(2, "0")}`;

  return (
    <div ref={wrapRef} className="usg-dp-wrap">
      <button
        type="button"
        className="usg-sync-btn usg-dp-trigger"
        aria-expanded={open}
        aria-haspopup="dialog"
        data-slot="usage-date-trigger"
        onClick={() => setOpen((v) => !v)}
      >
        <CalendarDays size={13} aria-hidden="true" />
        <span className="mono">
          {startDate && endDate ? (startDate === endDate ? startDate : `${startDate} → ${endDate}`) : t("usage.range.custom", undefined, locale)}
        </span>
      </button>

      {open && (
        <div
          className="usg-dp-popover"
          role="dialog"
          aria-label={t("usage.dp.aria", undefined, locale)}
          data-slot="usage-date-popover"
        >
          <div className="usg-dp-presets">
            <button type="button" className="usg-dp-preset" onClick={() => applyPreset(1)}>
              {t("usage.range.today", undefined, locale)}
            </button>
            <button type="button" className="usg-dp-preset" onClick={() => applyPreset(7)}>
              {t("usage.range.7d", undefined, locale)}
            </button>
            <button type="button" className="usg-dp-preset" onClick={() => applyPreset(14)}>
              {t("usage.range.14d", undefined, locale)}
            </button>
            <button type="button" className="usg-dp-preset" onClick={() => applyPreset(30)}>
              {t("usage.range.30d", undefined, locale)}
            </button>
            <button type="button" className="usg-dp-preset" onClick={applyThisMonth}>
              {t("usage.dp.thisMonth", undefined, locale)}
            </button>
          </div>

          <div className="usg-dp-nav">
            <button
              type="button"
              className="usg-dp-nav-btn"
              aria-label={t("usage.action.prev", undefined, locale)}
              onClick={() => shiftMonth(-1)}
            >
              <ChevronLeft size={14} aria-hidden="true" />
            </button>
            <strong className="mono">{monthHeader}</strong>
            <button
              type="button"
              className="usg-dp-nav-btn"
              aria-label={t("usage.action.next", undefined, locale)}
              onClick={() => shiftMonth(1)}
            >
              <ChevronRight size={14} aria-hidden="true" />
            </button>
          </div>

          <div className="usg-dp-weekdays" aria-hidden="true">
            {weekdays.map((w) => (
              <span key={w}>{w}</span>
            ))}
          </div>

          <div className="usg-dp-grid">
            {monthGrid.map((cell, i) => {
              if (!cell) return <span key={`pad-${i}`} className="usg-dp-pad" />;
              const isFuture = cell.iso > todayIso;
              const isStart = cell.iso === previewStart;
              const isEnd = cell.iso === previewEnd;
              const isBetween = cell.iso > previewStart && cell.iso < previewEnd;
              const isToday = cell.iso === todayIso;
              return (
                <button
                  key={cell.iso}
                  type="button"
                  disabled={isFuture}
                  className={`usg-dp-day${isStart || isEnd ? " is-edge" : ""}${isBetween ? " is-mid" : ""}${isToday ? " is-today" : ""}`}
                  onMouseEnter={() => {
                    if (pickingEnd && !isFuture) setHoverDay(cell.iso);
                  }}
                  onClick={() => handleDayClick(cell.iso)}
                >
                  {cell.day}
                </button>
              );
            })}
          </div>

          <div className="usg-dp-foot">
            <span>{pickingEnd ? t("usage.dp.pickEnd", undefined, locale) : t("usage.dp.pickStart", undefined, locale)}</span>
            {pickingEnd && (
              <button
                type="button"
                className="usg-dp-preset"
                onClick={() => {
                  setPickingEnd(false);
                  setOpen(false);
                  onApply(draftStart, draftStart);
                }}
              >
                {t("usage.dp.singleDay", undefined, locale)}
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

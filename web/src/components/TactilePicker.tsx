import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { ChevronDown } from "lucide-react";

export interface TactilePickerOption {
  value: string;
  label: string;
  meta?: string | number;
}

export interface TactilePickerProps {
  value: string;
  options: ReadonlyArray<TactilePickerOption>;
  onChange: (value: string) => void;
  ariaLabel: string;
  placeholder?: string;
  className?: string;
  triggerClassName?: string;
  popoverClassName?: string;
  disabled?: boolean;
  align?: "left" | "right";
}

export function TactilePicker({
  value,
  options,
  onChange,
  ariaLabel,
  placeholder,
  className,
  triggerClassName,
  popoverClassName,
  disabled = false,
  align = "left",
}: TactilePickerProps) {
  const [open, setOpen] = useState(false);
  const [activeIndex, setActiveIndex] = useState(0);
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const optionRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const listboxId = useId();

  const selectedIndex = options.findIndex((opt) => opt.value === value);
  const selectedOption = selectedIndex >= 0 ? options[selectedIndex] : undefined;
  const displayLabel = selectedOption?.label ?? placeholder ?? options[0]?.label ?? "";

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const targetIdx = selectedIndex >= 0 ? selectedIndex : 0;
    setActiveIndex(targetIdx);
    const frame = window.requestAnimationFrame(() => {
      optionRefs.current[targetIdx]?.focus();
    });
    return () => window.cancelAnimationFrame(frame);
  }, [open, selectedIndex]);

  function openMenu(initialIndex?: number) {
    if (disabled || options.length === 0) return;
    setActiveIndex(initialIndex ?? (selectedIndex >= 0 ? selectedIndex : 0));
    setOpen(true);
  }

  function selectOption(nextValue: string) {
    onChange(nextValue);
    setOpen(false);
    triggerRef.current?.focus();
  }

  function handleTriggerKeyDown(event: KeyboardEvent<HTMLButtonElement>) {
    if (disabled || options.length === 0) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!open) {
        openMenu(selectedIndex >= 0 ? selectedIndex : 0);
      }
    } else if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      if (open) setOpen(false);
      else openMenu();
    }
  }

  function handleOptionKeyDown(event: KeyboardEvent<HTMLButtonElement>, idx: number) {
    if (options.length === 0) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      const next = (idx + 1) % options.length;
      setActiveIndex(next);
      optionRefs.current[next]?.focus();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      const prev = (idx - 1 + options.length) % options.length;
      setActiveIndex(prev);
      optionRefs.current[prev]?.focus();
    } else if (event.key === "Home") {
      event.preventDefault();
      setActiveIndex(0);
      optionRefs.current[0]?.focus();
    } else if (event.key === "End") {
      event.preventDefault();
      const last = options.length - 1;
      setActiveIndex(last);
      optionRefs.current[last]?.focus();
    } else if (event.key === "Escape") {
      event.preventDefault();
      setOpen(false);
      triggerRef.current?.focus();
    } else if (event.key === "Tab") {
      setOpen(false);
    }
  }

  return (
    <div
      ref={rootRef}
      className={`tactile-picker${className ? ` ${className}` : ""}`}
      data-open={open ? "true" : "false"}
    >
      <button
        ref={triggerRef}
        type="button"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listboxId : undefined}
        aria-label={ariaLabel}
        disabled={disabled}
        className={`tactile-picker-trigger${triggerClassName ? ` ${triggerClassName}` : ""}`}
        onClick={() => (open ? setOpen(false) : openMenu())}
        onKeyDown={handleTriggerKeyDown}
      >
        <span className="tactile-picker-label">{displayLabel}</span>
        <ChevronDown size={12} className="icon-shrink tactile-picker-chevron" aria-hidden="true" />
      </button>
      {open && (
        <div
          id={listboxId}
          role="listbox"
          aria-label={ariaLabel}
          className={`tactile-picker-popover${align === "right" ? " is-align-right" : ""}${popoverClassName ? ` ${popoverClassName}` : ""}`}
        >
          {options.map((opt, idx) => {
            const isSelected = opt.value === value;
            return (
              <button
                key={opt.value}
                ref={(el) => {
                  optionRefs.current[idx] = el;
                }}
                type="button"
                role="option"
                aria-selected={isSelected}
                tabIndex={idx === activeIndex ? 0 : -1}
                className={`tactile-picker-option${isSelected ? " is-selected" : ""}`}
                onClick={() => selectOption(opt.value)}
                onKeyDown={(e) => handleOptionKeyDown(e, idx)}
              >
                <span className="tactile-picker-option-label">{opt.label}</span>
                {opt.meta !== undefined && (
                  <span className="tactile-picker-option-meta">{opt.meta}</span>
                )}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

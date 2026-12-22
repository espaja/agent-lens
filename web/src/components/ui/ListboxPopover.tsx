import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type ReactNode,
  type RefObject,
} from "react";

export interface ListboxOptionItem<T = unknown> {
  id: string;
  value: T;
  selected?: boolean;
  disabled?: boolean;
  className?: string;
  render: (state: { active: boolean; selected: boolean }) => ReactNode;
}

export interface ListboxTriggerRenderProps {
  ref: RefObject<HTMLButtonElement | null>;
  id: string;
  open: boolean;
  ariaControls: string;
  ariaExpanded: boolean;
  ariaHasPopup: "listbox";
  onClick: () => void;
  onKeyDown: (e: ReactKeyboardEvent<HTMLButtonElement>) => void;
}

export interface ListboxInputRenderProps {
  ref: RefObject<HTMLInputElement | null>;
  role: "combobox";
  ariaAutocomplete: "list";
  ariaExpanded: boolean;
  ariaControls: string;
  ariaActiveDescendant: string | undefined;
  onKeyDown: (e: ReactKeyboardEvent<HTMLInputElement>) => void;
}

export interface ListboxPopoverProps<T> {
  open: boolean;
  onOpenChange: (nextOpen: boolean) => void;
  options: ListboxOptionItem<T>[];
  onSelect: (option: ListboxOptionItem<T>) => void;
  wrapperClassName?: string;
  popoverClassName?: string;
  listClassName?: string;
  listboxLabel?: string;
  emptyContent?: ReactNode;
  headerContent?: ReactNode;
  footerContent?: ReactNode;
  renderTrigger?: (props: ListboxTriggerRenderProps) => ReactNode;
  renderInlineInput?: (props: ListboxInputRenderProps) => ReactNode;
  renderSearch?: (props: ListboxInputRenderProps) => ReactNode;
  restoreFocusOnClose?: boolean;
  onEscapeClose?: () => void;
}

function findFirstEnabledIndex<T>(options: ListboxOptionItem<T>[]): number {
  return options.findIndex((opt) => !opt.disabled);
}

function findLastEnabledIndex<T>(options: ListboxOptionItem<T>[]): number {
  for (let i = options.length - 1; i >= 0; i -= 1) {
    if (!options[i].disabled) return i;
  }
  return -1;
}

function findNextEnabledIndex<T>(
  options: ListboxOptionItem<T>[],
  startIndex: number,
  delta: 1 | -1,
): number {
  const len = options.length;
  if (len === 0) return -1;
  for (let step = 1; step <= len; step += 1) {
    const idx = (startIndex + delta * step + len) % len;
    if (!options[idx].disabled) return idx;
  }
  return -1;
}

export function ListboxPopover<T>({
  open,
  onOpenChange,
  options,
  onSelect,
  wrapperClassName,
  popoverClassName,
  listClassName,
  listboxLabel,
  emptyContent,
  headerContent,
  footerContent,
  renderTrigger,
  renderInlineInput,
  renderSearch,
  restoreFocusOnClose = true,
  onEscapeClose,
}: ListboxPopoverProps<T>) {
  const baseId = useId();
  const triggerId = `${baseId}-trigger`;
  const listboxId = `${baseId}-listbox`;

  const wrapperRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const listboxRef = useRef<HTMLDivElement | null>(null);
  const optionRefs = useRef<Array<HTMLButtonElement | null>>([]);

  const isCombobox = Boolean(renderInlineInput || renderSearch);

  const initialIndex = useMemo(() => {
    const selectedIdx = options.findIndex((opt) => opt.selected && !opt.disabled);
    if (selectedIdx !== -1) return selectedIdx;
    return findFirstEnabledIndex(options);
  }, [options]);

  const [activeIndex, setActiveIndex] = useState<number>(initialIndex);
  const wasOpenRef = useRef(false);

  const optionIds = useMemo(
    () => options.map((opt, idx) => `${baseId}-opt-${idx}-${opt.id.replace(/[^a-zA-Z0-9_-]/g, "_")}`),
    [baseId, options],
  );

  // Sync activeIndex when opening or when options list changes
  useEffect(() => {
    if (open && !wasOpenRef.current) {
      setActiveIndex(initialIndex);
    } else if (open) {
      setActiveIndex((prev) => {
        if (prev >= 0 && prev < options.length && !options[prev].disabled) {
          return prev;
        }
        return initialIndex;
      });
    }
    wasOpenRef.current = open;
  }, [open, initialIndex, options]);

  // Focus management on open
  useEffect(() => {
    if (!open) return;
    if (renderSearch) {
      inputRef.current?.focus({ preventScroll: true });
    } else if (!renderInlineInput) {
      const targetIdx =
        activeIndex >= 0 && activeIndex < options.length && !options[activeIndex].disabled
          ? activeIndex
          : initialIndex;
      const targetBtn = targetIdx >= 0 ? optionRefs.current[targetIdx] : null;
      if (targetBtn) {
        targetBtn.focus({ preventScroll: true });
      } else {
        listboxRef.current?.focus({ preventScroll: true });
      }
    }
    // Only run on open transition
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  // Scroll active option into view (and focus option in plain listbox mode)
  useEffect(() => {
    if (!open || activeIndex < 0) return;
    const btn = optionRefs.current[activeIndex];
    if (!btn) return;
    btn.scrollIntoView({ block: "nearest" });
    if (!isCombobox && document.activeElement !== btn) {
      btn.focus({ preventScroll: true });
    }
  }, [open, activeIndex, isCombobox]);

  // Outside click dismissal
  useEffect(() => {
    if (!open || typeof document === "undefined") return;
    const onDocMouseDown = (e: MouseEvent) => {
      if (wrapperRef.current && !wrapperRef.current.contains(e.target as Node)) {
        onOpenChange(false);
      }
    };
    document.addEventListener("mousedown", onDocMouseDown);
    return () => document.removeEventListener("mousedown", onDocMouseDown);
  }, [open, onOpenChange]);

  const closeAndRestore = useCallback(
    (isEscape = false) => {
      onOpenChange(false);
      if (isEscape) {
        onEscapeClose?.();
      }
      if (restoreFocusOnClose && renderTrigger) {
        triggerRef.current?.focus({ preventScroll: true });
      }
    },
    [onOpenChange, onEscapeClose, restoreFocusOnClose, renderTrigger],
  );

  const selectOption = useCallback(
    (opt: ListboxOptionItem<T>) => {
      if (opt.disabled) return;
      onSelect(opt);
      closeAndRestore(false);
    },
    [onSelect, closeAndRestore],
  );

  const handleNavigationKey = useCallback(
    (e: ReactKeyboardEvent<HTMLElement>, allowSpaceSelect: boolean) => {
      if (e.key === "Escape") {
        if (!open) return;
        e.preventDefault();
        e.stopPropagation();
        closeAndRestore(true);
        return;
      }

      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (!open) {
          onOpenChange(true);
          return;
        }
        setActiveIndex((prev) =>
          prev < 0 ? findFirstEnabledIndex(options) : findNextEnabledIndex(options, prev, 1),
        );
        return;
      }

      if (e.key === "ArrowUp") {
        e.preventDefault();
        if (!open) {
          onOpenChange(true);
          return;
        }
        setActiveIndex((prev) =>
          prev < 0 ? findLastEnabledIndex(options) : findNextEnabledIndex(options, prev, -1),
        );
        return;
      }

      if (e.key === "Home" && open) {
        const first = findFirstEnabledIndex(options);
        if (first !== -1) {
          e.preventDefault();
          setActiveIndex(first);
        }
        return;
      }

      if (e.key === "End" && open) {
        const last = findLastEnabledIndex(options);
        if (last !== -1) {
          e.preventDefault();
          setActiveIndex(last);
        }
        return;
      }

      if (e.key === "Enter" && open) {
        const current = activeIndex >= 0 ? options[activeIndex] : options[findFirstEnabledIndex(options)];
        if (current && !current.disabled) {
          e.preventDefault();
          selectOption(current);
        }
        return;
      }

      if (allowSpaceSelect && e.key === " " && open) {
        const current = activeIndex >= 0 ? options[activeIndex] : undefined;
        if (current && !current.disabled) {
          e.preventDefault();
          selectOption(current);
        }
        return;
      }

      if (e.key === "Tab" && open) {
        onOpenChange(false);
      }
    },
    [open, options, activeIndex, closeAndRestore, onOpenChange, selectOption],
  );

  const activeOptionId =
    open && activeIndex >= 0 && activeIndex < optionIds.length ? optionIds[activeIndex] : undefined;

  const inputProps: ListboxInputRenderProps = {
    ref: inputRef,
    role: "combobox",
    ariaAutocomplete: "list",
    ariaExpanded: open,
    ariaControls: listboxId,
    ariaActiveDescendant: activeOptionId,
    onKeyDown: (e) => handleNavigationKey(e, false),
  };

  const triggerProps: ListboxTriggerRenderProps = {
    ref: triggerRef,
    id: triggerId,
    open,
    ariaControls: listboxId,
    ariaExpanded: open,
    ariaHasPopup: "listbox",
    onClick: () => onOpenChange(!open),
    onKeyDown: (e) => {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        if (!open) {
          onOpenChange(true);
        }
      } else if (e.key === "Escape" && open) {
        e.preventDefault();
        e.stopPropagation();
        closeAndRestore(true);
      }
    },
  };

  const isSimplePlainListbox =
    !isCombobox && !headerContent && !footerContent && !(options.length === 0 && emptyContent);

  const renderListboxElement = (className: string | undefined) => (
    <div
      ref={listboxRef}
      id={listboxId}
      role="listbox"
      aria-label={listboxLabel}
      aria-activedescendant={!isCombobox ? activeOptionId : undefined}
      tabIndex={!isCombobox ? -1 : undefined}
      className={className}
      onKeyDown={!isCombobox ? (e) => handleNavigationKey(e, true) : undefined}
    >
      {options.map((opt, idx) => {
        const isActive = idx === activeIndex;
        const isSelected = Boolean(opt.selected);
        return (
          <button
            key={opt.id}
            ref={(el) => {
              optionRefs.current[idx] = el;
            }}
            id={optionIds[idx]}
            type="button"
            role="option"
            aria-selected={isSelected}
            data-active={isActive ? "true" : undefined}
            tabIndex={isCombobox ? -1 : isActive ? 0 : -1}
            disabled={opt.disabled}
            className={`${opt.className ?? ""}${isActive ? " is-active" : ""}`.trim()}
            onMouseDown={isCombobox ? (e) => e.preventDefault() : undefined}
            onMouseEnter={() => {
              if (!opt.disabled) setActiveIndex(idx);
            }}
            onClick={() => selectOption(opt)}
          >
            {opt.render({ active: isActive, selected: isSelected })}
          </button>
        );
      })}
    </div>
  );

  return (
    <div ref={wrapperRef} className={wrapperClassName}>
      {renderTrigger?.(triggerProps)}
      {renderInlineInput?.(inputProps)}
      {open &&
        (isSimplePlainListbox ? (
          renderListboxElement(popoverClassName)
        ) : (
          <div
            className={popoverClassName}
            onKeyDown={
              isCombobox
                ? (e) => {
                    if (e.key === "Escape") {
                      e.preventDefault();
                      e.stopPropagation();
                      closeAndRestore(true);
                    }
                  }
                : undefined
            }
          >
            {renderSearch?.(inputProps)}
            {headerContent}
            {options.length === 0 && emptyContent ? (
              <>
                <div
                  id={listboxId}
                  role="listbox"
                  aria-label={listboxLabel}
                  className={listClassName}
                />
                {emptyContent}
              </>
            ) : (
              renderListboxElement(listClassName)
            )}
            {footerContent}
          </div>
        ))}
    </div>
  );
}

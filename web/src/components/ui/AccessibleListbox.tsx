import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import type {
  KeyboardEvent as ReactKeyboardEvent,
  ReactNode,
  RefObject,
} from "react";

export interface AccessibleListboxOption<T = unknown> {
  id: string;
  label: string;
  value: T;
  selected?: boolean;
  disabled?: boolean;
  group?: string;
}

interface BaseListboxProps<T> {
  options: readonly AccessibleListboxOption<T>[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSelect: (option: AccessibleListboxOption<T>) => void;
  renderOption: (
    option: AccessibleListboxOption<T>,
    state: { isActive: boolean; isSelected: boolean },
  ) => ReactNode;
  optionClassName?: (
    option: AccessibleListboxOption<T>,
    state: { isActive: boolean; isSelected: boolean },
  ) => string;
  wrapperClassName?: string;
  popoverClassName?: string;
  listboxClassName?: string;
  listboxAriaLabel?: string;
  emptyContent?: ReactNode;
  footerContent?: ReactNode;
  idPrefix?: string;
}

export interface TriggerListboxProps<T> extends BaseListboxProps<T> {
  mode: "trigger";
  triggerClassName?: string;
  triggerDisabled?: boolean;
  triggerAriaLabel?: string;
  triggerAriaDescribedBy?: string;
  triggerDataSlot?: string;
  triggerRef?: RefObject<HTMLButtonElement | null>;
  renderTriggerContent: () => ReactNode;
}

export interface ComboboxListboxProps<T> extends BaseListboxProps<T> {
  mode: "combobox";
  /** Optional trigger button that opens the popover containing the combobox input. */
  hasTrigger?: boolean;
  triggerClassName?: string;
  triggerDisabled?: boolean;
  triggerAriaLabel?: string;
  triggerAriaDescribedBy?: string;
  triggerDataSlot?: string;
  triggerRef?: RefObject<HTMLButtonElement | null>;
  renderTriggerContent?: () => ReactNode;
  /** Combobox search input props */
  query: string;
  onQueryChange: (next: string) => void;
  inputClassName?: string;
  searchWrapClassName?: string;
  searchIcon?: ReactNode;
  inputPlaceholder?: string;
  inputAriaLabel: string;
  inputRef?: RefObject<HTMLInputElement | null>;
  /** Optional group header label rendered before options in the named group */
  groupHeaders?: Record<string, string>;
  groupLabelClassName?: string;
  /** Whether clicking/focusing an inline input opens the popover */
  openOnInputFocus?: boolean;
  /** Clear query on Escape in inline mode */
  clearQueryOnEscape?: boolean;
}

export type AccessibleListboxProps<T> =
  | TriggerListboxProps<T>
  | ComboboxListboxProps<T>;

function sanitizeId(raw: string): string {
  return raw.replace(/[^a-zA-Z0-9_-]/g, "_");
}

export function AccessibleListbox<T>(props: AccessibleListboxProps<T>) {
  const {
    options,
    open,
    onOpenChange,
    onSelect,
    renderOption,
    optionClassName,
    wrapperClassName,
    popoverClassName,
    listboxClassName,
    listboxAriaLabel,
    emptyContent,
    footerContent,
    idPrefix,
  } = props;

  const reactId = useId();
  const baseId = idPrefix ? `${idPrefix}-${reactId}` : `lb-${reactId}`;
  const triggerId = `${baseId}-trigger`;
  const listboxId = `${baseId}-listbox`;

  const wrapperRef = useRef<HTMLDivElement | null>(null);
  const internalTriggerRef = useRef<HTMLButtonElement | null>(null);
  const triggerRef = props.triggerRef ?? internalTriggerRef;
  const listboxRef = useRef<HTMLDivElement | null>(null);
  const internalInputRef = useRef<HTMLInputElement | null>(null);
  const optionRefs = useRef<Map<string, HTMLButtonElement>>(new Map());
  const typeaheadRef = useRef<{ buffer: string; timer: number | null }>({
    buffer: "",
    timer: null,
  });

  const resolvedInputRef =
    props.mode === "combobox" && props.inputRef
      ? props.inputRef
      : internalInputRef;

  const [activeIndex, setActiveIndex] = useState<number>(-1);

  const getOptionDomId = useCallback(
    (optId: string) => `${baseId}-opt-${sanitizeId(optId)}`,
    [baseId],
  );

  // Compute initial active index when opening or when options change
  useEffect(() => {
    if (!open) {
      setActiveIndex(-1);
      return;
    }
    if (options.length === 0) {
      setActiveIndex(-1);
      return;
    }
    setActiveIndex((prev) => {
      if (prev >= 0 && prev < options.length && !options[prev].disabled) {
        return prev;
      }
      const selIdx = options.findIndex((o) => o.selected && !o.disabled);
      if (selIdx >= 0) return selIdx;
      const firstEnabled = options.findIndex((o) => !o.disabled);
      return firstEnabled >= 0 ? firstEnabled : -1;
    });
  }, [open, options]);

  // Move focus when popover opens
  useEffect(() => {
    if (!open) return;
    if (props.mode === "trigger") {
      requestAnimationFrame(() => {
        listboxRef.current?.focus();
      });
    } else if (props.mode === "combobox" && props.hasTrigger) {
      requestAnimationFrame(() => {
        resolvedInputRef.current?.focus();
      });
    }
  }, [open, props.mode, props.mode === "combobox" ? props.hasTrigger : false, resolvedInputRef]);

  // Scroll active option into view
  useEffect(() => {
    if (!open || activeIndex < 0 || activeIndex >= options.length) return;
    const opt = options[activeIndex];
    const el = optionRefs.current.get(opt.id);
    if (el && typeof el.scrollIntoView === "function") {
      el.scrollIntoView({ block: "nearest" });
    }
  }, [open, activeIndex, options]);

  // Outside click closes popover
  useEffect(() => {
    if (!open) return;
    const handleMouseDown = (e: MouseEvent) => {
      if (wrapperRef.current && !wrapperRef.current.contains(e.target as Node)) {
        onOpenChange(false);
      }
    };
    document.addEventListener("mousedown", handleMouseDown);
    return () => document.removeEventListener("mousedown", handleMouseDown);
  }, [open, onOpenChange]);

  // Cleanup typeahead timer on unmount
  useEffect(() => {
    return () => {
      if (typeaheadRef.current.timer !== null) {
        window.clearTimeout(typeaheadRef.current.timer);
      }
    };
  }, []);

  const findNextEnabledIndex = useCallback(
    (start: number, delta: 1 | -1): number => {
      if (options.length === 0) return -1;
      for (let step = 0; step < options.length; step += 1) {
        const idx = (start + delta * (step + 1) + options.length) % options.length;
        if (!options[idx].disabled) return idx;
      }
      return -1;
    },
    [options],
  );

  const findEdgeEnabledIndex = useCallback(
    (fromEnd: boolean): number => {
      if (options.length === 0) return -1;
      if (!fromEnd) {
        return options.findIndex((o) => !o.disabled);
      }
      for (let i = options.length - 1; i >= 0; i -= 1) {
        if (!options[i].disabled) return i;
      }
      return -1;
    },
    [options],
  );

  const closeAndReturnFocus = useCallback(() => {
    onOpenChange(false);
    if (
      props.mode === "trigger" ||
      (props.mode === "combobox" && props.hasTrigger)
    ) {
      requestAnimationFrame(() => {
        triggerRef.current?.focus();
      });
    }
  }, [onOpenChange, props.mode, props.mode === "combobox" ? props.hasTrigger : false]);

  const commitOption = useCallback(
    (opt: AccessibleListboxOption<T>) => {
      if (opt.disabled) return;
      onSelect(opt);
      closeAndReturnFocus();
    },
    [onSelect, closeAndReturnFocus],
  );

  const handleTypeahead = useCallback(
    (char: string) => {
      if (options.length === 0) return;
      if (typeaheadRef.current.timer !== null) {
        window.clearTimeout(typeaheadRef.current.timer);
      }
      typeaheadRef.current.buffer += char.toLowerCase();
      typeaheadRef.current.timer = window.setTimeout(() => {
        typeaheadRef.current.buffer = "";
        typeaheadRef.current.timer = null;
      }, 500);

      const query = typeaheadRef.current.buffer;
      const start = activeIndex >= 0 ? activeIndex : -1;
      for (let step = 1; step <= options.length; step += 1) {
        const idx = (start + step) % options.length;
        const opt = options[idx];
        if (!opt.disabled && opt.label.toLowerCase().startsWith(query)) {
          setActiveIndex(idx);
          return;
        }
      }
    },
    [options, activeIndex],
  );

  const handleTriggerKeyDown = useCallback(
    (e: ReactKeyboardEvent<HTMLButtonElement>) => {
      if (props.triggerDisabled) return;
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        if (!open) {
          onOpenChange(true);
          if (e.key === "ArrowUp") {
            setActiveIndex(findEdgeEnabledIndex(true));
          } else {
            const selIdx = options.findIndex((o) => o.selected && !o.disabled);
            setActiveIndex(selIdx >= 0 ? selIdx : findEdgeEnabledIndex(false));
          }
        }
      } else if (e.key === "Escape" && open) {
        e.preventDefault();
        e.stopPropagation();
        closeAndReturnFocus();
      }
    },
    [props.triggerDisabled, open, onOpenChange, findEdgeEnabledIndex, options, closeAndReturnFocus],
  );

  const handleListboxKeyDown = useCallback(
    (e: ReactKeyboardEvent<HTMLDivElement>) => {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setActiveIndex((prev) =>
          prev < 0 ? findEdgeEnabledIndex(false) : findNextEnabledIndex(prev, 1),
        );
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        setActiveIndex((prev) =>
          prev < 0 ? findEdgeEnabledIndex(true) : findNextEnabledIndex(prev, -1),
        );
      } else if (e.key === "Home") {
        e.preventDefault();
        setActiveIndex(findEdgeEnabledIndex(false));
      } else if (e.key === "End") {
        e.preventDefault();
        setActiveIndex(findEdgeEnabledIndex(true));
      } else if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        if (activeIndex >= 0 && options[activeIndex]) {
          commitOption(options[activeIndex]);
        }
      } else if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        closeAndReturnFocus();
      } else if (e.key === "Tab") {
        onOpenChange(false);
      } else if (
        e.key.length === 1 &&
        !e.ctrlKey &&
        !e.metaKey &&
        !e.altKey
      ) {
        e.preventDefault();
        handleTypeahead(e.key);
      }
    },
    [
      activeIndex,
      options,
      findEdgeEnabledIndex,
      findNextEnabledIndex,
      commitOption,
      closeAndReturnFocus,
      onOpenChange,
      handleTypeahead,
    ],
  );

  const handleComboboxKeyDown = useCallback(
    (e: ReactKeyboardEvent<HTMLInputElement>) => {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (!open) {
          onOpenChange(true);
          setActiveIndex(findEdgeEnabledIndex(false));
        } else {
          setActiveIndex((prev) =>
            prev < 0 ? findEdgeEnabledIndex(false) : findNextEnabledIndex(prev, 1),
          );
        }
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        if (!open) {
          onOpenChange(true);
          setActiveIndex(findEdgeEnabledIndex(true));
        } else {
          setActiveIndex((prev) =>
            prev < 0 ? findEdgeEnabledIndex(true) : findNextEnabledIndex(prev, -1),
          );
        }
      } else if (e.key === "Home" && open && options.length > 0) {
        e.preventDefault();
        setActiveIndex(findEdgeEnabledIndex(false));
      } else if (e.key === "End" && open && options.length > 0) {
        e.preventDefault();
        setActiveIndex(findEdgeEnabledIndex(true));
      } else if (e.key === "Enter") {
        if (open && activeIndex >= 0 && options[activeIndex]) {
          e.preventDefault();
          commitOption(options[activeIndex]);
        } else if (open && options.length > 0 && !options[0].disabled) {
          e.preventDefault();
          commitOption(options[0]);
        }
      } else if (e.key === "Escape") {
        if (open) {
          e.preventDefault();
          e.stopPropagation();
          if (props.mode === "combobox" && props.clearQueryOnEscape) {
            props.onQueryChange("");
          }
          closeAndReturnFocus();
        }
      }
    },
    [
      open,
      onOpenChange,
      activeIndex,
      options,
      findEdgeEnabledIndex,
      findNextEnabledIndex,
      commitOption,
      closeAndReturnFocus,
      props,
    ],
  );

  const activeOptionId =
    open && activeIndex >= 0 && options[activeIndex]
      ? getOptionDomId(options[activeIndex].id)
      : undefined;

  // Group options if groupHeaders are provided in combobox mode
  const groupedSections = useMemo(() => {
    if (props.mode !== "combobox" || !props.groupHeaders) {
      return null;
    }
    const sections: Array<{
      groupKey: string | undefined;
      headerLabel: string | undefined;
      items: Array<{ option: AccessibleListboxOption<T>; index: number }>;
    }> = [];

    options.forEach((opt, idx) => {
      const last = sections[sections.length - 1];
      if (last && last.groupKey === opt.group) {
        last.items.push({ option: opt, index: idx });
      } else {
        sections.push({
          groupKey: opt.group,
          headerLabel: opt.group ? props.groupHeaders?.[opt.group] : undefined,
          items: [{ option: opt, index: idx }],
        });
      }
    });
    return sections;
  }, [options, props]);

  const renderOptionButton = (opt: AccessibleListboxOption<T>, idx: number) => {
    const isActive = idx === activeIndex;
    const isSelected = Boolean(opt.selected);
    const cls = optionClassName
      ? optionClassName(opt, { isActive, isSelected })
      : undefined;
    return (
      <button
        key={opt.id}
        id={getOptionDomId(opt.id)}
        ref={(el) => {
          if (el) optionRefs.current.set(opt.id, el);
          else optionRefs.current.delete(opt.id);
        }}
        type="button"
        role="option"
        tabIndex={-1}
        aria-selected={isSelected}
        disabled={opt.disabled}
        className={cls}
        onMouseEnter={() => {
          if (!opt.disabled) setActiveIndex(idx);
        }}
        onMouseDown={(e) => {
          // Prevent stealing focus from combobox input before click fires
          e.preventDefault();
        }}
        onClick={() => commitOption(opt)}
      >
        {renderOption(opt, { isActive, isSelected })}
      </button>
    );
  };

  if (props.mode === "trigger") {
    return (
      <div className={wrapperClassName} ref={wrapperRef}>
        <button
          ref={triggerRef}
          id={triggerId}
          type="button"
          disabled={props.triggerDisabled}
          data-slot={props.triggerDataSlot}
          aria-haspopup="listbox"
          aria-expanded={open}
          aria-controls={open ? listboxId : undefined}
          aria-label={props.triggerAriaLabel}
          aria-describedby={props.triggerAriaDescribedBy}
          className={props.triggerClassName}
          onClick={() => onOpenChange(!open)}
          onKeyDown={handleTriggerKeyDown}
        >
          {props.renderTriggerContent()}
        </button>

        {open && (
          <div
            ref={listboxRef}
            id={listboxId}
            role="listbox"
            tabIndex={-1}
            aria-labelledby={triggerId}
            aria-label={listboxAriaLabel}
            aria-activedescendant={activeOptionId}
            className={popoverClassName}
            onKeyDown={handleListboxKeyDown}
          >
            {options.length === 0
              ? emptyContent
              : options.map((opt, idx) => renderOptionButton(opt, idx))}
          </div>
        )}
      </div>
    );
  }

  // Combobox mode
  const renderComboboxInput = () => (
    <input
      ref={resolvedInputRef}
      type="text"
      role="combobox"
      aria-expanded={open}
      aria-controls={open ? listboxId : undefined}
      aria-autocomplete="list"
      aria-activedescendant={activeOptionId}
      aria-label={props.inputAriaLabel}
      className={props.inputClassName}
      value={props.query}
      placeholder={props.inputPlaceholder}
      onFocus={() => {
        if (props.openOnInputFocus) {
          onOpenChange(true);
        }
      }}
      onChange={(e) => {
        props.onQueryChange(e.target.value);
        if (!open) onOpenChange(true);
      }}
      onKeyDown={handleComboboxKeyDown}
    />
  );

  const renderListboxContent = () => {
    if (options.length === 0) {
      return emptyContent ? (
        <div
          id={listboxId}
          role="listbox"
          aria-label={listboxAriaLabel || props.inputAriaLabel}
          className={listboxClassName}
        >
          {emptyContent}
        </div>
      ) : null;
    }

    if (groupedSections) {
      return (
        <div
          id={listboxId}
          role="listbox"
          aria-label={listboxAriaLabel || props.inputAriaLabel}
          className={listboxClassName}
        >
          {groupedSections.map((sec, sIdx) => {
            if (!sec.headerLabel) {
              return sec.items.map(({ option, index }) =>
                renderOptionButton(option, index),
              );
            }
            const groupLabelId = `${baseId}-grp-${sIdx}`;
            return (
              <div
                key={sec.groupKey || sIdx}
                role="group"
                aria-labelledby={groupLabelId}
              >
                <div
                  id={groupLabelId}
                  role="presentation"
                  className={props.groupLabelClassName}
                >
                  {sec.headerLabel}
                </div>
                {sec.items.map(({ option, index }) =>
                  renderOptionButton(option, index),
                )}
              </div>
            );
          })}
        </div>
      );
    }

    return (
      <div
        id={listboxId}
        role="listbox"
        aria-label={listboxAriaLabel || props.inputAriaLabel}
        className={listboxClassName}
      >
        {options.map((opt, idx) => renderOptionButton(opt, idx))}
      </div>
    );
  };

  if (props.hasTrigger) {
    return (
      <div className={wrapperClassName} ref={wrapperRef}>
        <button
          ref={triggerRef}
          id={triggerId}
          type="button"
          disabled={props.triggerDisabled}
          data-slot={props.triggerDataSlot}
          aria-haspopup="listbox"
          aria-expanded={open}
          aria-controls={open ? listboxId : undefined}
          aria-label={props.triggerAriaLabel}
          aria-describedby={props.triggerAriaDescribedBy}
          className={props.triggerClassName}
          onClick={() => onOpenChange(!open)}
          onKeyDown={handleTriggerKeyDown}
        >
          {props.renderTriggerContent?.()}
        </button>

        {open && (
          <div className={popoverClassName}>
            <div className={props.searchWrapClassName}>
              {props.searchIcon}
              {renderComboboxInput()}
            </div>
            {renderListboxContent()}
            {footerContent}
          </div>
        )}
      </div>
    );
  }

  // Inline combobox (input always visible, listbox popover below)
  return (
    <div className={wrapperClassName} ref={wrapperRef}>
      {renderComboboxInput()}
      {open && (
        <div className={popoverClassName}>
          {renderListboxContent()}
          {footerContent}
        </div>
      )}
    </div>
  );
}

import { useMemo, useState } from "react";

export type SortDir = "asc" | "desc";

export interface ColumnAccessor<T, K extends string> {
  key: K;
  getValue: (row: T) => string | number | null | undefined;
}

/**
 * Lightweight headless sorting & filtering hook inspired by TanStack Table.
 */
export function useHeadlessTable<T, K extends string>(opts: {
  rows: readonly T[];
  columns: readonly ColumnAccessor<T, K>[];
  initialSortKey: K;
  initialSortDir?: SortDir;
  initialSearch?: string;
  searchFilter?: (row: T, query: string) => boolean;
}) {
  const [sortKey, setSortKey] = useState<K>(opts.initialSortKey);
  const [sortDir, setSortDir] = useState<SortDir>(opts.initialSortDir ?? "desc");
  const [searchQuery, setSearchQuery] = useState(opts.initialSearch ?? "");

  const toggleSort = (key: K) => {
    if (sortKey === key) {
      setSortDir((prev) => (prev === "desc" ? "asc" : "desc"));
    } else {
      setSortKey(key);
      setSortDir("desc");
    }
  };

  const sortedRows = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    const filtered =
      q && opts.searchFilter
        ? opts.rows.filter((r) => opts.searchFilter?.(r, q))
        : opts.rows;

    const col = opts.columns.find((c) => c.key === sortKey);
    if (!col || filtered.length <= 1) {
      return filtered === opts.rows ? [...filtered] : filtered;
    }
    const mult = sortDir === "asc" ? 1 : -1;
    const compare = (a: T, b: T): number => {
      const va = col.getValue(a);
      const vb = col.getValue(b);
      if (va == null && vb == null) return 0;
      if (va == null) return 1;
      if (vb == null) return -1;
      if (typeof va === "number" && typeof vb === "number") {
        return (va - vb) * mult;
      }
      return String(va).localeCompare(String(vb)) * mult;
    };

    let alreadySorted = true;
    for (let i = 1; i < filtered.length; i++) {
      if (compare(filtered[i - 1], filtered[i]) > 0) {
        alreadySorted = false;
        break;
      }
    }
    if (alreadySorted) {
      return filtered === opts.rows ? [...filtered] : filtered;
    }
    return [...filtered].sort(compare);
  }, [opts.rows, opts.columns, opts.searchFilter, sortKey, sortDir, searchQuery]);

  const ariaSort = (key: K): "ascending" | "descending" | "none" => {
    if (sortKey !== key) return "none";
    return sortDir === "asc" ? "ascending" : "descending";
  };

  return {
    sortKey,
    sortDir,
    toggleSort,
    ariaSort,
    searchQuery,
    setSearchQuery,
    sortedRows,
  };
}

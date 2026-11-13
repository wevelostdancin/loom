import { useMemo, useState, type KeyboardEvent, type ReactNode } from "react";

import "./ui.css";

export type SortDirection = "asc" | "desc";

export interface DataTableSort {
  columnId: string;
  direction: SortDirection;
}

export interface DataTableColumn<T> {
  /** Stable column id, also used as the sort key. */
  id: string;
  header: ReactNode;
  cell: (row: T) => ReactNode;
  /** Providing a value makes the column sortable. */
  sortValue?: (row: T) => string | number;
  /** Right-aligns the column and switches on tabular numerals. */
  numeric?: boolean;
  /** Renders the cell as a row header (`<th scope="row">`). */
  rowHeader?: boolean;
  className?: string;
  headerClassName?: string;
}

export interface DataTableProps<T> {
  /** Accessible name of the table. */
  label: string;
  columns: readonly DataTableColumn<T>[];
  rows: readonly T[];
  rowKey: (row: T, index: number) => string;
  /** Shows skeleton rows instead of data. */
  loading?: boolean;
  /** Marks the scroll container busy while a background refresh runs. */
  busy?: boolean;
  loadingRows?: number;
  loadingLabel?: string;
  empty?: ReactNode;
  initialSort?: DataTableSort | null;
  /** Makes every row focusable and activatable with Enter/Space. */
  onRowActivate?: (row: T) => void;
  isRowActive?: (row: T) => boolean;
  rowClassName?: (row: T) => string | undefined;
  /** Rendered under the table, inside the panel but outside the scroll area. */
  footer?: ReactNode;
  /** Rendered inside `<tfoot>` — a totals row for numeric tables. */
  footerRow?: ReactNode;
  className?: string;
  containerClassName?: string;
}

function compareValues(left: string | number, right: string | number): number {
  if (typeof left === "number" && typeof right === "number") return left - right;
  return String(left).localeCompare(String(right), "ru", {
    numeric: true,
    sensitivity: "base",
  });
}

export function DataTable<T>({
  label,
  columns,
  rows,
  rowKey,
  loading = false,
  busy,
  loadingRows = 5,
  loadingLabel = "Загружаю данные…",
  empty,
  initialSort = null,
  onRowActivate,
  isRowActive,
  rowClassName,
  footer,
  footerRow,
  className,
  containerClassName,
}: DataTableProps<T>) {
  const [sort, setSort] = useState<DataTableSort | null>(initialSort);

  const sortedRows = useMemo(() => {
    if (!sort) return rows;
    const column = columns.find((item) => item.id === sort.columnId);
    if (!column?.sortValue) return rows;
    const readValue = column.sortValue;
    return rows
      .map((row, index) => ({ row, index, value: readValue(row) }))
      .sort((left, right) => {
        const order = compareValues(left.value, right.value);
        const directed = sort.direction === "asc" ? order : -order;
        // Stable tie-break: identical values keep the source order.
        return directed === 0 ? left.index - right.index : directed;
      })
      .map((item) => item.row);
  }, [columns, rows, sort]);

  const toggleSort = (column: DataTableColumn<T>): void => {
    if (!column.sortValue) return;
    setSort((previous) => {
      if (previous?.columnId !== column.id) return { columnId: column.id, direction: "asc" };
      if (previous.direction === "asc") return { columnId: column.id, direction: "desc" };
      return null;
    });
  };

  const isBusy = busy ?? loading;

  const activate = (row: T): void => {
    onRowActivate?.(row);
  };

  const onRowKeyDown = (event: KeyboardEvent<HTMLTableRowElement>, row: T): void => {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    activate(row);
  };

  return (
    <div className={["ui-table", containerClassName].filter(Boolean).join(" ")}>
      <div className="ui-table-scroll" aria-busy={isBusy ? "true" : undefined}>
        {loading ? (
          <span className="ui-sr-only" role="status">
            {loadingLabel}
          </span>
        ) : null}
        <table className={className} aria-label={label}>
          <thead>
            <tr>
              {columns.map((column) => {
                const sortable = Boolean(column.sortValue);
                const direction = sort?.columnId === column.id ? sort.direction : null;
                const ariaSort = sortable
                  ? direction === null
                    ? "none"
                    : direction === "asc"
                      ? "ascending"
                      : "descending"
                  : undefined;
                return (
                  <th
                    key={column.id}
                    scope="col"
                    className={column.headerClassName}
                    data-numeric={column.numeric ? "true" : undefined}
                    aria-sort={ariaSort}
                  >
                    {sortable ? (
                      <button
                        type="button"
                        className="ui-th-sort"
                        onClick={() => toggleSort(column)}
                      >
                        <span>{column.header}</span>
                        <span className="ui-sort-arrow" aria-hidden="true" />
                      </button>
                    ) : (
                      column.header
                    )}
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {loading ? (
              Array.from({ length: loadingRows }, (_, index) => (
                // biome-ignore lint/a11y/noAriaHiddenOnFocusable: a loading placeholder has no focusable content and must stay out of the a11y tree.
                <tr key={`skeleton-${index}`} className="ui-skeleton-row" aria-hidden="true">
                  <td colSpan={columns.length}>
                    <div className="skeleton ui-skeleton-line" />
                  </td>
                </tr>
              ))
            ) : rows.length === 0 ? (
              empty ? (
                <tr className="ui-empty-row">
                  <td colSpan={columns.length}>{empty}</td>
                </tr>
              ) : null
            ) : (
              sortedRows.map((row, index) => {
                const active = isRowActive?.(row) ?? false;
                return (
                  <tr
                    key={rowKey(row, index)}
                    className={[onRowActivate ? "ui-row-clickable" : undefined, rowClassName?.(row)]
                      .filter(Boolean)
                      .join(" ")}
                    data-active={active ? "true" : undefined}
                    tabIndex={onRowActivate ? 0 : undefined}
                    onClick={onRowActivate ? () => activate(row) : undefined}
                    onKeyDown={onRowActivate ? (event) => onRowKeyDown(event, row) : undefined}
                  >
                    {columns.map((column) => {
                      const content = column.cell(row);
                      return column.rowHeader ? (
                        <th
                          key={column.id}
                          scope="row"
                          className={column.className}
                          data-numeric={column.numeric ? "true" : undefined}
                        >
                          {content}
                        </th>
                      ) : (
                        <td
                          key={column.id}
                          className={column.className}
                          data-numeric={column.numeric ? "true" : undefined}
                        >
                          {content}
                        </td>
                      );
                    })}
                  </tr>
                );
              })
            )}
          </tbody>
          {footerRow ? <tfoot>{footerRow}</tfoot> : null}
        </table>
      </div>
      {footer ? <div className="ui-table-footer">{footer}</div> : null}
    </div>
  );
}

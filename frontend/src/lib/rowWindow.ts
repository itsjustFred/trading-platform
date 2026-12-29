/**
 * Which rows of a long table to put into the page.
 *
 * `top` is the top edge of the first row relative to the top of the viewport
 * (negative once scrolled past). Always inside `0..count`, `end` exclusive.
 */
export function rowWindow(
  top: number,
  viewportHeight: number,
  rowHeight: number,
  count: number,
  overscan: number,
): { start: number; end: number } {
  if (!(rowHeight > 0)) return { start: 0, end: Math.min(count, 2 * overscan) };
  const first = Math.floor(-top / rowHeight) - overscan;
  const last = Math.ceil((viewportHeight - top) / rowHeight) + overscan;
  const end = Math.min(count, Math.max(last, 0));
  const start = Math.max(0, Math.min(first, end));
  // Out of view: keep a few rows, so that the table has its column widths.
  if (end - start < overscan) {
    return start === 0
      ? { start: 0, end: Math.min(count, overscan) }
      : { start: Math.max(0, end - overscan), end };
  }
  return { start, end };
}

/** Index of the row whose raw value takes the most characters, `-1` without rows. */
export function widestRow<T>(rows: readonly T[], read: (row: T) => string | number | null): number {
  let widest = -1;
  let length = -1;
  for (let index = 0; index < rows.length; index += 1) {
    const value = read(rows[index]);
    const size =
      typeof value === "number"
        ? // Digits before the point and the sign decide; decimals are rounded alike.
          Math.trunc(value).toString().length + (value < 0 && value > -1 ? 1 : 0)
        : (value?.length ?? 0);
    if (size > length) {
      length = size;
      widest = index;
    }
  }
  return widest;
}

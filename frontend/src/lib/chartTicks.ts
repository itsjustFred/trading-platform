/**
 * Time-axis tick labels for the equity charts. lightweight-charts picks the
 * tick granularity (year, month, day, time); its default day label is a bare
 * day-of-month ("27"), which reads as nothing at the edge of a multi-year
 * curve. Every tick below year level carries enough to be unambiguous.
 */

/** Mirrors lightweight-charts' `TickMarkType` numeric values. */
export const TICK_YEAR = 0;
export const TICK_MONTH = 1;
export const TICK_DAY_OF_MONTH = 2;
export const TICK_TIME = 3;
export const TICK_TIME_WITH_SECONDS = 4;

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

type TickTime = number | string | { year: number; month: number; day: number };

function toUtcDate(time: TickTime): Date | null {
  if (typeof time === "number") return new Date(time * 1000);
  if (typeof time === "string") {
    const parsed = Date.parse(time);
    return Number.isFinite(parsed) ? new Date(parsed) : null;
  }
  return new Date(Date.UTC(time.year, time.month - 1, time.day));
}

/**
 * `2018` on a year boundary, `Jul '18` on a month tick (`Jan '19` for January,
 * so the year changes are visible), `27 Dec '26` on a day tick, `HH:MM` on a time tick.
 */
export function formatTimeTick(time: TickTime, tickType: number): string | null {
  const date = toUtcDate(time);
  if (!date || Number.isNaN(date.getTime())) return null;
  const year = date.getUTCFullYear();
  const shortYear = `'${String(year).slice(-2)}`;
  const month = MONTHS[date.getUTCMonth()];
  switch (tickType) {
    case TICK_YEAR:
      return String(year);
    case TICK_MONTH:
      return date.getUTCMonth() === 0 ? String(year) : `${month} ${shortYear}`;
    case TICK_DAY_OF_MONTH:
      return `${date.getUTCDate()} ${month} ${shortYear}`;
    default: {
      const hh = String(date.getUTCHours()).padStart(2, "0");
      const mm = String(date.getUTCMinutes()).padStart(2, "0");
      return `${hh}:${mm}`;
    }
  }
}

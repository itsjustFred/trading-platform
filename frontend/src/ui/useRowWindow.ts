import { useCallback, useEffect, useLayoutEffect, useState, type RefObject } from "react";

import { rowWindow } from "../lib/rowWindow";

const OVERSCAN = 20;
const DEFAULT_ROW_HEIGHT = 37;

/**
 * The rows of a table body near the visible part of the page, for rows of equal height.
 *
 * Works inside any scrolling ancestor: it looks at where the body is on the screen,
 * after every scroll, resize and change of the page's height.
 */
export function useRowWindow(
  bodyRef: RefObject<HTMLTableSectionElement | null>,
  count: number,
  enabled: boolean,
): { start: number; end: number; rowHeight: number } {
  const [range, setRange] = useState({
    start: 0,
    end: 2 * OVERSCAN,
    rowHeight: DEFAULT_ROW_HEIGHT,
  });

  const update = useCallback(() => {
    const body = bodyRef.current;
    if (!body || !enabled) return;
    const row = body.querySelector<HTMLTableRowElement>("tr[data-row]");
    const next = row?.nextElementSibling;
    const measured =
      row && next?.hasAttribute("data-row")
        ? next.getBoundingClientRect().top - row.getBoundingClientRect().top
        : 0;
    const top = body.getBoundingClientRect().top;
    setRange((now) => {
      const rowHeight = measured > 0 ? measured : now.rowHeight;
      const { start, end } = rowWindow(top, window.innerHeight, rowHeight, count, OVERSCAN);
      return now.start === start && now.end === end && now.rowHeight === rowHeight
        ? now
        : { start, end, rowHeight };
    });
  }, [bodyRef, count, enabled]);

  useLayoutEffect(update, [update]);

  useEffect(() => {
    if (!enabled) return;
    let frame = 0;
    const schedule = () => {
      if (frame === 0) {
        frame = requestAnimationFrame(() => {
          frame = 0;
          update();
        });
      }
    };
    // Scroll events do not bubble: capture the ones of every ancestor.
    window.addEventListener("scroll", schedule, { capture: true, passive: true });
    window.addEventListener("resize", schedule);
    const observer = new ResizeObserver(schedule);
    for (let node = bodyRef.current?.parentElement; node; node = node.parentElement) observer.observe(node);
    return () => {
      window.removeEventListener("scroll", schedule, { capture: true });
      window.removeEventListener("resize", schedule);
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  }, [bodyRef, enabled, update]);

  // The list can get shorter before the next update.
  const end = Math.min(range.end, count);
  return { start: Math.min(range.start, end), end, rowHeight: range.rowHeight };
}

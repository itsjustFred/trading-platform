/**
 * Run `task` now and again `intervalMs` after each run has finished; returns a
 * stop function.
 *
 * Unlike `setInterval`, a slow server never has two of these requests open at
 * once. The browser allows six HTTP/1.1 connections per host, so polls that
 * pile up block every other request, live controls included.
 */
export function startPolling(task: () => Promise<unknown>, intervalMs: number): () => void {
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | undefined;

  const run = () => {
    void task()
      // A failed poll is the task's to report; polling goes on either way.
      .catch(() => undefined)
      .finally(() => {
        if (!stopped) timer = setTimeout(run, intervalMs);
      });
  };
  run();

  return () => {
    stopped = true;
    clearTimeout(timer);
  };
}

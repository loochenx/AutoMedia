import { useIsFetching, useIsMutating } from "@tanstack/react-query";
import { useEffect, useState } from "react";

// A local request usually finishes inside 100ms.  Showing the bar immediately
// would mean a flicker on every click, so it only appears for work that is
// actually taking a moment.
const DELAY_MS = 250;

/**
 * The one place the whole app admits it is busy.
 *
 * Deliberately not a count of every request in flight: 任务中心 and 配置中心
 * poll every three seconds, and a bar that reacts to those would simply be on
 * all the time and stop meaning anything.  Only work someone is waiting for
 * counts -- a query with nothing to show yet, or a write on its way out.
 */
export function GlobalProgress() {
  const loading = useIsFetching({
    predicate: (query) => query.state.data === undefined,
  });
  const saving = useIsMutating();
  const busy = loading + saving > 0;
  const [visible, setVisible] = useState(false);

  useEffect(() => {
    if (!busy) {
      setVisible(false);
      return;
    }
    const timer = window.setTimeout(() => setVisible(true), DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [busy]);

  if (!visible) return null;
  return (
    <div
      className="global-progress"
      role="progressbar"
      aria-label="正在加载"
      aria-valuetext="进行中"
    />
  );
}

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";

// 和 styles.css 里那道手机断点是同一个数：页头折不折叠，得和侧栏换成底栏在同
// 一刻发生，不能各有各的宽度。
const COMPACT = "(max-width: 767px)";

/**
 * 手机上页头只放得下一个操作。四个按钮平分 390pt 之后，每个都不够宽到读完自己
 * 的名字，于是只留主操作，其余折进「更多」。
 *
 * jsdom 不实现 matchMedia，那里一律当桌面——组件测试断言的正是展开的那一面。
 */
export function useCompactHeader(): boolean {
  const query = () =>
    typeof window !== "undefined"
    && typeof window.matchMedia === "function"
    && window.matchMedia(COMPACT).matches;
  const [compact, setCompact] = useState(query);

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const media = window.matchMedia(COMPACT);
    const sync = () => setCompact(media.matches);
    sync();
    media.addEventListener("change", sync);
    return () => media.removeEventListener("change", sync);
  }, []);

  return compact;
}

// warning 是「写成功了，但结果不全对」——TMDB Key 存下了却 ping 不通就是
// 这一类。用 error 会说谎（东西确实保存了），用 success 也会说谎。
type ActionFeedback = {
  tone: "success" | "error" | "warning";
  message: string;
};

function actionErrorMessage(reason: unknown) {
  return reason instanceof Error ? reason.message : "操作失败，请稍后重试";
}

export function markFormSaved(target: Element | null) {
  target?.closest("form, dialog")?.dispatchEvent(new CustomEvent("automedia:form-saved", { bubbles: true }));
}

/**
 * Small, page-local action state for user initiated writes.  Queries remain
 * quiet, while buttons always get a visible result instead of failing through
 * an unobserved promise.
 */
export function useActionFeedback() {
  const inFlight = useRef(false);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<ActionFeedback | null>(null);

  const run = useCallback(async <T,>(
    operation: () => Promise<T>,
    successMessage?: string | ((value: T) => string),
    options?: { commitDraft?: boolean; target?: Element | null },
  ): Promise<T | undefined> => {
    if (inFlight.current) return undefined;
    inFlight.current = true;
    const scope = options?.target ?? document.activeElement?.closest("form, dialog") ?? null;
    setBusy(true);
    setFeedback(null);
    try {
      const value = await operation();
      if (options?.commitDraft) markFormSaved(scope);
      if (successMessage) {
        setFeedback({
          tone: "success",
          message: typeof successMessage === "function"
            ? successMessage(value)
            : successMessage,
        });
      }
      return value;
    } catch (reason) {
      setFeedback({ tone: "error", message: actionErrorMessage(reason) });
      return undefined;
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }, []);

  // `report` exists for results produced by a nested component that is about to
  // unmount — a dialog closing on success has nowhere left to show its notice.
  return { busy, feedback, run, clearFeedback: () => setFeedback(null), report: setFeedback };
}

// One focused edit is a single Back stop. Keep the token in memory, never in
// the URL/history state: returning with Back starts a new edit, not a replace
// of a previously committed search. Discrete filters/paging always push.
export function useFilterNavigation() {
  const [params] = useSearchParams();
  const location = useLocation();
  const navigate = useNavigate();
  const pending = useRef(params);
  const lastEdit = useRef<{ session: symbol; path: string; search: string; key?: string } | null>(null);
  useLayoutEffect(() => {
    pending.current = params;
    const edit = lastEdit.current;
    if (!edit) return;
    // <Routes location={...}> gives nested routes a synthetic POP action.
    // Bind an edit to its actual entry key, not that action or just its URL.
    if (edit.path !== location.pathname || edit.search !== params.toString() ||
      (edit.key !== undefined && edit.key !== location.key)) lastEdit.current = null;
    else edit.key = location.key;
  }, [location.key, location.pathname, params]);

  function write(mutate: (next: URLSearchParams) => void, session?: symbol) {
    const previous = pending.current.toString();
    const next = new URLSearchParams(pending.current);
    mutate(next);
    const search = next.toString();
    if (search === previous) return;
    const replace = !!session && lastEdit.current?.session === session &&
      lastEdit.current.path === location.pathname && lastEdit.current.search === previous;
    pending.current = next;
    lastEdit.current = session ? { session, path: location.pathname, search } : null;
    void navigate({ pathname: location.pathname, search, hash: location.hash }, {
      replace, preventScrollReset: !!session, state: location.state,
    });
  }

  return { params, write };
}

export function useFilters<T extends Record<string, string>>(
  defaults: T,
): [T, (key: keyof T, value: string, session?: symbol) => void, () => void, (changes: Record<string, string>) => void] {
  const { params, write } = useFilterNavigation();
  const values = Object.fromEntries(
    Object.entries(defaults).map(([key, fallback]) => [
      key,
      params.get(key) ?? fallback,
    ]),
  ) as T;
  const apply = (changes: Record<string, string>, session?: symbol) => write(next => {
    const before = next.toString();
    for (const [key, value] of Object.entries(changes)) {
      if (!Object.hasOwn(defaults, key)) continue;
      if (!value || value === defaults[key]) next.delete(key);
      else next.set(key, value);
    }
    if (next.toString() !== before) next.delete("cursor");
  }, session);
  const reset = () => write(next => {
    for (const key of Object.keys(defaults)) next.delete(key);
    next.delete("cursor");
  });
  return [values, (key, value, session) => apply({ [key]: value }, session), reset, apply];
}

export function useDebouncedValue<T>(value: T, delay = 300): T {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(value), delay);
    return () => clearTimeout(timer);
  }, [value, delay]);
  return settled;
}

/**
 * 仅在当前标签页可见时轮询；切回前台自动恢复轮询。
 */
export function useVisiblePollInterval(intervalMs: number, enabled = true): number | false {
  const [visible, setVisible] = useState(() => (
    typeof document === "undefined" ? true : !document.hidden
  ));

  useEffect(() => {
    if (typeof document === "undefined") return;
    const sync = () => setVisible(!document.hidden);
    document.addEventListener("visibilitychange", sync);
    return () => document.removeEventListener("visibilitychange", sync);
  }, []);

  return enabled && visible ? intervalMs : false;
}

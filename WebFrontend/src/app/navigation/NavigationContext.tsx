import { Button } from "@/components/ui/button";
import { type ReactNode, useCallback, useEffect, useLayoutEffect, useRef } from "react";
import { type BlockerFunction, useBeforeUnload, useBlocker, useLocation, useNavigationType } from "react-router-dom";
import { Dialog } from "../../shared/ui";
import { posterListPosition } from "../../shared/components/posterReturn";
import { DraftContext, type DraftOptions, type DraftRegistry } from "./DraftContext";
export { useIgnoreDraftParams, useUnsavedChanges } from "./DraftContext";

function stripParams(search: string, ignored: Iterable<string>): string {
  const params = new URLSearchParams(search);
  for (const key of ignored) params.delete(key);
  return params.toString();
}

export function NavigationProvider({ children }: { children: ReactNode }) {
  const drafts = useRef(new Map<string, DraftOptions | undefined>());
  const ignoredRules = useRef(new Map<string, readonly string[]>());
  const registry = useRef<DraftRegistry>({
    set: (id, dirty, options) => {
      if (dirty) drafts.current.set(id, options);
      else drafts.current.delete(id);
    },
    setIgnoredParams: (id, params) => {
      if (params?.length) ignoredRules.current.set(id, params);
      else ignoredRules.current.delete(id);
    },
  });
  const blocker = useBlocker(useCallback<BlockerFunction>(({ currentLocation, nextLocation }) => {
    if (!drafts.current.size) return false;
    if (nextLocation.pathname === currentLocation.pathname) {
      const ignored = new Set<string>();
      for (const options of drafts.current.values()) {
        for (const key of options?.ignoreParams ?? []) ignored.add(key);
      }
      for (const keys of ignoredRules.current.values()) {
        for (const key of keys) ignored.add(key);
      }
      if (ignored.size > 0 && stripParams(currentLocation.search, ignored) === stripParams(nextLocation.search, ignored)) {
        return false;
      }
    }
    return currentLocation.pathname !== nextLocation.pathname || currentLocation.search !== nextLocation.search;
  }, []));
  useBeforeUnload(useCallback((event) => {
    if (!drafts.current.size) return;
    event.preventDefault();
    event.returnValue = "";
  }, []));
  return <DraftContext.Provider value={registry.current}>
    <RouteScroll />
    {children}
    {blocker.state === "blocked" && <Dialog title="有尚未保存的修改" presentation="sheet" onClose={() => blocker.reset()}>
      <p>离开后，本次修改将丢失。</p>
      <div className="button-row dialog-footer">
        <Button variant="outline" type="button" onClick={() => blocker.reset()}>继续编辑</Button>
        <Button variant="destructive" type="button" onClick={() => { drafts.current.clear(); blocker.proceed(); }}>放弃修改并离开</Button>
      </div>
    </Dialog>}
  </DraftContext.Provider>;
}

const positions = new Map<string, number>();

function RouteScroll() {
  const location = useLocation();
  const navigation = useNavigationType();
  const key = location.pathname + location.search;
  const search = new URLSearchParams(location.search).toString();
  const posterReturn = posterListPosition(location, location.pathname + (search ? `?${search}` : ""));
  const current = useRef(key);
  const previousPath = useRef(location.pathname);
  useEffect(() => {
    const remember = () => positions.set(current.current, window.scrollY);
    const previous = window.history.scrollRestoration;
    window.history.scrollRestoration = "manual";
    window.addEventListener("scroll", remember, { passive: true });
    return () => {
      window.removeEventListener("scroll", remember);
      window.history.scrollRestoration = previous;
    };
  }, []);
  useLayoutEffect(() => {
    current.current = key;
    if (previousPath.current === location.pathname) return;
    const section = (path: string) => /^\/(?:system|config|manage)(?:\/|$)/.test(path) ? "system" : path.split("/")[1];
    const freshSection = navigation !== "POP" && section(previousPath.current) !== section(location.pathname);
    previousPath.current = location.pathname;
    if (posterReturn) return; // The poster wall restores its position when its cards have mounted.
    // A deep-linked episode owns the viewport once its grid is rendered.
    if (/^\/subscriptions\/[^/]+$/.test(location.pathname) && /^\d+x\d+$/.test(new URLSearchParams(location.search).get("episode") ?? "")) return;
    // An explicit main-navigation visit is a fresh start; browser Back restores
    // the saved viewport. List/detail links retain their existing restoration.
    const target = freshSection ? 0 : positions.get(key) || 0;
    // A redirect or query normalization can cancel the pending animation frame.
    if (freshSection) window.scrollTo({ top: 0, behavior: "instant" });
    let frame = 0;
    const restore = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => window.scrollTo({ top: target, behavior: "instant" }));
    };
    restore();
    const observer = new ResizeObserver(restore);
    observer.observe(document.body);
    const stop = () => { observer.disconnect(); cancelAnimationFrame(frame); };
    const timer = window.setTimeout(stop, 2500);
    window.addEventListener("pointerdown", stop, { once: true });
    window.addEventListener("wheel", stop, { once: true });
    return () => {
      observer.disconnect(); cancelAnimationFrame(frame); window.clearTimeout(timer);
      window.removeEventListener("pointerdown", stop); window.removeEventListener("wheel", stop);
    };
  }, [key, location.pathname, location.search, navigation, posterReturn]);
  return null;
}

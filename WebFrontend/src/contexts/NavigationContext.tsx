import { type ReactNode, useCallback, useEffect, useLayoutEffect, useRef } from "react";
import { type BlockerFunction, useBeforeUnload, useBlocker, useLocation } from "react-router-dom";
import { Dialog } from "../components/UI";
import { posterListPosition } from "../components/posterReturn";
import { DraftContext, type DraftRegistry } from "./DraftContext";
export { useUnsavedChanges } from "./DraftContext";

function onlyIntakeReceiptChanged(currentSearch: string, nextSearch: string): boolean {
  const current=new URLSearchParams(currentSearch), next=new URLSearchParams(nextSearch);
  if(current.get("action")!=="message" || next.get("action")!=="message") return false;
  current.delete("intakeOp"); next.delete("intakeOp");
  return current.toString()===next.toString();
}

export function NavigationProvider({ children }: { children: ReactNode }) {
  const drafts = useRef(new Set<string>());
  const registry = useRef<DraftRegistry>({
    set: (id, dirty) => { if (dirty) drafts.current.add(id); else drafts.current.delete(id); },
  });
  const blocker = useBlocker(useCallback<BlockerFunction>(({ currentLocation, nextLocation }) => {
    if (!drafts.current.size) return false;
    if (nextLocation.pathname === currentLocation.pathname) {
      if (currentLocation.pathname === "/resources"
        && onlyIntakeReceiptChanged(currentLocation.search,nextLocation.search)) return false;
      const a=new URLSearchParams(currentLocation.search), b=new URLSearchParams(nextLocation.search);
      const action=a.get("action");
      if (action === b.get("action") &&
        ((currentLocation.pathname === "/resources" && action === "message") ||
        (/^\/subscriptions\/[^/]+$/.test(currentLocation.pathname) && action === "pack"))) {
        a.delete("packOp");b.delete("packOp");
        if (a.toString()===b.toString()) return false;
      }
    }
    // The manual import page holds group drafts above the filters and readers.
    // Read-only selection changes keep the editor mounted; leaving still blocks.
    if (currentLocation.pathname === "/library/import" && nextLocation.pathname === currentLocation.pathname) {
      const context = (search: string) => {
        const params = new URLSearchParams(search);
        for (const key of ["run", "group", "status", "offset"]) params.delete(key);
        return params.toString();
      };
      if (context(currentLocation.search) === context(nextLocation.search)) return false;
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
        <button type="button" onClick={() => blocker.reset()}>继续编辑</button>
        <button type="button" className="danger" onClick={() => { drafts.current.clear(); blocker.proceed(); }}>放弃修改并离开</button>
      </div>
    </Dialog>}
  </DraftContext.Provider>;
}

const positions = new Map<string, number>();

function RouteScroll() {
  const location = useLocation();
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
    previousPath.current = location.pathname;
    if (posterReturn) return; // The poster wall restores its position when its cards have mounted.
    const target = positions.get(key) || 0;
    let frame = 0;
    const restore = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => window.scrollTo({ top: target, behavior: "instant" }));
    };
    restore();
    const observer = new ResizeObserver(restore);
    observer.observe(document.body);
    const stop = () => observer.disconnect();
    const timer = window.setTimeout(stop, 2500);
    window.addEventListener("pointerdown", stop, { once: true });
    window.addEventListener("wheel", stop, { once: true });
    return () => {
      observer.disconnect(); cancelAnimationFrame(frame); window.clearTimeout(timer);
      window.removeEventListener("pointerdown", stop); window.removeEventListener("wheel", stop);
    };
  }, [key, location.pathname, posterReturn]);
  return null;
}

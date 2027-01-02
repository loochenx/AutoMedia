import { Button } from "@/components/ui/button";
import { createElement, type FunctionComponent, lazy, useSyncExternalStore } from "react";

// Vite records a CSS dependency as seen *before* loading it. A second import
// can skip the broken stylesheet and appear successful, so never retry it.
const failedStyles = new Set<string>();
const styleRequests = new Map<string, Promise<void>>();
const verifiedStyleErrors = new WeakSet<Error>();
function recordStyleError(event: Event) {
  const error = (event as Event & { payload?: unknown }).payload;
  if (!(error instanceof Error)) return;
  const asset = /^Unable to preload CSS for (\/assets\/([\w-]+)-[\w-]{8}\.css)$/.exec(error.message);
  if (!asset) return;
  // Only a Vite error for a generated, same-origin stylesheet actually linked
  // by this document. Never evaluate another URL or look at generic errors.
  const href = new URL(asset[1], window.location.origin).href;
  if (!Array.from(document.querySelectorAll<HTMLLinkElement>('link[rel="stylesheet"]')).some(link => link.href === href)) return;
  verifiedStyleErrors.add(error);
  failedStyles.add(asset[2]);
}

// Check only a rejection from import(), never a render, API or mutation error.
function isModuleFetchFailure(error: unknown): boolean {
  return error instanceof TypeError && /^(?:Failed to fetch dynamically imported module(?:$|:)|error loading dynamically imported module(?:$|:)|Importing a module script failed\.?$)/i.test(error.message);
}
function isStyleFailure(error: unknown): boolean {
  return error instanceof Error && verifiedStyleErrors.has(error);
}

function RefreshScreen({ style = false }: { style?: boolean }) {
  return <section className="empty" role="alert">
    <p>{style ? "页面样式未能加载" : "仍无法加载页面资源"}</p>
    <p>刷新可能丢失未保存的内容。</p>
    <Button variant="outline" type="button" onClick={() => window.location.reload()}>刷新当前页</Button>
  </section>;
}

export function lazyScreen<F extends FunctionComponent<never>>(load: () => Promise<F>, sharedStyle?: string, retryLoad?: () => Promise<F>) {
  type Props = Parameters<F> extends [] ? object : NonNullable<Parameters<F>[0]>;
  // Recovery belongs to the lazy module, not an individual mounted screen.
  // An in-flight retry remains in-flight after leaving and returning, and its
  // terminal outcome must be published to every current mount.
  type State = { status: "idle" | "loading" } |
    { status: "ready"; component: FunctionComponent<Props> } |
    { status: "failed"; error: unknown };
  let state: State = {status:"idle"};
  const listeners = new Set<() => void>();
  const getSnapshot = () => state;
  const subscribe = (listener: () => void) => {
    listeners.add(listener);
    return () => { listeners.delete(listener); };
  };
  const publish = (next: State) => {
    state = next;
    for (const listener of [...listeners]) listener();
  };
  const styleBlocked = () => sharedStyle !== undefined && failedStyles.has(sharedStyle);
  const StyleRecovery = () => <RefreshScreen style />;
  async function loadOneScreen(retrying: boolean): Promise<FunctionComponent<Props>> {
    if (styleBlocked()) return StyleRecovery;
    // Scope the Vite preload listener to this import; never prevent the default
    // rejection. Verify the exact error object, not just its display text.
    const listener = (event: Event) => recordStyleError(event);
    window.addEventListener("vite:preloadError", listener);
    try {
      const component = await (retrying && retryLoad ? retryLoad() : load()) as FunctionComponent<Props>;
      return styleBlocked() ? StyleRecovery : component;
    } catch (error) {
      if (isStyleFailure(error)) return StyleRecovery;
      throw error;
    } finally {
      window.removeEventListener("vite:preloadError", listener);
    }
  }
  function loadScreen(retrying = false): Promise<FunctionComponent<Props>> {
    if (!sharedStyle) return loadOneScreen(retrying);
    // Vite skips a stylesheet as soon as another import starts loading it.
    // Serialize imports in this documented shared-style group, including a
    // route change while the first import is still unresolved.
    const current = (styleRequests.get(sharedStyle) ?? Promise.resolve()).then(() => loadOneScreen(retrying));
    const settled = current.then(() => undefined, () => undefined);
    styleRequests.set(sharedStyle, settled);
    return current.finally(() => {
      if (styleRequests.get(sharedStyle) === settled) styleRequests.delete(sharedStyle);
    });
  }
  function retryImport() {
    // Atomically claim the one retry before constructing a URL or starting any
    // work. Neither a stale DOM click nor multiple Recovery mounts can reopen
    // a pending, recovered, or permanently failed request.
    if (state.status !== "idle") return;
    publish({status:"loading"});
    void loadScreen(true).then(
      component => publish({status:"ready",component}),
      error => publish({status:"failed",error}),
    );
  }

  function Recovery(props: Props) {
    const current = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
    if (current.status === "ready") return createElement(current.component, props);
    if (current.status === "failed") {
      if (!isModuleFetchFailure(current.error)) throw current.error;
      return <RefreshScreen />;
    }
    if (styleBlocked()) return <StyleRecovery />;
    return <section className="empty" role="alert" aria-busy={current.status === "loading"}>
      <p>页面资源未能加载</p>
      <Button variant="outline" type="button" disabled={current.status === "loading"} onClick={retryImport}>{current.status === "loading" ? "正在重试…" : "重试加载"}</Button>
    </section>;
  }

  return lazy(async () => {
    try { return { default: await loadScreen() }; }
    catch (error) {
      if (!isModuleFetchFailure(error)) throw error;
      return { default: Recovery };
    }
  });
}

import { Button } from "@/components/ui/button";
import { createElement, type FunctionComponent, lazy, useState } from "react";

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
  let recovered: FunctionComponent<Props> | null = null;
  let inFlight: Promise<void> | null = null;
  let alternateFailure: { error: unknown } | null = null;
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
    if (alternateFailure) return Promise.reject(alternateFailure.error);
    return inFlight ??= loadScreen(true).then(screen => { recovered = screen; }, error => {
      // An alternate executable URL is attempted at most once per document,
      // even if a user navigates away and back while it is failing.
      if (retryLoad) alternateFailure = {error};
      throw error;
    }).finally(() => { inFlight = null; });
  }

  function Recovery(props: Props) {
    const [state, setState] = useState<"idle" | "loading" | "failed" | "ready" | { error: unknown }>("idle");
    if (typeof state === "object") throw state.error;
    if (recovered) return createElement(recovered, props);
    if (alternateFailure && !isModuleFetchFailure(alternateFailure.error)) throw alternateFailure.error;
    if (alternateFailure) return <RefreshScreen />;
    if (styleBlocked()) return <StyleRecovery />;
    if (state === "failed") return <RefreshScreen />;
    return <section className="empty" role="alert" aria-busy={state === "loading"}>
      <p>页面资源未能加载</p>
      <Button variant="outline" type="button" disabled={state === "loading"} onClick={() => {
        // Failed modules can stay cached even after reload (WebKit). Only
        // explicitly equipped routes have a verified alternate URL. Other
        // routes retain the regular single in-place attempt.
        setState("loading");
        void retryImport().then(() => setState("ready"), error =>
          setState(isModuleFetchFailure(error) ? "failed" : { error }));
      }}>{state === "loading" ? "正在重试…" : "重试加载"}</Button>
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

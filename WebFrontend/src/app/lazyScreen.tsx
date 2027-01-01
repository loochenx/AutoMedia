import { Button } from "@/components/ui/button";
import { createElement, type FunctionComponent, lazy, useState } from "react";

// Check only a rejection from import(), never a render, API or mutation error.
function isModuleFetchFailure(error: unknown): boolean {
  return error instanceof TypeError && /^(?:Failed to fetch dynamically imported module(?:$|:)|error loading dynamically imported module(?:$|:)|Importing a module script failed\.?$)/i.test(error.message);
}

export function lazyScreen<F extends FunctionComponent<never>>(load: () => Promise<F>) {
  type Props = Parameters<F> extends [] ? object : NonNullable<Parameters<F>[0]>;
  let recovered: FunctionComponent<Props> | null = null;
  let inFlight: Promise<void> | null = null;
  function retryImport() {
    return inFlight ??= load().then(screen => { recovered = screen as FunctionComponent<Props>; })
      .finally(() => { inFlight = null; });
  }

  function Recovery(props: Props) {
    const [state, setState] = useState<"idle" | "loading" | "failed" | "ready" | { error: unknown }>("idle");
    if (typeof state === "object") throw state.error;
    if (recovered) return createElement(recovered, props);
    return <section className="empty" role="alert" aria-busy={state === "loading"}>
      <p>{state === "failed" ? "仍无法加载页面资源" : "页面资源未能加载"}</p>
      {state === "failed" ? <>
        <p>刷新可能丢失未保存的内容。</p>
        <Button variant="outline" type="button" onClick={() => window.location.reload()}>刷新当前页</Button>
      </> : <Button variant="outline" type="button" disabled={state === "loading"} onClick={() => {
        // Browsers may cache rejected module URLs until document reload. Make
        // one user-initiated attempt in place before offering a manual reload.
        setState("loading");
        void retryImport().then(() => setState("ready"), error =>
          setState(isModuleFetchFailure(error) ? "failed" : { error }));
      }}>{state === "loading" ? "正在重试…" : "重试加载"}</Button>}
    </section>;
  }

  return lazy(async () => {
    try { return { default: await load() as FunctionComponent<Props> }; }
    catch (error) {
      if (!isModuleFetchFailure(error)) throw error;
      return { default: Recovery };
    }
  });
}

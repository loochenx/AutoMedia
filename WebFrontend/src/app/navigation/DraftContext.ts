import { createContext, useCallback, useContext, useEffect, useId } from "react";

export type DraftOptions = {
  /** Same-pathname query params that may change without triggering the unsaved-changes guard. */
  ignoreParams?: readonly string[];
};

export type DraftRegistry = {
  set: (id: string, dirty: boolean, options?: DraftOptions) => void;
  setIgnoredParams: (id: string, params: readonly string[] | null) => void;
};

export const DraftContext = createContext<DraftRegistry | null>(null);

export function useUnsavedChanges(dirty: boolean, options?: DraftOptions) {
  const registry = useContext(DraftContext);
  const id = useId();
  const ignoreKey = options?.ignoreParams?.join("\0") ?? "";
  useEffect(() => {
    registry?.set(id, dirty, ignoreKey ? { ignoreParams: ignoreKey.split("\0") } : undefined);
    return () => registry?.set(id, false);
  }, [registry, id, dirty, ignoreKey]);
  const markSaved = useCallback(() => registry?.set(id, false), [registry, id]);
  return { markSaved };
}

export function useIgnoreDraftParams(params: readonly string[], active = true) {
  const registry = useContext(DraftContext);
  const id = useId();
  const key = params.join("\0");
  useEffect(() => {
    registry?.setIgnoredParams(id, active && key ? key.split("\0") : null);
    return () => registry?.setIgnoredParams(id, null);
  }, [registry, id, active, key]);
}

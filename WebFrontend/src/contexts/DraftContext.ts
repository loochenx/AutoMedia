import { createContext, useCallback, useContext, useEffect, useId } from "react";

export type DraftRegistry = { set: (id: string, dirty: boolean) => void };
export const DraftContext = createContext<DraftRegistry | null>(null);

export function useUnsavedChanges(dirty: boolean) {
  const registry = useContext(DraftContext);
  const id = useId();
  useEffect(() => {
    registry?.set(id, dirty);
    return () => registry?.set(id, false);
  }, [registry, id, dirty]);
  const markSaved = useCallback(() => registry?.set(id, false), [registry, id]);
  return { markSaved };
}

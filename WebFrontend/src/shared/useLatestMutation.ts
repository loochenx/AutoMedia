import { useQueryClient, type MutationFilters } from "@tanstack/react-query";
import { useCallback, useSyncExternalStore } from "react";

// A command can settle between rendering its receipt and subscribing to the cache.
// Read the current immutable state on every snapshot, including immediately after mount.
export function useLatestMutation(filters: MutationFilters) {
  const cache = useQueryClient().getMutationCache();
  const subscribe = useCallback((notify: () => void) => cache.subscribe(notify), [cache]);
  return useSyncExternalStore(subscribe, () => cache.findAll(filters).at(-1)?.state);
}

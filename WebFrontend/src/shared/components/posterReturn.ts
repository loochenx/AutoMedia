import { type QueryKey, QueryObserver, useQueryClient } from "@tanstack/react-query";
import { type RefObject, useEffect, useLayoutEffect, useRef } from "react";
import { type Location, useLocation, useNavigate } from "react-router-dom";

type PosterPosition = { url: string; id: string; top: number; queryKey?: QueryKey };
const positions = new Map<string, PosterPosition>();
const maxPositions = 24;

// The URL carries filters, React Query owns pages, and the history entry owns
// the viewport. A fresh navigation to the same URL should still start at the top.
export function usePosterListReturn(url: string, itemCount: number, queryKey?: QueryKey, existingGrid?: RefObject<HTMLElement | null>) {
  const location = useLocation();
  const navigate = useNavigate();
  const localGrid = useRef<HTMLElement>(null);
  const grid = existingGrid ?? localGrid;
  const restored = useRef<string | null>(null);
  const position = posterListPosition(location, url);

  useLayoutEffect(() => {
    if (!itemCount || !position || restored.current === location.key) return;
    const card = Array.from(grid.current?.querySelectorAll<HTMLElement>("[data-poster-id]") ?? [])
      .find(node => node.dataset.posterId === position.id);
    if (!card) return;
    // Let the route commit and the browser finish its history scroll first.
    const frame = requestAnimationFrame(() => {
      restored.current = location.key;
      const group = card?.closest("details");
      if (group) group.open = true;
      card?.focus({ preventScroll: true });
      window.scrollTo({ top: position.top, behavior: "instant" });
      const bounds = card?.getBoundingClientRect();
      if (card && bounds && (bounds.bottom <= 0 || bounds.top >= window.innerHeight)) card.scrollIntoView?.({ block: "nearest", behavior: "instant" });
    });
    return () => cancelAnimationFrame(frame);
  }, [location.key, itemCount, position, grid]);

  function remember(id: string) {
    positions.delete(location.key);
    positions.set(location.key, { id, url, top: window.scrollY, queryKey });
    if (positions.size > maxPositions) {
      const oldest = positions.keys().next().value;
      if (oldest !== undefined) positions.delete(oldest);
    }
  }

  function open(id: string, destination: string) {
    remember(id);
    navigate(destination, { state: { posterReturnKey: location.key } });
  }

  return { grid, open, remember, returnKey: location.key };
}

export function posterListPosition(location: Location, url: string) {
  // A detail may itself contain a list. Its parent poster key must survive
  // the nested task round trip, so task origins use their own history key.
  const own = positions.get(location.key);
  if (own?.url === url) return own;
  const nested = location.state?.taskOriginKey;
  const nestedPosition = typeof nested === "string" ? positions.get(nested) : undefined;
  if (nestedPosition?.url === url) return nestedPosition;
  const position = positions.get(posterReturnKey(location.state, url) ?? location.key);
  return position?.url === url ? position : exactRowAnchor(location.state?.rowAnchor, url);
}

// Unlike the in-memory viewport, browser history state survives a hard reload.
// A typed anchor only restores focus on its exact filtered list, never a route.
export type RowAnchor = { id: string; url: string; top: number; pages: number };
export function exactRowAnchor(row: RowAnchor | undefined, url: string) {
  return row && row.url === url && typeof row.id === "string" && row.id.length > 0
    && Number.isFinite(row.top) && Number.isSafeInteger(row.pages) && row.pages > 0 ? row : undefined;
}

export function posterReturnKey(state: unknown, url: string) {
  if (!state || typeof state !== "object" || !("posterReturnKey" in state)) return;
  const key = state.posterReturnKey;
  if (typeof key === "string" && positions.get(key)?.url === url) return key;
}

// A disabled observer retains precisely the page cache that opened this
// detail, even if the detail stays open longer than the normal cache lifetime.
export function useRetainPosterPages(list: string) {
  const client = useQueryClient();
  const { state } = useLocation();
  const key = posterReturnKey(state, list);
  const queryKey = key ? positions.get(key)?.queryKey : undefined;
  useEffect(() => {
    if (!queryKey) return;
    const observer = new QueryObserver(client, { queryKey, enabled: false });
    return observer.subscribe(() => {});
  }, [client, queryKey]);
}

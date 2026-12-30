/**
 * Detail routes carry list filters in the query string. When returning to the
 * list, the query cache restores the pages that were already loaded.
 */

// Parameters that only mean something on a detail view. They must not follow
// the user back to the list, or the next detail link would inherit them.
const DETAIL_ONLY = ["id", "job", "task", "action", "episode", "ep", "scan", "intakeOp", "receipt", "gapReceipt", "archivedJobs", "packOp", "packBatch", "gapOrigin", "fromArchived"];

function listSearch(search: URLSearchParams) {
  const next = new URLSearchParams(search);
  for (const key of DETAIL_ONLY) next.delete(key);
  return next.toString();
}

// Older Go gap links used "watched"; the public contract uses "protected".
export function normalizeGapFilter(filter: string | null) {
  return filter === "watched" ? "protected" : filter;
}

// A gap episode is a *list filter*, not a detail-only parameter. Carry only
// this route's own filters; the nested string can never supply a return path.
function gapFilters(search: URLSearchParams) {
  const filters = new URLSearchParams();
  for (const key of ["subscriptionId", "season", "episode", "filter", "offset", "receipt", "gapReceipt", "archivedJobs"]) {
    if (key === "receipt") {
      for (const id of search.getAll(key).slice(0,30)) filters.append(key,id);
    } else {
      const value = key === "filter" ? normalizeGapFilter(search.get(key)) : search.get(key);
      if (value !== null && (key!=="gapReceipt" || /^[a-zA-Z0-9_-]{1,128}$/.test(value))
        && (key!=="archivedJobs" || /^[1-9][0-9]?$|^100$/.test(value))) filters.set(key, value);
    }
  }
  return filters;
}

export function withGapOrigin(path: string, search: URLSearchParams) {
  const origin = gapFilters(search).toString();
  // The empty string is an intentional origin (unfiltered gap list).
  return `${path}${path.includes("?") ? "&" : "?"}gapOrigin=${encodeURIComponent(origin)}`;
}

// The list's history key and its backlink must share one URL representation.
export function gapListUrl(search: URLSearchParams) {
  const filters = gapFilters(search).toString();
  return `/subscriptions/gaps${filters ? `?${filters}` : ""}`;
}

export function gapOriginUrl(search: URLSearchParams, legacy?: unknown) {
  const origin = search.get("gapOrigin") ?? (typeof legacy === "string" ? legacy : null);
  return origin === null ? null : gapListUrl(new URLSearchParams(origin));
}

export function detailUrl(listPath: string, id: string, search: URLSearchParams) {
  const query = listSearch(search);
  return `${listPath}/${encodeURIComponent(id)}${query ? `?${query}` : ""}`;
}

export function listUrl(listPath: string, search: URLSearchParams) {
  const query = listSearch(search);
  return query ? `${listPath}?${query}` : listPath;
}

/**
 * Redirect legacy "?id=" links to the detail route and preserve the other parameters.
 */
export function legacyDetailUrl(listPath: string, search: URLSearchParams) {
  const next = new URLSearchParams(search);
  const id = next.get("id") || "";
  next.delete("id");
  const query = next.toString();
  return `${listPath}/${encodeURIComponent(id)}${query ? `?${query}` : ""}`;
}

export function tmdbDetailUrl(
  mediaType: string,
  tmdbId: string | number,
  search: URLSearchParams,
) {
  const query = listSearch(search);
  const path = `/subscriptions/tmdb/${encodeURIComponent(mediaType)}/${encodeURIComponent(String(tmdbId))}`;
  return query ? `${path}?${query}` : path;
}

const libraryFilters = ["query", "kind", "libraryId", "status"] as const;

export function libraryOrigin(itemId: string, search: URLSearchParams) {
  const origin = new URLSearchParams({ fromLibrary: itemId });
  for (const filter of libraryFilters) {
    const value = search.get(filter);
    if (value) origin.set(`library_${filter}`, value);
  }
  return origin;
}

/** Restore only this app's media route and known filters, never a caller-provided URL. */
export function libraryOriginUrl(search: URLSearchParams) {
  const id = search.get("fromLibrary");
  if (!id || id === "." || id === "..") return null;
  const filters = new URLSearchParams();
  for (const filter of libraryFilters) {
    const value = search.get(`library_${filter}`);
    if (value) filters.set(filter, value);
  }
  return detailUrl("/library", id, filters);
}

// Only filters owned by the originating wall belong in a shareable poster href.
export function posterFilters(search: URLSearchParams, wall: "library" | "subscriptions") {
  const keys: readonly string[] = wall === "library" ? [...libraryFilters, "cursor"]
    : ["q", "kind", "status", "gaps", "cursor"];
  return new URLSearchParams(Array.from(search).filter(([key]) => keys.includes(key)));
}

export function addSubscriptionUrl(params: URLSearchParams) {
  const next = new URLSearchParams();
  for (const key of ["q", "kind"]) {
    const value = params.get(key);
    if (value) next.set(key, value);
  }
  return listUrl("/subscriptions/add", next);
}

/**
 * Detail routes carry list filters in the query string. When returning to the
 * list, the query cache restores the pages that were already loaded.
 */

// Parameters that only mean something on a detail view. They must not follow
// the user back to the list, or the next detail link would inherit them.
const DETAIL_ONLY = ["id", "job", "task", "action", "episode", "ep", "scan", "intakeOp", "receipt", "packOp", "packBatch"];

function listSearch(search: URLSearchParams) {
  const next = new URLSearchParams(search);
  for (const key of DETAIL_ONLY) next.delete(key);
  return next.toString();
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

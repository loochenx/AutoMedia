/**
 * Detail views live at a child route of their list ("/library/:id"). The list's
 * filters and toggles ride along in the query string so returning to the list
 * restores the exact view the user left — what the drawer used to get for free
 * by never leaving the page. How far the list was scrolled through is not in
 * the URL: the loaded pages sit in the query cache and come back with it.
 */

// Parameters that only mean something on a detail view. They must not follow
// the user back to the list, or the next detail link would inherit them.
const DETAIL_ONLY = ["id", "job", "task", "action", "episode", "ep", "scan"];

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
 * Detail used to open from "?id=" on the list route. Bookmarks and older links
 * still arrive that way, so translate them into the child route and keep every
 * other parameter, including the detail-only ones the target still reads.
 */
export function legacyDetailUrl(listPath: string, search: URLSearchParams) {
  const next = new URLSearchParams(search);
  const id = next.get("id") || "";
  next.delete("id");
  const query = next.toString();
  return `${listPath}/${encodeURIComponent(id)}${query ? `?${query}` : ""}`;
}

/**
 * A TMDB result is not a subscription yet, so there is no subscription id to
 * address it by. It still gets a real route rather than an overlay: reaching a
 * title from the search results and from the list should land in the same kind
 * of place, and only the actions on offer should differ.
 */
export function tmdbDetailUrl(
  mediaType: string,
  tmdbId: string | number,
  search: URLSearchParams,
) {
  const query = listSearch(search);
  const path = `/subscriptions/tmdb/${encodeURIComponent(mediaType)}/${encodeURIComponent(String(tmdbId))}`;
  return query ? `${path}?${query}` : path;
}

/**
 * Detail views live at a child route of their list ("/library/:id"). The list's
 * filters, cursor and toggles ride along in the query string so returning to
 * the list restores the exact view the user left — what the drawer used to get
 * for free by never leaving the page.
 */

// Parameters that only mean something on a detail view. They must not follow
// the user back to the list, or the next detail link would inherit them.
const DETAIL_ONLY = ["id", "job", "task", "action", "episode"];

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

// Old task bookmarks are destinations, never commands. Canonicalize using
// replace so Back exits this section instead of bouncing through its alias.
const queueStates = new Set(["running", "waiting", "watch", "done"]);

export function taskSectionRedirect(path: string, search: string) {
  const params = new URLSearchParams(search);
  const reviews = params.get("view") === "reviews";
  const state = params.get("state") || "";
  const historyOnly = !state && ["all", "failed"].includes(params.get("history") || "");
  const queue = !reviews && (queueStates.has(state) || historyOnly || (path === "/jobs/queue" && state !== "attention"));
  const target = queue ? "/jobs/queue" : "/jobs/inbox";
  if (reviews) {
    params.delete("view");
    params.set("scope", "resources");
  }
  if (queue) {
    if (historyOnly) params.set("state", "done");
    // The old root's history included successes; the dedicated queue's
    // default intentionally shows only failures. Preserve old bookmarks.
    if (path === "/jobs" && state === "done" && !params.has("history")) params.set("history", "all");
  } else {
    params.delete("state");
  }
  if (target === path && params.toString() === new URLSearchParams(search).toString()) return null;
  return target + (params.size ? "?" + params : "");
}

// Remap a pre-upgrade row anchor only when its old list URL matches exactly.
export function taskRedirectState(state: unknown, from: string, to: string) {
  if (!state || typeof state !== "object" || !("rowAnchor" in state)) return state;
  const anchor = state.rowAnchor;
  if (!anchor || typeof anchor !== "object" || !("url" in anchor) || anchor.url !== from) return state;
  return { ...state, rowAnchor: { ...anchor, url: to } };
}

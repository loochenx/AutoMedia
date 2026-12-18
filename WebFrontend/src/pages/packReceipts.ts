// Multi-share URLs can hold several scans for the very same subscription. A
// receipt belongs to a scan in this UI; its server lookup is still scoped by
// subscription and the opaque operation ID, never by a share URL or filename.
type Scope = { subscriptionId: string; jobId: string };

function multi(params: URLSearchParams) {
  return params.has("batchScan") || params.has("works");
}

function decode(value: string): [string, string, string] | null {
  if (!value.startsWith("[")) return null;
  try {
    const parts: unknown = JSON.parse(value);
    if (Array.isArray(parts) && parts.length === 3 && parts.every(p => typeof p === "string" && p.length > 0))
      return parts as [string, string, string];
  } catch { /* Ignore malformed entries; never use them for another scan. */ }
  return null;
}

export function recordedScan(params: URLSearchParams, subscriptionId: string) {
  for (const value of params.getAll("packOp")) {
    const parts = decode(value);
    if (parts?.[0] === subscriptionId) return parts[1];
  }
  return "";
}

function legacyMatches(params: URLSearchParams, scope: Scope) {
  if (!multi(params)) return true;
  if (!scope.jobId || params.get("scan") !== scope.jobId) return false;
  return params.has("batchScan")
    ? params.getAll("batchScan").includes(scope.subscriptionId + "," + scope.jobId)
    : params.get("sub") === scope.subscriptionId;
}

export function packOperation(params: URLSearchParams, scope: Scope) {
  const values = params.getAll("packOp");
  for (const value of values) {
    const parts = decode(value);
    if (parts && parts[0] === scope.subscriptionId && parts[1] === scope.jobId) return parts[2];
  }
  return legacyMatches(params, scope) ? values.find(value => value && !value.startsWith("[")) || "" : "";
}

export function setPackOperation(params: URLSearchParams, scope: Scope, operationId: string | null) {
  const values = params.getAll("packOp");
  params.delete("packOp");
  for (const value of values) {
    const parts = decode(value);
    if (parts && (parts[0] !== scope.subscriptionId || parts[1] !== scope.jobId)) params.append("packOp", value);
  }
  if (operationId) params.append("packOp", multi(params)
    ? JSON.stringify([scope.subscriptionId, scope.jobId, operationId]) : operationId);
}

// Original bookmarks stored just one opaque ID next to the active scan.
// Bind it to that exact scan before switching, not to the destination tab.
export function bindLegacyPackOperation(params: URLSearchParams, scope: Scope) {
  if (!multi(params) || !params.getAll("packOp").some(value => !value.startsWith("["))) return;
  setPackOperation(params, scope, packOperation(params, scope) || null);
}

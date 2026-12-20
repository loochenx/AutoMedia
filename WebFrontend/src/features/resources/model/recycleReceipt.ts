export function recycleReceipt(params: URLSearchParams) {
  const entry = params.get("entry");
  const decision = params.get("decision");
  const request = params.get("op");
  const revision = params.get("rev");
  const hasReceipt =
    (decision === "keep" || decision === "restore") &&
    !!entry &&
    !!request &&
    revision !== null &&
    /^[1-9]\d*$/.test(revision) &&
    Number.isSafeInteger(Number(revision));
  if (!hasReceipt) return null;
  return { entry, decision, operation: request, version: Number(revision) } as const;
}

export type FileReviewKind = "confirmed" | "adopted" | "replaced" | "pack_replaced" | "pack_reused";
export type FileReviewReceipt = { kind: FileReviewKind; jobId?: string };
export const mediaReceiptId = (id: unknown): id is string =>
  typeof id === "string" && /^media:[a-zA-Z0-9_-]{1,128}$/.test(id);
export function fileReviewSuccessMessage(result: FileReviewKind = "confirmed") {
  switch (result) {
    case "adopted": return "已核验并使用已有文件";
    case "replaced": return "已排队重新找源";
    case "pack_reused": return "已排队复用已有转存";
    case "pack_replaced": return "已排队用所选合集补本集";
    case "confirmed": return "文件已确认，整理中";
  }
}

// Transport success alone is not a command receipt: a proxy may return its
// login HTML or a JSON error with status 200. Never call a failed source the
// new destination, nor turn missing/mismatched identity into permission to retry.
export function parseFileReceipt(source: string, kind: FileReviewKind, result: unknown): FileReviewReceipt | null {
  if (!result || typeof result !== "object" || !("state" in result) || typeof result.state !== "string") return null;
  const replacement = kind === "replaced" || kind.startsWith("pack_");
  const states = kind === "adopted" ? ["adopted"]
    : replacement ? ["pending_search"]
    : ["pending_organize","organizing","pending_strm","generating_strm","pending_delivery","awaiting_delivery","completed"];
  if (!states.includes(result.state)) return null;
  const id = "id" in result ? result.id : undefined;
  const job = "jobId" in result ? result.jobId : undefined;
  const fromId = typeof id === "string" ? "media:" + id : undefined;
  if ((id !== undefined && !mediaReceiptId(fromId)) || (job != null && !mediaReceiptId(job))
      || (fromId && job != null && job !== fromId)) return null;
  const target = job ?? fromId;
  if (!mediaReceiptId(target) || replacement === (source === target)) return null;
  return { kind, jobId:target };
}

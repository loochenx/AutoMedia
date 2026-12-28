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

export function receiptFor(source: string, kind: FileReviewKind, jobId: unknown): FileReviewReceipt {
  const replacement = kind === "replaced" || kind.startsWith("pack_");
  // On older responses with no destination, don't send users to the failed
  // source task under the name "result". Association/adoption act on A itself.
  const target = mediaReceiptId(jobId) && (replacement ? source !== jobId : source === jobId)
    ? jobId : !replacement && mediaReceiptId(source) ? source : undefined;
  return { kind, jobId: target };
}

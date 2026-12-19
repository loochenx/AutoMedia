import type { MessageLinkRow as Row, MessagePreviewResponse as Preview } from "../../../types";

type Scope = NonNullable<Row["torrentScope"]>;
const whole = (n: number, max: number, min = 1) => Number.isSafeInteger(n) && n >= min && n <= max;

const encoder = new TextEncoder();
function validPath(path: unknown) {
  if (typeof path !== "string" || !path || path.length > 2048 || encoder.encode(path).length > 2048) return false;
  const parts = path.split("/");
  return parts.length <= 25 && parts.every(part => !!part && encoder.encode(part).length <= 255
    && part.trim() === part && !part.endsWith(".") && !/[\\:<>"|?*\p{C}]/u.test(part));
}

function hexHash(hash: string): string | null {
  if (/^[0-9a-f]{40}$/i.test(hash)) return hash.toLowerCase();
  if (!/^[a-z2-7]{32}$/i.test(hash)) return null;
  let bits = 0, buffer = 0, result = "";
  for (const char of hash.toUpperCase()) {
    buffer = (buffer << 5) | "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567".indexOf(char);
    bits += 5;
    if (bits >= 8) {
      bits -= 8;
      result += ((buffer >>> bits) & 255).toString(16).padStart(2, "0");
    }
  }
  return result;
}

export function scopeMatches(url: string, scope: Scope) {
  if (!scope || typeof scope !== "object" || typeof url !== "string" || url.length > 8192 || !/^magnet:\?/i.test(url) || url.includes("#")
    || typeof scope.infoHash !== "string" || !/^[a-f0-9]{40}$/i.test(scope.infoHash)
    || typeof scope.fingerprint !== "string" || !/^[a-f0-9]{64}$/i.test(scope.fingerprint)
    || !validPath(scope.mainPath)
    || !whole(scope.fileCount, 128) || !whole(scope.totalBytes, 2 ** 50)
    || !whole(scope.mainSize, scope.totalBytes)
    || (scope.fileCount === 1 && scope.mainSize !== scope.totalBytes)
    || scope.totalBytes - scope.mainSize < scope.fileCount - 1) return false;
  const fields = [...new URLSearchParams(url.slice(8))].map(([k, v]) => [k.toLowerCase(), v]);
  const hashes = fields.filter(([k]) => k === "xt");
  const sizes = fields.filter(([k]) => k === "xl");
  return fields.length <= 128 && fields.every(([k]) => ["xt", "dn", "tr", "xl"].includes(k))
    && hashes.length === 1 && /^urn:btih:/i.test(hashes[0][1])
    && hexHash(hashes[0][1].slice(9)) === scope.infoHash.toLowerCase()
    && (!sizes.length || (sizes.length === 1 && sizes[0][1] === String(scope.totalBytes)));
}

function isPastedMagnet(url: string, text: string) {
  const urls = text.match(/magnet:\?[^\s<>'"]+/gi) || [];
  return urls.length === 1 && urls[0].replace(/[。，；、,.!?！？:：;)\]}>]+$/u, "") === url;
}

// Never authorize from a display name or a cached UI receipt. The backend must
// independently resolve the same manifest and fingerprint on commit.
export function autoScope(row: Row, text: string, picked: ReadonlySet<string>) {
  const scope = row.torrentScope;
  if (row.transferType !== "magnet" || !scope || typeof scope !== "object" || !("evidenceSource" in scope)
    || (scope.evidenceSource !== "registered_history" && scope.evidenceSource !== "source_payload")
    || !scopeMatches(row.url, scope) || !isPastedMagnet(row.url, text)) return false;
  if (!Array.isArray(row.matches)) return false;
  if (!row.matches.length) return row.issue === "torrent_no_matching_gap";
  const [match] = row.matches;
  const fill = match?.fills?.[0];
  return !row.issue && row.matches.length === 1 && match?.kind === "tv" && match.titleAgrees === true
    && picked.has(match.subscriptionId) && typeof match.title === "string" && !!match.title.trim()
    && Array.isArray(match.fills) && match.fills.length === 1 && !!fill
    && typeof fill.taskId === "string" && !!fill.taskId.trim()
    && Number.isSafeInteger(fill.season) && fill.season >= 0 && Number.isSafeInteger(fill.episode) && fill.episode > 0;
}

export function filterMagnetPreview(data: Preview, text: string, picked: ReadonlySet<string>): Preview {
  return {...data, rows: data.rows.map(row => {
    if (row.transferType !== "magnet") return row;
    if (data.linkCount === 1 && data.rows.length === 1) {
      if (row.torrentScope == null && row.issue === "torrent_no_matching_gap"
        && Array.isArray(row.matches) && row.matches.length === 0 && isPastedMagnet(row.url, text)) return row;
      if (autoScope(row, text, picked)) return row.issue === "torrent_no_matching_gap" ? {...row, torrentScope: null} : row;
    }
    const matches = Array.isArray(row.matches) ? row.matches : [];
    if (row.torrentScope || row.issue === "torrent_no_matching_gap" || !Array.isArray(row.matches)) {
      return {...row, matches: [], torrentScope: null, issue: "torrent_metadata_required", issueText: null};
    }
    // Older API versions treated a magnet display name as proof of a TV file.
    if (matches.some(match => match?.kind !== "movie")) return {...row,
      matches: matches.filter(match => match?.kind === "movie"), issueText: "服务未核实剧集文件清单，不能登记下载。"};
    return row;
  })};
}

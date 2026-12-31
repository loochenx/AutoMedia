import { Button } from "@/components/ui/button";
import { safeExternalUrl } from "../../../api";
import { Status } from "../../../shared/ui";
import type { TaskCandidate } from "../../../types";
import { dateTimeLabel, linkStateLabel, sourceLabel } from "../../../uiLabels";

// Provider captions are whole Telegram posts: a name line, a plot summary and
// four mirror links. Only the first line ever names the resource.
function rawTitleLine(title?: string) {
  const first = String(title || "").split("\n").find((line) => line.trim());
  return (first || "").replace(/^名称[:：]\s*/, "").trim() || "未识别资源";
}

export function candidateTitle(item: TaskCandidate) {
  return item.displayName || item.workTitle || rawTitleLine(item.title);
}

function coverageNote(item: TaskCandidate) {
  const offline = ["ed2k", "magnet"].includes(
    item.transferType || (item.url || item.transferUrl || "").split(":", 1)[0].toLowerCase(),
  );
  if (item.coverageKind === "season_pack") {
    return offline ? "整季资源，离线下载完成后自动处理各集" : "整季资源，转存完成后自动处理各集";
  }
  return (item.coveredEpisodeCount || 0) > 1 ? `覆盖 ${item.coveredEpisodeCount} 集` : "";
}

export function candidateBlockReason(item: TaskCandidate): string | null {
  // Explicit null is authoritative: an expired link verdict no longer blocks manual choice.
  if (item.selectionBlockReason !== undefined) return item.selectionBlockReason;
  if (item.linkState === "permanent_invalid" || item.selectionBlockCode === "dead_link") return "分享链接已失效";
  if (item.selectionBlockCode === "blocked_sibling") return "与订阅作品不符";
  return item.priorDownloadWarning || (item.transferType === "share" && item.linkState === "bad" ? "分享链接已失效" : null);
}

export function CandidateCard({ item, busy, onSelect }: { item: TaskCandidate; busy: boolean; onSelect: () => void }) {
  const block = candidateBlockReason(item);
  const source = item.sources?.find(item => typeof item !== "string");
  const originUrl = safeExternalUrl(source?.sourceUrl);
  const shareUrl = item.transferType === "share" ? safeExternalUrl(item.transferUrl || item.shareURL) : null;
  const quality = [item.resolution, item.videoCodec, item.dynamicRange, item.transferLabel, coverageNote(item)]
    .filter(Boolean);
  // Channel names run long ("懒狗集中营-115/阿里/百度/迅雷/夸克 影视分享 …"), so the
  // publish time is kept out of the truncated part.
  // 可信度不在这里露面：全库每一条都是 50，它既没有编辑入口也不构成任何门槛，
  // 摆在卡片上只会让人以为自己在读一个有含义的分数。后端仍拿它当排序的兜底键。
  const meta = [
    item.publishedAt ? dateTimeLabel(item.publishedAt) : "发布时间未知",
  ].filter(Boolean);

  return (
    <article className="candidate">
      <div>
        <strong>{candidateTitle(item)}</strong>
        <p className="candidate-quality">
          {quality.join(" · ")}
          <Status
            value={item.linkState || (item.transferType === "share" ? "unchecked" : "not_applicable")}
            label={linkStateLabel(item.linkState || (item.transferType === "share" ? "unchecked" : "not_applicable"))}
          />
        </p>
        <p className="candidate-origin">
          <span className="candidate-source" title={item.source || undefined}>{sourceLabel(item.source)}</span>
          <span className="candidate-meta">{meta.join(" · ")}</span>
          {originUrl && <a href={originUrl} target="_blank" rel="noreferrer">原消息</a>}
        </p>
        {block && <p className="op-failed">{block}</p>}
        {Boolean(item.matchReasons?.length) && (
          <p className="candidate-reasons">
            {item.matchReasons.map((reason: string) => <span key={reason}>{reason}</span>)}
          </p>
        )}
        <details className="resource-original-title">
          <summary>原始文案与链接</summary>
          <p>{item.title}</p>
          {shareUrl
            ? <p className="break-all"><a href={shareUrl} target="_blank" rel="noreferrer">{item.transferUrl || item.shareURL}</a></p>
            : <p className="break-all">{item.transferUrl || item.shareURL}</p>}
          {item.transferType === "share" && item.accessCode && <p>访问码 {item.accessCode}</p>}
        </details>
      </div>
      <Button
        disabled={busy || !!block}
        onClick={onSelect}
      >
        选择资源
      </Button>
    </article>
  );
}

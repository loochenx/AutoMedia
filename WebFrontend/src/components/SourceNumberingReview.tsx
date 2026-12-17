import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { useActionFeedback } from "../hooks";
import { episodeCoordinateLabel } from "../uiLabels";
import type { components } from "../generated/api";
import { ActionNotice, ErrorState, Loading, useConfirm } from "./UI";

type Preview = components["schemas"]["SourceNumberingPreview"];
type Proposal = components["schemas"]["SourceNumberingProposal"];
type Accepted = components["schemas"]["SourceNumberingAccepted"];

export function SourceNumberingReview({ tmdbId, readOnly }: { tmdbId: number; readOnly: boolean }) {
  const [open, setOpen] = useState(false);
  const queryKey = ["source-numbering-review", tmdbId];
  const query = useQuery({
    queryKey, enabled: open,
    queryFn: () => api<Preview>(`/api/v1/episode-identities/${tmdbId}/source-numbering-review`),
  });
  const action = useActionFeedback();
  const confirm = useConfirm();
  const client = useQueryClient();

  function review(proposal: Proposal) {
    confirm.ask({
      title: "确认这段来源编号",
      message: `仅确认 ${proposal.releaseLabel} 这 ${proposal.pairs.length} 集的对应。不会发起转存或改动已入库文件。`,
      confirmLabel: "确认编号",
      onConfirm: () => void action.run(async () => {
        const result = await api<Accepted>(`/api/v1/resources/${proposal.resourceId}/source-numbering-review`, {
          method: "PUT", body: JSON.stringify({ statementId: proposal.statementId, token: proposal.token }),
        });
        await Promise.all([
          client.invalidateQueries({ queryKey }),
          client.invalidateQueries({ queryKey: ["decision-inbox"] }),
          client.invalidateQueries({ queryKey: ["resource-episode-resolution"] }),
          client.invalidateQueries({ queryKey: ["subscription"] }),
          client.invalidateQueries({ queryKey: ["job"] }),
        ]);
        return result;
      }, result => `已确认 ${result.confirmed} 集编号，更新 ${result.rematched} 个缺集任务。未提交转存。`),
    });
  }

  function revoke(reviewId: string) {
    confirm.ask({
      title: "撤回来源编号",
      message: "撤回后这些候选需重新核对。不修改已入库文件和旧转存。",
      confirmLabel: "撤回编号",
      onConfirm: () => void action.run(async () => {
        const result = await api<components["schemas"]["SourceNumberingRevoked"]>(
          `/api/v1/episode-identities/${tmdbId}/source-numbering-review/${reviewId}`, { method: "DELETE" },
        );
        await Promise.all([
          client.invalidateQueries({ queryKey }),
          client.invalidateQueries({ queryKey: ["decision-inbox"] }),
          client.invalidateQueries({ queryKey: ["resource-episode-resolution"] }),
        ]);
        return result;
      }, "已撤回编号"),
    });
  }

  return <details onToggle={event => setOpen(event.currentTarget.open)} className="episode-source-numbering-review">
    <summary>来源编号核对</summary>
    <ActionNotice feedback={action.feedback} />
    {!open ? null : query.isPending ? <Loading /> : query.error ? <ErrorState error={query.error} />
      : !query.data.proposals.length ? <p>暂无证据一致的编号区间。不会用日期或单集猜测补齐。</p>
      : query.data.proposals.map(proposal => {
        const first = proposal.pairs[0], last = proposal.pairs.at(-1);
        if (!first || !last) return null;
        const confirmed = proposal.pairs.every(pair => pair.alreadyConfirmed);
        return <article className="episode-numbering-row" key={proposal.token}>
          <strong>{proposal.releaseLabel} · {episodeCoordinateLabel(proposal.sourceSeason, first.sourceEpisode)} 至 {episodeCoordinateLabel(proposal.sourceSeason, last.sourceEpisode)}</strong>
          <p>{confirmed ? "编号已确认，转存需另行确认" : `${proposal.pairs.length} 集的发布日期与主条目排期、顺序一致，待核对`}</p>
          <details><summary>查看逐集对应和日期</summary>
            <ul>{proposal.pairs.map(pair => <li key={pair.sourceEpisode}>
              {episodeCoordinateLabel(proposal.sourceSeason, pair.sourceEpisode)} → {episodeCoordinateLabel(pair.targetSeason, pair.targetEpisode)}
              {pair.title ? ` · ${pair.title}` : ""} · 发布 {pair.releaseDate} / 播出 {pair.airDate}
            </li>)}</ul></details>
          {!confirmed && <button disabled={readOnly || action.busy} onClick={() => review(proposal)}>确认这 {proposal.pairs.length} 集的编号</button>}
        </article>;
      })}
    {open && query.data?.reviews?.length ? <details>
      <summary>已确认区间 · {query.data.reviews.length}</summary>
      {query.data.reviews.map(record => <article className="episode-numbering-row" key={record.reviewId}>
        <span>{record.releaseLabel} · {episodeCoordinateLabel(record.sourceSeason, record.firstEpisode)} 至 {episodeCoordinateLabel(record.sourceSeason, record.lastEpisode)} · {record.episodeCount} 集</span>
        <button className="quiet" disabled={readOnly || action.busy} onClick={() => revoke(record.reviewId)}>撤回编号</button>
      </article>)}
    </details> : null}
    {confirm.element}
  </details>;
}

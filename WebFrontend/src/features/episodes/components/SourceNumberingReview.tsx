import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { useState, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../../api";
import { useActionFeedback } from "../../../hooks";
import { episodeCoordinateLabel } from "../../../uiLabels";
import type { components } from "../../../generated/api";
import { ActionNotice, ErrorState, Loading, useConfirm } from "../../../shared/ui";

type Preview = components["schemas"]["SourceNumberingPreview"];
type Proposal = components["schemas"]["SourceNumberingProposal"];
type Accepted = components["schemas"]["SourceNumberingAccepted"];

type Focus = { season: number; episode: number; taskId: string; updatedAt: string; episodeId?: string | null; proposalToken?: string | null };
export function SourceNumberingReview({ tmdbId, readOnly, focus, onConfirmed }: {
  tmdbId: number; readOnly: boolean; focus?: Focus; onConfirmed?: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const open = Boolean(focus) || expanded;
  const queryKey = ["source-numbering-review", tmdbId];
  const query = useQuery({
    queryKey,
    enabled: open,
    queryFn: () => api<Preview>(`/api/v1/episode-identities/${tmdbId}/source-numbering-review`),
  });
  const action = useActionFeedback();
  const confirm = useConfirm();
  const client = useQueryClient();

  function review(proposal: Proposal) {
    confirm.ask({
      title: "确认这段来源编号",
      message: proposal.evidenceKind === "manual_resource_binding" ? "只记录这条资源的对应关系，不改动文件或发起转存。" : `仅确认 ${proposal.releaseLabel} 这 ${proposal.pairs.length} 集的对应。不会发起转存或改动已入库文件。`,
      confirmLabel: "确认编号",
      onConfirm: () => void action.run(async () => {
        const result = await api<Accepted>(`/api/v1/resources/${proposal.resourceId}/source-numbering-review`, {
          method: "PUT",
          body: JSON.stringify({
            statementId: proposal.statementId,
            token: proposal.token,
            decision: focus ? { taskId: focus.taskId, updatedAt: focus.updatedAt } : undefined,
          }),
        });
        await Promise.all([
          client.invalidateQueries({ queryKey }),
          client.invalidateQueries({ queryKey: ["decision-inbox"] }),
          client.invalidateQueries({ queryKey: ["resource-episode-resolution"] }),
          client.invalidateQueries({ queryKey: ["subscription"] }),
          client.invalidateQueries({ queryKey: ["job"] }),
        ]);
        onConfirmed?.();
        return result;
      }, result => proposal.evidenceKind === "manual_resource_binding" ? "已记录这条资源的编号，未发起转存。" : `已确认 ${result.confirmed} 集编号，更新 ${result.rematched} 个缺集任务。未提交转存。`),
    });
  }

  function revoke(reviewId: string) {
    confirm.ask({
      title: "撤回来源编号",
      message: "撤回后这些候选需重新核对。不修改已入库文件和旧转存。",
      confirmLabel: "撤回编号",
      onConfirm: () => void action.run(async () => {
        const result = await api<components["schemas"]["SourceNumberingRevoked"]>(
          `/api/v1/episode-identities/${tmdbId}/source-numbering-review/${reviewId}`,
          { method: "DELETE" },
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

  const proposals = query.data?.proposals.filter(proposal => !focus || ((!focus.proposalToken || focus.proposalToken === proposal.token) && proposal.pairs.some(pair =>
    pair.targetSeason === focus.season && pair.targetEpisode === focus.episode && (!focus.episodeId || focus.episodeId === pair.episodeId)))) || [];
  const contents: ReactNode = <>
    <ActionNotice feedback={action.feedback} />
    {!open ? null : query.isPending ? <Loading /> : query.error ? <ErrorState error={query.error} />
      : !proposals.length ? <p className="muted">{focus?.proposalToken ? "这段编号依据已经变化。请返回待办重新核对。" : "暂无可确认的来源编号。"}</p>
      : proposals.map(proposal => {
        const first = proposal.pairs[0], last = proposal.pairs.at(-1);
        if (!first || !last) return null;
        const confirmed = proposal.pairs.every(pair => pair.alreadyConfirmed);
        return <Card className="episode-numbering-row decision-proposal-card" key={proposal.token}>
          <div className="episode-numbering-heading">
            <strong>{proposal.releaseLabel} · {episodeCoordinateLabel(proposal.sourceSeason, first.sourceEpisode)} 至 {episodeCoordinateLabel(proposal.sourceSeason, last.sourceEpisode)}</strong>
          </div>
          <p className="muted">{confirmed ? "编号已确认，转存需另行确认" : proposal.evidenceKind === "manual_resource_binding" ? "资源标题与人工归类的集数不同，请核对。" : `${proposal.pairs.length} 集的发布日期与主条目排期、顺序一致，待核对`}</p>
          <details className="secondary-details" open={focus ? true : undefined}>
            <summary>查看逐集对应<span className="disclosure-meta">{proposal.pairs.length} 集</span></summary>
            <ul className="numbering-pair-list">
              {proposal.pairs.map(pair => <li key={pair.sourceEpisode}>
                <strong>{episodeCoordinateLabel(proposal.sourceSeason, pair.sourceEpisode)} → {episodeCoordinateLabel(pair.targetSeason, pair.targetEpisode)}</strong>
                <span>{pair.title ? `${pair.title} · ` : ""}{proposal.evidenceKind === "manual_resource_binding" ? "目标来自人工归类" : `发布 ${pair.releaseDate} / 播出 ${pair.airDate}`}</span>
              </li>)}
            </ul>
          </details>
          {!confirmed && <div className="button-row">
            <Button type="button" disabled={readOnly || action.busy} onClick={() => review(proposal)}>确认这 {proposal.pairs.length} 集的编号</Button>
          </div>}
        </Card>;
      })}
    {!focus && open && query.data?.reviews?.length ? <details className="secondary-details">
      <summary>已确认区间<span className="disclosure-meta">{query.data.reviews.length}</span></summary>
      <div className="list">
        {query.data.reviews.map(record => <article className="list-row" key={record.reviewId}>
          <span>{record.releaseLabel} · {record.absolute ? `绝对集数 ${record.firstEpisode}–${record.lastEpisode}` : `${episodeCoordinateLabel(record.sourceSeason, record.firstEpisode)} 至 ${episodeCoordinateLabel(record.sourceSeason, record.lastEpisode)}`} · {record.episodeCount} 集</span>
          <Button type="button" variant="ghost" disabled={readOnly || action.busy} onClick={() => revoke(record.reviewId)}>撤回编号</Button>
        </article>)}
      </div>
    </details> : null}
    {confirm.element}
  </>;
  return focus ? <section aria-label="来源编号核对" className="episode-source-numbering-review">{contents}</section> :
    <details onToggle={event => setExpanded(event.currentTarget.open)} className="episode-source-numbering-review secondary-details">
      <summary>来源编号核对</summary>{contents}
    </details>;
}

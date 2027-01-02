import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { NativeSelect } from "@/components/ui/native-select";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link,useLocation } from "react-router-dom";
import { decisionHref } from "../../jobs/decisionInbox";
import { useState } from "react";
import { api } from "../../../api";
import { useActionFeedback } from "../../../hooks";
import type { EpisodeResolutionAccepted, EpisodeResolutionCommand, EpisodeResolutionPage, EpisodeSourceResolution, NumberingChoice, NumberingOption } from "../../../types";
import { episodeCoordinateLabel, numberingStatusLabel } from "../../../uiLabels";
import { ActionNotice, Dialog, Empty, ErrorState, Loading, Status } from "../../../shared/ui";

function choiceKey(choice: NumberingChoice): string {
  return JSON.stringify([choice.mode || "auto", choice.variantId || null, choice.sourceTmdbId || null]);
}

// Group identical evidence for reading only. Every edit still owns its original
// statement, revision, decision and proposal token; never fan out a confirmation.
function evidenceGroups(rows: EpisodeSourceResolution[]) {
  const groups = new Map<string, EpisodeSourceResolution[]>();
  const coordinates = (values?: { season: number; episode: number }[]) =>
    (values || []).map(value => [value.season, value.episode]).sort((a,b)=>a[0]-b[0] || a[1]-b[1]);
  const seen = new Set<string>();
  for (const row of rows) {
    const identity = JSON.stringify([row.statementId, row.declaredEpisode]);
    if (seen.has(identity)) continue;
    seen.add(identity);
    const targets = (row.targets || []).map(t => JSON.stringify([t.episodeId,
      t.output && [t.output.tmdbId,t.output.season,t.output.episode],
      coordinates(t.continuous), coordinates(t.seasonal)])).sort();
    const key = JSON.stringify([row.seriesId, row.primaryTmdbId, row.workTitle, row.declaredSeason,
      row.declaredEpisode, row.status, row.reason, choiceKey(row.selected), targets]);
    const group = groups.get(key);
    if (group) group.push(row); else groups.set(key,[row]);
  }
  return [...groups.values()];
}

export function EpisodeNumberingPanel({ resourceId, origins }: { resourceId: string; origins: Record<string, string> }) {
  const client = useQueryClient();
  const location=useLocation();
  const action = useActionFeedback();
  const [editing, setEditing] = useState<EpisodeSourceResolution | null>(null);
  const queryKey = ["resource-episode-resolution", resourceId];
  const data = useInfiniteQuery({
    queryKey,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam }) => api<EpisodeResolutionPage>(`/api/v1/resources/${resourceId}/episode-resolution${pageParam ? `?cursor=${encodeURIComponent(pageParam)}` : ""}`),
    getNextPageParam: (last) => last.nextCursor || undefined,
  });
  const pages = data.data?.pages || [];
  const rows = pages.flatMap(page => page.items || []);
  const options = pages.flatMap(page => page.seriesOptions || []);
  const currentOptions = editing ? options.find(item => item.seriesId === editing.seriesId) : undefined;
  async function apply(choice: NumberingChoice, preview: EpisodeSourceResolution) {
    if (!editing) return;
    const selected = editing;
    await action.run(async () => {
      const payload: EpisodeResolutionCommand = {
        statementId: selected.statementId, originId: selected.originId,
        episodes: [selected.declaredEpisode], expectedRevision: selected.revision,
        mode: choice.mode || "auto", variantId: choice.variantId, sourceTmdbId: choice.sourceTmdbId,
        expectedTargets: (preview.targets || []).filter(target => target.output).map(target => ({
          declaredEpisode: selected.declaredEpisode, episodeId: target.episodeId, output: target.output!,
        })),
      };
      const result = await api<EpisodeResolutionAccepted>(`/api/v1/resources/${resourceId}/episode-resolution`, { method: "PUT", body: JSON.stringify(payload) });
      await client.invalidateQueries({ queryKey });
      await client.invalidateQueries({ queryKey: ["resource", resourceId] });
      setEditing(null);
      return result;
    }, "该集编号方案已确认");
  }
  const control = (row: EpisodeSourceResolution) => row.pendingDecision
    ? <Button asChild variant="outline"><Link to={decisionHref(row.pendingDecision.id,
        row.pendingDecision.updatedAt,row.pendingDecision.proposalToken,location.pathname+location.search)}>处理编号待办</Link></Button>
    : <Button type="button" variant="ghost" disabled={action.busy || row.status === "excluded" || !options.find(item => item.seriesId === row.seriesId)?.options?.length} onClick={() => setEditing(row)}>核对该集编号</Button>;
  return <section className="resource-tab-panel episode-numbering-panel" aria-label="剧集编号对应">
    <h2>剧集编号对应</h2>
    <ActionNotice feedback={action.feedback} />
    {data.isPending ? <Loading /> : data.error ? <ErrorState error={data.error} /> : <>
      {pages.some(page => page.pending) && <p role="status">后台正在补齐编号资料，已明确的对应可以继续查看。</p>}
      {!rows.length ? <Empty>暂无已核对的原始剧集声明</Empty> : <div className="episode-numbering-list">
        {evidenceGroups(rows).map(group => { const row = group[0]; return <Card className="episode-numbering-row" key={`${row.statementId}:${row.declaredEpisode}`}>
          <div className="episode-numbering-heading"><strong>{row.workTitle}</strong><Status value={row.status} label={numberingStatusLabel(row.status, row.reason, row.declaredSeason == null)} /></div>
          <p>{group.length === 1 ? (origins[row.originId] || "资源来源") + " · " : ""}{row.declaredSeason == null ? `原始未标季号 · E${row.declaredEpisode}` : `原始编号：${episodeCoordinateLabel(row.declaredSeason, row.declaredEpisode)}`}</p>
          <NumberingTargets row={row} />
          {group.length === 1 ? control(row) :
            <details className="secondary-details">
              <summary>{group.length} 份来源声明</summary>
              <ul className="storage-list">{group.map((source, index) => <li className="list-row" key={source.statementId}>
                <span>{origins[source.originId] || "资源来源"} · 声明 {index + 1}</span>{control(source)}
              </li>)}</ul>
            </details>}
        </Card>;})}
      </div>}
      {data.hasNextPage && <Button type="button" variant="outline" disabled={data.isFetchingNextPage} onClick={() => void data.fetchNextPage()}>查看更多编号</Button>}
    </>}
    {editing && <NumberingDialog key={`${editing.statementId}:${editing.declaredEpisode}`} row={editing} resourceId={resourceId}
      options={currentOptions?.options || []} truncated={currentOptions?.truncated || false} busy={action.busy}
      onClose={() => setEditing(null)} onApply={apply} />}
  </section>;
}

function NumberingTargets({ row }: { row: EpisodeSourceResolution }) {
  const targets = row.targets || [];
  if (!targets.length) return <p>尚无有效输出坐标。</p>;
  return <ul className="episode-numbering-targets">{targets.map(target => {
    const sameOutput = (coordinates: typeof target.continuous) => target.output && coordinates?.length === 1 &&
      target.output.season === coordinates[0].season && target.output.episode === coordinates[0].episode;
    return <li key={target.episodeId}>
    <strong>{target.output ? `整理输出：TMDB ${target.output.tmdbId} · ${episodeCoordinateLabel(target.output.season, target.output.episode)}` : "主 TMDB／输出坐标待确认"}</strong>
    {!sameOutput(target.continuous) && <span>连续：{(target.continuous || []).map(value => episodeCoordinateLabel(value.season, value.episode)).join("、") || "待补齐"}</span>}
    {!sameOutput(target.seasonal) && <span>分季：{(target.seasonal || []).map(value => episodeCoordinateLabel(value.season, value.episode)).join("、") || "待补齐"}</span>}
  </li>;})}</ul>;
}

function NumberingDialog({ row, resourceId, options, truncated, busy, onClose, onApply }: {
  row: EpisodeSourceResolution; resourceId: string; options: NumberingOption[]; truncated: boolean; busy: boolean;
  onClose: () => void; onApply: (choice: NumberingChoice, preview: EpisodeSourceResolution) => Promise<void>;
}) {
  const [choice, setChoice] = useState(choiceKey(row.selected));
  const selected = options.find(option => choiceKey(option) === choice);
  const preview = useQuery({
    queryKey: ["resource-episode-resolution-preview", resourceId, row.statementId, row.declaredEpisode, row.revision, choice],
    enabled: Boolean(selected),
    queryFn: () => {
      const params = new URLSearchParams({ statementId: row.statementId, declaredEpisode: String(row.declaredEpisode), previewMode: selected?.mode || "auto" });
      if (selected?.variantId) params.set("previewVariantId", selected.variantId);
      if (selected?.sourceTmdbId) params.set("previewSourceTmdbId", String(selected.sourceTmdbId));
      return api<EpisodeResolutionPage>(`/api/v1/resources/${resourceId}/episode-resolution?${params}`);
    },
  });
  const projected = preview.data?.items?.[0];
  const targets = projected?.targets || [];
  const unchanged = projected?.revision === row.revision;
  const canSave = selected && projected && unchanged && (projected.status === "resolved" && targets.length === 1 && targets[0].output);
  return <Dialog title="核对该集编号" presentation="sheet" onClose={onClose}>
    <p>{row.workTitle} · {row.declaredSeason == null ? `未标季号 E${row.declaredEpisode}` : episodeCoordinateLabel(row.declaredSeason, row.declaredEpisode)}</p>
    <Label>这份来源使用的编号方案<NativeSelect value={choice} disabled={busy} onChange={event => setChoice(event.target.value)}>
      {!selected && <option value={choice} disabled>原方案已变化，请重新选择</option>}
      {options.map(option => <option key={choiceKey(option)} value={choiceKey(option)}>{option.label}</option>)}
    </NativeSelect></Label>
    {truncated && <p role="status">方案较多，请先限定资源来源后核对。</p>}
    {preview.isFetching ? <Loading /> : preview.error ? <ErrorState error={preview.error} /> : projected ? <>
      <Status value={projected.status} label={numberingStatusLabel(projected.status, projected.reason, projected.declaredSeason == null)} />
      <NumberingTargets row={projected} />
      {!unchanged && <p role="alert">来源已变化，请关闭并刷新后核对。</p>}
    </> : <p>编号资料正在变化，请刷新后重试。</p>}
    <p>只确认这份来源的这一集，不合并作品，也不改写已有媒体文件。</p>
    <div className="button-row"><Button type="button" variant="outline" disabled={busy} onClick={onClose}>取消</Button>
      <Button type="button" disabled={busy || preview.isFetching || !canSave} onClick={() => { if (selected && projected) void onApply(selected, projected); }}>确认该集方案</Button></div>
  </Dialog>;
}

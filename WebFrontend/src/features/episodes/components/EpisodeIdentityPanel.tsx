import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeCheckbox } from "@/components/ui/checkbox";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { api } from "../../../api";
import { useUnsavedChanges } from "../../../app/navigation/DraftContext";
import { useActionFeedback } from "../../../hooks";
import { createRequestId } from "../../../requestId";
import type { AssociationAccepted, AssociationCommand, AsyncJobResponse, EpisodeWorkView, NativeEpisodeItem, NativeEpisodePage } from "../../../types";
import { episodeCoordinateLabel, nativeMappingLabel } from "../../../uiLabels";
import { ActionNotice, Empty, ErrorState, Loading, useConfirm } from "../../../shared/ui";
import { SourceNumberingReview } from "./SourceNumberingReview";

type Selection = { item: NativeEpisodeItem; revision: number };
type Reviewed = { primary: number; secondary: number; primaryRevision: number; secondaryRevision: number };
type Pair = NonNullable<AssociationCommand["pairs"]>[number];
const coordinate = (value: Pair["source"]) => episodeCoordinateLabel(value.season, value.episode);
const sameCoordinate = (a: Pair["source"], b: Pair["source"]) => a.tmdbId === b.tmdbId && a.season === b.season && a.episode === b.episode;

function associationResultMessage(result: AssociationAccepted) {
  const status = result.state === "withdrawn" ? "关联已撤回" : "作品关联已保存";
  return `${status}。待重新匹配 ${result.rematch ?? 0} 项，暂停核对 ${result.held ?? 0} 项，未受影响 ${result.unchanged ?? 0} 项。`;
}

export function EpisodeIdentityMapping({ tmdbId }: { tmdbId: number }) {
  const [receipt, setReceipt] = useState("");
  const query = useQuery({ queryKey: ["episode-work", tmdbId], queryFn: () => api<EpisodeWorkView>(`/api/v1/episode-identities/${tmdbId}`) });
  if (query.isPending) return <Loading />;
  if (query.error) return <ErrorState error={query.error} />;
  return <>
    <ActionNotice feedback={receipt ? { tone: "success", message: receipt } : null} />
    <EpisodeIdentityPanel key={query.data.seriesId} work={query.data} onAssociationResult={setReceipt} />
  </>;
}

export function EpisodeIdentityPanel({ work, onAssociationResult }: {
  work: EpisodeWorkView; onAssociationResult?: (message: string) => void;
}) {
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [input, setInput] = useState("");
  const [secondaryId, setSecondaryId] = useState<number | null>(null);
  const [pairs, setPairs] = useState<Pair[]>([]);
  const [pairReview, setPairReview] = useState<Reviewed | null>(null);
  const [source, setSource] = useState<Selection | null>(null);
  const [target, setTarget] = useState<Selection | null>(null);
  const [reviewed, setReviewed] = useState<Reviewed | null>(null);
  const command = useRef<{ body: string; id: string } | null>(null);
  const { markSaved } = useUnsavedChanges(pairs.length > 0 || reviewed !== null);
  const secondary = useQuery({
    queryKey: ["episode-work", secondaryId], enabled: secondaryId !== null,
    queryFn: () => api<EpisodeWorkView>(`/api/v1/episode-identities/${secondaryId}`),
  });
  const primaryId = work.primaryTmdbId;
  const other = secondary.data;
  const separate = other && other.seriesId !== work.seriesId && other.primaryTmdbId === secondaryId;
  const ready = Boolean(work.commandsEnabled && primaryId && separate && other?.commandsEnabled
    && (work.members || []).every(member => member.metadataFresh) && (other?.members || []).every(member => member.metadataFresh));
  const pairsCurrent = !pairs.length || pairReview && pairReview.primary === primaryId && pairReview.secondary === secondaryId
    && pairReview.primaryRevision === work.revision && pairReview.secondaryRevision === other?.revision;
  const current = reviewed && reviewed.primary === primaryId && reviewed.secondary === secondaryId
    && reviewed.primaryRevision === work.revision && reviewed.secondaryRevision === other?.revision;
  const resetReview = () => { setReviewed(null); command.current = null; };
  async function refresh() {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["episode-work"] }),
      client.invalidateQueries({ queryKey: ["episode-native"] }),
      client.invalidateQueries({ queryKey: ["resource-episode-resolution"] }),
      client.invalidateQueries({ queryKey: ["subscription"] }),
    ]);
  }
  function addPair() {
    if (!pairsCurrent || !primaryId || !secondaryId || !source || !target || source.revision !== other?.revision || target.revision !== work.revision
      || (source.item.native.season === 0) !== (target.item.native.season === 0)) return;
    if (pairs.some(pair => sameCoordinate(pair.source, source.item.native) || sameCoordinate(pair.target, target.item.native))) return;
    setPairs([...pairs, { source: source.item.native, target: target.item.native }]);
    setPairReview({ primary: primaryId, secondary: secondaryId, primaryRevision: target.revision, secondaryRevision: source.revision });
    setSource(null); setTarget(null); resetReview();
  }
  const canAdd = Boolean(ready && pairsCurrent && source && target && source.revision === other?.revision && target.revision === work.revision
    && (source.item.native.season === 0) === (target.item.native.season === 0)
    && !pairs.some(pair => sameCoordinate(pair.source, source.item.native) || sameCoordinate(pair.target, target.item.native)) && pairs.length < 200);
  async function save() {
    if (!current || !pairsCurrent || !ready || !reviewed) return;
    await action.run(async () => {
      onAssociationResult?.("");
      const payload: AssociationCommand = { primaryTmdbId: reviewed.primary, secondaryTmdbId: reviewed.secondary,
        confirmedPrimaryTmdbId: reviewed.primary, expectedPrimaryRevision: reviewed.primaryRevision,
        expectedSecondaryRevision: reviewed.secondaryRevision, pairs };
      const body = JSON.stringify(payload);
      if (!command.current || command.current.body !== body) command.current = { body, id: createRequestId() };
      const result = await api<AssociationAccepted>(`/api/v1/episode-identities/associations/${command.current.id}`, { method: "PUT", body });
      setPairs([]); setReviewed(null); setSource(null); setTarget(null); setSecondaryId(null); setInput(""); markSaved();
      onAssociationResult?.(associationResultMessage(result));
      await refresh();
      return result;
    }, onAssociationResult ? undefined : associationResultMessage, { commitDraft: true });
  }
  return <section className="episode-identity-panel" aria-label="作品与逐集对应">
    <h2>作品与逐集对应</h2>
    <ActionNotice feedback={action.feedback} />
    <div className="button-row"><Button type="button" variant="outline" disabled={action.busy} onClick={() => void action.run(refresh, "已重新读取同步资料")}>重新读取同步资料</Button>
      <Button type="button" variant="outline" disabled={action.busy || !work.commandsEnabled} onClick={() => void action.run(
        () => api<AsyncJobResponse>(`/api/v1/episode-identities/${work.requestedTmdbId}/sync`, { method: "POST" }), "编号资料同步已排队")}>同步本条目资料</Button></div>
    <p><strong>{primaryId ? `整理使用主 TMDB ${primaryId} 的原生编号` : "主 TMDB 待确认，自动整理已暂停"}</strong></p>
    <ul>{(work.members || []).map(member => <li key={member.tmdbId}>
      {member.title} · TMDB {member.tmdbId}{member.primary ? " · 主条目" : ""} · 已对应 {member.mappedEpisodeCount}/{member.nativeEpisodeCount} 集
      {!member.metadataFresh ? " · 资料待刷新" : !member.metadataComplete ? " · 资料待补齐" : ""}
    </li>)}</ul>
    {primaryId && <SourceNumberingReview tmdbId={primaryId} readOnly={!work.commandsEnabled} />}
    {(work.associations || []).length > 0 && <div aria-label="已有作品关联">{(work.associations || []).map(link => <div className="episode-association" key={link.id}>
      <span>TMDB {link.secondaryTmdbId} → 主 TMDB {link.primaryTmdbId} · {link.state === "active" ? "已关联" : "已撤回"}</span>
      {link.state === "active" && <Button type="button" variant="ghost" disabled={!work.commandsEnabled || action.busy} onClick={() => confirmation.ask({
        title: "撤回作品关联", message: "撤回后保留历史身份与文件。有执行记录的受影响任务暂停核对，尚未执行的需求重新匹配。",
        confirmLabel: "撤回关联", onConfirm: () => void action.run(async () => {
          onAssociationResult?.("");
          const result = await api<AssociationAccepted>(`/api/v1/episode-identities/associations/${link.id}/withdraw`, {
            method: "PUT", body: JSON.stringify({ expectedRevision: link.revision }),
          });
          onAssociationResult?.(associationResultMessage(result));
          await refresh(); return result;
        }, onAssociationResult ? undefined : associationResultMessage),
      })}>撤回关联</Button>}
    </div>)}</div>}
    {work.associationsTruncated && <p role="status">关联较多，请从对应条目继续核对。</p>}
    {!work.commandsEnabled && <p role="status">当前为兼容或准备状态，可查看已同步资料，尚未开放关联修改。</p>}
    {primaryId && <>
      <div className="button-row"><Label>另一条目的 TMDB ID<Input inputMode="numeric" value={input} onChange={event => setInput(event.target.value)} disabled={action.busy} /></Label>
        <Button type="button" variant="outline" disabled={action.busy || !/^[1-9]\d{0,14}$/.test(input) || Number(input) === primaryId} onClick={() => {
          setSecondaryId(Number(input)); setPairs([]); setSource(null); setTarget(null); resetReview();
        }}>读取另一条目</Button></div>
      {secondaryId !== null && <Button type="button" variant="outline" disabled={action.busy || !work.commandsEnabled} onClick={() => void action.run(
        () => api<AsyncJobResponse>(`/api/v1/episode-identities/${secondaryId}/sync`, { method: "POST" }), "另一条目的资料同步已排队")}>同步另一条目资料</Button>}
      {secondaryId !== null && (secondary.isPending ? <Loading /> : secondary.error ? <ErrorState error={secondary.error} /> : other && <>
        <p>另一条目：{other.members?.find(member => member.tmdbId === secondaryId)?.title || `TMDB ${secondaryId}`}</p>
        {!separate && <p role="alert">该条目已经关联，或自身还有其他关联。请从其主 TMDB 核对现有关系。</p>}
        <div className="episode-native-columns">
          <NativeEpisodePicker key={`source:${secondaryId}`} tmdbId={secondaryId} title="来源原生编号" disabled={!ready || action.busy}
            selected={source?.item.native} onSelect={setSource} />
          <NativeEpisodePicker key={`target:${primaryId}`} tmdbId={primaryId} title="主 TMDB 原生编号" disabled={!ready || action.busy}
            selected={target?.item.native} onSelect={setTarget} />
        </div>
        <Button type="button" variant="outline" disabled={!canAdd || action.busy} onClick={addPair}>加入该集对应</Button>
        {!pairsCurrent && <p role="alert">已选对应依赖的资料已变化，请移除后重新核对各集。</p>}
        {pairs.length > 0 ? <ul aria-label="待确认逐集对应">{pairs.map((pair, index) => <li key={`${pair.source.season}:${pair.source.episode}`}>
          {coordinate(pair.source)} → {coordinate(pair.target)} <Button type="button" variant="ghost" disabled={action.busy} onClick={() => {
            setPairs(pairs.filter((_, i) => i !== index)); resetReview();
          }}>移除该集对应</Button>
        </li>)}</ul> : <p>尚未选择逐集对应。仅确认同一作品不会自动认定所有集相同。</p>}
        <Label className="checkbox-row"><NativeCheckbox checked={Boolean(reviewed)} disabled={!ready || !pairsCurrent || action.busy} onChange={event => {
          command.current = null;
          setReviewed(event.target.checked && primaryId ? { primary: primaryId, secondary: secondaryId,
            primaryRevision: work.revision, secondaryRevision: other.revision } : null);
        }} />我确认属于同一作品，保留主 TMDB {primaryId}，仅关联明确列出的集或相同的提供方集 ID。</Label>
        {reviewed && !current && <p role="alert">资料已变化，请重新查看并确认主 TMDB 和逐集对应。</p>}
        <Button type="button" disabled={action.busy || !ready || !pairsCurrent || !current} onClick={() => void save()}>保存作品关联</Button>
      </>)}
    </>}
    {confirmation.element}
  </section>;
}

function NativeEpisodePicker({ tmdbId, title, disabled, selected, onSelect }: {
  tmdbId: number; title: string; disabled: boolean; selected?: Pair["source"]; onSelect: (selection: Selection) => void;
}) {
  const [season, setSeason] = useState("");
  const [episode, setEpisode] = useState("");
  const [filter, setFilter] = useState("");
  const pages = useInfiniteQuery({
    queryKey: ["episode-native", tmdbId, filter], initialPageParam: null as string | null,
    queryFn: ({ pageParam }) => api<NativeEpisodePage>(`/api/v1/episode-identities/${tmdbId}/episodes?${filter}${pageParam ? `&cursor=${encodeURIComponent(pageParam)}` : ""}`),
    getNextPageParam: (last) => last.nextCursor || undefined,
  });
  const rows = pages.data?.pages.flatMap(page => (page.items || []).map(item => ({ item, revision: page.workRevision }))) || [];
  const filterValid = (season === "" || /^\d{1,6}$/.test(season)) && (episode === "" || /^[1-9]\d{0,5}$/.test(episode));
  return <section className="episode-native-picker" aria-label={title}><h3>{title} · TMDB {tmdbId}</h3>
    <div className="button-row"><Label>季号<Input inputMode="numeric" value={season} onChange={event => setSeason(event.target.value)} /></Label>
      <Label>集号<Input inputMode="numeric" value={episode} onChange={event => setEpisode(event.target.value)} /></Label>
      <Button type="button" variant="outline" disabled={!filterValid} onClick={() => {
        const params = new URLSearchParams(); if (season !== "") params.set("season", season); if (episode !== "") params.set("episode", episode);
        setFilter(params.toString());
      }}>筛选编号</Button></div>
    {pages.isPending ? <Loading /> : pages.error ? <ErrorState error={pages.error} /> : <>
      {pages.data?.pages.some(page => !page.metadataFresh) && <p role="status">资料已过期，刷新后才能确认对应。</p>}
      {!rows.length ? <Empty>当前资料没有这些原生坐标</Empty> : <ul>{rows.map(value => <li key={`${value.item.native.season}:${value.item.native.episode}`}>
        <Button type="button" variant="ghost" aria-pressed={selected ? sameCoordinate(selected, value.item.native) : false}
          disabled={disabled || value.item.mappingState === "conflict" || value.item.mappingState === "pending"}
          onClick={() => onSelect(value)}>{coordinate(value.item.native)} · {value.item.title || "未命名"}</Button>
        <span>{nativeMappingLabel(value.item.mappingState)}{value.item.airDate ? ` · ${value.item.airDate}` : " · 播出日期未知"}</span>
        {value.item.target?.output && <span>整理输出：{coordinate(value.item.target.output)}</span>}
      </li>)}</ul>}
      {pages.hasNextPage && <Button type="button" variant="outline" disabled={pages.isFetchingNextPage} onClick={() => void pages.fetchNextPage()}>查看更多原生编号</Button>}
    </>}
  </section>;
}

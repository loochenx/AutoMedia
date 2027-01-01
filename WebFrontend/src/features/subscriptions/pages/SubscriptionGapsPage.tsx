import { Table } from "@/components/ui/table";
import { Button } from "@/components/ui/button";
import { EpisodeFactsDisclosure } from "../../jobs/components/TransferFacts";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../../../api";
import { JobReceipt, useJobReceipt } from "../../jobs/components/JobReceipt";
import { ActionNotice, Empty, ErrorState, Loading, OffsetPager, PageHeader, SegmentedFilter, Status, useConfirm } from "../../../shared/ui";
import { decisionHref,useDecisionLinks } from "../../jobs/decisionInbox";
import { jobDetailUrl, subscriptionUrl } from "../../jobs/presentation";
import { episodeWorkActive, episodeWorkLabel, queueEpisodeSearch, refreshEpisodeViews } from "../../episodes/episodeWork";
import type { components } from "../../../generated/api";
import { useActionFeedback } from "../../../hooks";
import { dateTimeLabel, episodeCoordinateLabel, gapGroupLabels, linkKindLabel, sourceLabel } from "../../../uiLabels";
import { usePosterListReturn } from "../../../shared/components/posterReturn";
import { gapListUrl, normalizeGapFilter, withGapOrigin } from "../../../shared/lib/detailNav";

import { MessageIntakeModal, withoutIntakeParams } from "../../resources/components/messageIntake";

type Gap = components["schemas"]["GapItem"];
type GapPage = components["schemas"]["GapPage"];
const filters = Object.keys(gapGroupLabels) as Array<keyof typeof gapGroupLabels>;
const endpoint = "/api/v1/subscriptions/gaps";
const limit = 30;
// Gap row labels also include read-only history. Canonical decision routes are
// only for known inbox reasons; unclassifiable holds stay on exact job details.
const inboxDecisions = new Set(["核对剧集编号", "选择资源", "核验历史文件"]);

function groupRepeatedReasons(rows: Gap[]): Gap[][] {
  const groups = new Map<string, Gap[]>();
  for (const row of rows) {
    const key = JSON.stringify(episodeWorkActive(row.episodeWork)
      ? [row.subscriptionId, row.season, row.episode]
      : [row.subscriptionId, row.group, row.reason, row.decisionLabel]);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key)!.push(row);
  }
  return [...groups.values()];
}

function gapSearchId(gap: Gap) {
  // v6 rows have no scope locator. Explicit null on v7 means no write target.
  return gap.searchTargetId === undefined ? gap.taskId : gap.searchTargetId;
}
function gapId(gap: Gap) {
  return `${gap.subscriptionId}:${gap.season}:${gap.episode}`;
}

export function SubscriptionGapsPage() {
  const location = useLocation();
  const navigate = useNavigate();
  const canonical=useDecisionLinks();
  const [params, setParams] = useSearchParams();
  const intakeTrigger = useRef<HTMLButtonElement>(null);
  const openedHere = useRef(false);
  const intakeOpen = params.get("action") === "message";
  const openIntake = () => {
    openedHere.current = true;
    intakeTrigger.current?.focus({ preventScroll: true });
    const next = withoutIntakeParams(params);
    next.set("action", "message");
    setParams(next, { preventScrollReset: true, state: location.state });
  };
  const closeIntake = () => {
    if (openedHere.current) {
      openedHere.current = false;
      void navigate(-1);
    } else {
      // A bookmarked or refreshed dialog has no known previous gap-list entry.
      setParams(withoutIntakeParams, { replace: true, preventScrollReset: true, state: location.state });
    }
    requestAnimationFrame(() => intakeTrigger.current?.focus({ preventScroll: true }));
  };
  const rawFilter = params.get("filter");
  const canonicalFilter = normalizeGapFilter(rawFilter);
  // Normalize on the very first render so even the first request stays in
  // the bookmarked protected scope. Replace the URL without losing its context.
  const filter = filters.find(key => key === canonicalFilter) ?? "all";
  useEffect(() => {
    if (rawFilter === canonicalFilter || canonicalFilter === null) return;
    const next = new URLSearchParams(params);
    next.set("filter", canonicalFilter);
    void navigate({ pathname: location.pathname, search: next.toString(), hash: location.hash },
      { replace: true, preventScrollReset: true, state: location.state });
  }, [rawFilter, canonicalFilter, params, location, navigate]);
  const subscriptionId = params.get("subscriptionId");
  const season = params.get("season");
  const episode = params.get("episode");
  const scoped = params.has("subscriptionId") || params.has("season") || params.has("episode");
  const scopeValid = !scoped || (!!subscriptionId && subscriptionId.length<=128
    && (season===null || /^\d{1,4}$/.test(season))
    && (episode===null || (season!==null && /^[1-9]\d{0,4}$/.test(episode))));
  const requestScope = new URLSearchParams();
  if (subscriptionId) requestScope.set("subscriptionId",subscriptionId);
  if (season!==null) requestScope.set("season",season);
  if (episode!==null) requestScope.set("episode",episode);
  const setPage = (values: Record<string,string>) =>
    setParams(new URLSearchParams([...requestScope,...Object.entries(values)]));
  const rawOffset = Number(params.get("offset"));
  const offset = Number.isSafeInteger(rawOffset) && rawOffset > 0 ? rawOffset : 0;
  const action = useActionFeedback();
  const client = useQueryClient();
  const [pendingIds, setPendingIds] = useState<string[]>([]);
  const [submittedScope, setSubmittedScope] = useState("");
  const scopeKey = JSON.stringify([requestScope.toString(), filter, offset]);
  const receipt = useJobReceipt("subscriptionId", "season", "episode", "filter", "offset");
  const confirmation = useConfirm();
  const returnState = { gapSearch: params.toString() };
  const list = useQuery({
    queryKey: ["subscriptions", "gaps", filter, offset, requestScope.toString()],
    enabled:scopeValid,
    queryFn: ({ signal }) => api<GapPage>(`${endpoint}?limit=${limit}&offset=${offset}&filter=${filter}${scoped?"&"+requestScope:""}`, { signal }),
    refetchInterval: query => document.hidden ? false
      : (pendingIds.length || query.state.data?.items.some(row => episodeWorkActive(row.episodeWork))) ? 3000 : 15000,
  });
  const checkedScope = list.data?.scope;
  const wrongScope = scoped && !!list.data && (checkedScope?.subscriptionId!==subscriptionId ||
    (checkedScope?.season ?? null)!==(season===null?null:Number(season)) ||
    (checkedScope?.episode ?? null)!==(episode===null?null:Number(episode)));
  const data = wrongScope ? undefined : list.data;
  const gapList = usePosterListReturn(gapListUrl(params), data?.items.length ?? 0);
  const durable = useQuery({
    queryKey:["gap-receipt",receipt.gapRequestId], enabled:!!receipt.gapRequestId, retry:false, refetchOnMount:"always",
    queryFn:({signal})=>api<components["schemas"]["GapJob"]>(endpoint+"/refresh/"+encodeURIComponent(receipt.gapRequestId),{signal}),
  });
  const durableResult=receipt.gapRequestId && !durable.isFetching && !durable.error && durable.data?.requestId===receipt.gapRequestId ? durable.data : null;
  const ids = (values?:string[])=>[...new Set((values ?? []).filter((v):v is string=>typeof v==="string").map(v=>v.includes(":")?v:"job:"+v)
    .filter(v=>/^job:[a-zA-Z0-9_-]{1,128}$/.test(v)))].slice(0,100);
  const archived=receipt.gapRequestId ? ids(durableResult?.archivedJobIds) : [];
  const archivedCount=receipt.gapRequestId ? archived.length : receipt.archived;
  const live=receipt.gapRequestId ? ids(durableResult?.jobIds ?? (durableResult?.jobId ? [durableResult.jobId] : [])).filter(v=>!archived.includes(v)) : receipt.jobIds;
  const oneEpisode=!!subscriptionId && season!==null && episode!==null;
  const actionTitle=oneEpisode ? "补搜本集" : "补搜本页";
  const batchIds = filter === "waiting" ? (data?.items ?? []).flatMap(
    item => { const target = gapSearchId(item); const inScope=(!subscriptionId || item.subscriptionId===subscriptionId) && (season===null || item.season===Number(season)) && (episode===null || item.episode===Number(episode)); return inScope && target && item.canSearch && !episodeWorkActive(item.episodeWork) ? [target] : []; },
  ) : [];
  function refresh(ids: string[]) {
    if (!ids.length || action.busy) return;
    setPendingIds(ids);
    setSubmittedScope(scopeKey);
    void action.run(async () => {
      try {
        const result = await queueEpisodeSearch(ids);
        receipt.record(result);
        return result;
      } finally {
        void refreshEpisodeViews(client);
      }
    }, ({ acceptedCount, archivedJobIds }) => archivedJobIds?.length ? `已找回 ${acceptedCount} 集的原补搜回执，未重复提交` : `已为 ${acceptedCount} 集登记补搜`).finally(() => setPendingIds([]));
  }

  return <>
    <PageHeader title="缺集管理" extra={
      <Button type="button" variant="outline" ref={intakeTrigger} onClick={openIntake}>从消息批量补集</Button>
    } actions={filter === "waiting" ? [{
      key: "refresh", label: actionTitle, primary: true,
      disabled: action.busy || !!list.error || !batchIds.length,
      onSelect: () => confirmation.ask({
        title: actionTitle, message: `只处理本页可补搜的 ${batchIds.length} 集，不提交新转存。`,
        confirmLabel: "开始补搜", danger: false, onConfirm: () => refresh(batchIds),
      }),
    }] : []} />
    {intakeOpen && <MessageIntakeModal onClose={closeIntake} onDone={async () => {
      await refreshEpisodeViews(client);
    }} />}
    {confirmation.element}
    {(!scopeValid || wrongScope) && <p role="alert">无法确认此缺集范围。未展示其他订阅或剧集。</p>}
    {list.error && <ErrorState error={list.error} />}
    {list.isLoading && <Loading />}
    {data && <div className="panel-stack">
      {scoped && <p>当前范围：{episode !== null && season !== null ? episodeCoordinateLabel(Number(season),Number(episode))
        : season !== null ? season==="0"?"特别篇":`第 ${season} 季` : "当前订阅"} · <Link to="/subscriptions/gaps">查看全部缺集</Link></p>}
      {data.inventoryBlocked > 0 && <aside className="list-row" role="status">
        <div>{data.inventoryBlocked} 个订阅等待库存核对，暂未计入缺集。</div>
        <Button asChild variant="ghost"><Link to="/library/assets">查看库存</Link></Button>
      </aside>}
      <SegmentedFilter label="按处理进度筛选" value={filter} disabled={action.busy}
        options={filters.map(key => [key, gapGroupLabels[key], data.inventoryBlocked && !data.counts[key] ? "—" : data.counts[key]])}
        onChange={value => setPage(value === "all" ? {} : { filter: value })} />
      <ActionNotice feedback={submittedScope === scopeKey ? action.feedback : null} />
      {receipt.gapRequestId && !durableResult && <p role="status">{durable.isFetching ? "正在读取本轮补搜回执…" : "暂未读到本轮补搜回执。"} {!durable.isFetching && <Button variant="outline" onClick={()=>void durable.refetch()}>重新读取回执</Button>}</p>}
      {archivedCount>0 && <p role="status">{archivedCount} 个补搜作业的历史记录已清理，不会重复提交。</p>}
      {live.length <= 1 ? <JobReceipt jobId={live[0] || ""} href={withGapOrigin(jobDetailUrl(live[0] || ""), params)} label="查看本轮补搜" />
        : <details className="secondary-details"><summary>本轮补搜 · {live.length} 个作业</summary>
          <ol>{live.map((id,index) => <li key={id}><Link to={withGapOrigin(jobDetailUrl(id), params)}>查看补搜作业 {index+1}</Link></li>)}</ol>
        </details>}
      {!data.items.length ? <Empty action={!offset && filter !== "all" && <Button variant="outline" type="button" onClick={() => setPage({})}>清除筛选</Button>}>
        {data.inventoryBlocked ? "库存核对中，缺集统计尚不完整" : offset ? "本页已无缺集" : filter === "all" ? "暂无已确认的缺集" : "此状态下暂无缺集"}
      </Empty> :
        <section className="list" ref={gapList.grid}>
          {groupRepeatedReasons(data.items).map(([first, ...others]) => {
            const renderGap = (gap: Gap, grouped = false) => {
              const target = gapSearchId(gap);
              const submitting = !!target && pendingIds.includes(target);
              const workActive = episodeWorkActive(gap.episodeWork);
              const openDecision = canonical && inboxDecisions.has(gap.decisionLabel || "");
              return <article className="list-row gap-row"
                aria-label={`${gap.title} ${episodeCoordinateLabel(gap.season, gap.episode)}`} key={gapId(gap)}>
                <div>
                  <div className="row-actions">
                    <strong><Link className="gap-episode-link" data-poster-id={gapId(gap)}
                      onClick={event => {
                        if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey)
                          gapList.remember(gapId(gap));
                      }}
                      to={withGapOrigin(subscriptionUrl(gap), params)} state={{ ...returnState, posterReturnKey: gapList.returnKey,
                        rowAnchor:{id:gapId(gap), url:gapListUrl(params), top:window.scrollY, pages:1} }}>
                      {!grouped && `${gap.title} · `}{episodeCoordinateLabel(gap.season, gap.episode)}
                    </Link></strong>
                    {!grouped && <Status value={gap.group === "review" ? "warning" : gap.group === "processing" ? "running" : "muted"}
                      label={gapGroupLabels[gap.group]} />}
                  </div>
                  {submitting ? <p role="status">正在提交补搜</p>
                    : workActive && gap.episodeWork
                      ? <p role="status">{episodeWorkLabel(gap.episodeWork)}</p>
                      : !grouped && <p>{gap.reason}</p>}
                  {!submitting && !workActive && !!gap.alternatives?.length && <p>推荐来源 · {gap.alternatives.map(item =>
                    [sourceLabel(item.source), item.resolution, linkKindLabel(item.kind)].filter(Boolean).join(" ")
                  ).join("、")}</p>}
                  {!workActive && gap.nextSearchAt && <p>下次补搜计划 {dateTimeLabel(gap.nextSearchAt)}</p>}
                </div>
                {gap.taskId && gap.requiresDecision && !workActive && !submitting && <Button asChild variant="outline"><Link
                  to={openDecision ? decisionHref(`media:${gap.taskId}`, undefined, undefined, "/subscriptions/gaps?" + params.toString())
                    : withGapOrigin(jobDetailUrl(`media:${gap.taskId}`), params)}
                  state={openDecision ? { backgroundLocation: location, decisionReturn: "/subscriptions/gaps?" + params.toString(), decisionReturnState: returnState } : returnState}>
                  {gap.decisionLabel || "处理缺集"}</Link></Button>}
                {gap.taskId && gap.watchReason && gap.watchReason !== "historical_transfer" && !gap.canSearch && !gap.requiresDecision && !workActive &&
                  <Button asChild variant="ghost"><Link to={withGapOrigin(jobDetailUrl(`media:${gap.taskId}`), params)}
                    data-poster-id={`record:${gapId(gap)}:${gap.taskId}`}
                    onClick={event => {
                      if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey)
                        gapList.remember(`record:${gapId(gap)}:${gap.taskId}`);
                    }}
                    state={{ ...returnState, posterReturnKey: gapList.returnKey,
                        rowAnchor:{id:`record:${gapId(gap)}:${gap.taskId}`, url:gapListUrl(params), top:window.scrollY, pages:1} }}>查看任务记录</Link></Button>}
                {gap.taskId && <EpisodeFactsDisclosure taskId={gap.taskId}/>}
                <SearchHistory gap={gap} />
              </article>;
            };
            if (!others.length) return renderGap(first);
            return <details className="secondary-details" key={gapId(first)}>
              <summary>{first.title} · {others.length + 1} 集 · {gapGroupLabels[first.group]}</summary>
              <p>{first.reason}</p>
              <div className="list">{[first, ...others].map(gap => renderGap(gap, true))}</div>
            </details>;
          })}
        </section>}
      <OffsetPager offset={offset} limit={limit} total={data.total} label="缺集分页" disabled={action.busy || list.isFetching}
        onChange={next => setPage({ filter, offset: String(next) })} />
      {!!data.outcomes?.length && <details className="gap-outcomes">
        <summary>渠道补集效果</summary>
        <Table>
          <thead><tr><th>来源</th><th>当前覆盖</th><th>累计补齐</th></tr></thead>
          <tbody>{data.outcomes.map((row, index) => <tr key={index}>
            <th scope="row">{[sourceLabel(row.source), row.name].filter(Boolean).join(" · ")}</th>
            <td>{row.indexed} 集</td><td>{row.delivered} 集</td>
          </tr>)}</tbody>
        </Table>
        <p>当前覆盖按缺集索引统计。累计补齐仅计有交付回执的补搜或换源剧集，各来源分别去重。</p>
      </details>}
      {!scoped && <NumberingAudit returnState={returnState} />}
    </div>}
  </>;
}

function SearchHistory({ gap }: { gap: Gap }) {
  if (!gap.searches.length) return null;
  return <details>
    <summary>检索记录 · {gap.searches.length}</summary>
    {gap.firstSeenAt && <p>首次发现 {dateTimeLabel(gap.firstSeenAt)}</p>}
    {gap.searches.map((item, index) => <p key={index}>
      <strong>{sourceLabel(item.source)} · {item.status}</strong>
      {item.hits > 0 && <> · 本次查询返回 {item.hits} 条</>} · {dateTimeLabel(item.checkedAt)}
      {(item.scope || item.query) && <><br />{[item.scope, item.query].filter(Boolean).join(" · ")}</>}
    </p>)}
  </details>;
}

function NumberingAudit({ returnState }: { returnState: { gapSearch: string } }) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const audit = useQuery({
    queryKey: ["subscriptions", "gaps", "numbering-audit", offset],
    queryFn: ({ signal }) => api<components["schemas"]["NumberingAudit"]>(
      `${endpoint}/numbering-audit?limit=${limit}&offset=${offset}`, { signal }),
    enabled: open,
  });
  const { data } = audit;
  return <details className="gap-outcomes" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>已入库编号核查</summary>
    {audit.isLoading && <Loading />}
    {audit.error && <ErrorState error={audit.error} />}
    {!audit.error && data && <>
      <p>{data.total ? `${data.total} 个文件的编号待核对` : !data.checked ? "还没有可核对的原文件证据" : "已核对的原文件未发现编号冲突"}。{Boolean(data.unverified) && `另有 ${data.unverified} 个文件未核实。`}</p>
      {data.items.map(row => <div className="list-row" key={row.assetId ?? row.taskId}>
        <div>
          <strong>{row.title}</strong>
          <p>原编号 {episodeCoordinateLabel(row.declaredSeason, row.declaredEpisode ?? row.episode)} · 入库 {episodeCoordinateLabel(row.outputSeason, row.episode)}</p>
        </div>
        <Button asChild variant="outline"><Link to={jobDetailUrl(`media:${row.taskId}`)} state={returnState}>查看任务</Link></Button>
      </div>)}
      <OffsetPager offset={offset} limit={limit} total={data.total} label="编号核查分页"
        disabled={audit.isFetching} onChange={setOffset} />
    </>}
  </details>;
}

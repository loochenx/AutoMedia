import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading, OffsetPager, PageHeader, SegmentedFilter, Status } from "../components/UI";
import { jobDetailUrl, subscriptionUrl } from "../features/jobs/presentation";
import type { components } from "../generated/api";
import { useActionFeedback, useVisiblePollInterval } from "../hooks";
import { dateTimeLabel, episodeCoordinateLabel, gapGroupLabels, sourceLabel } from "../uiLabels";
import { SubscriptionSections } from "./subscription/SubscriptionSections";

type Gap = components["schemas"]["GapItem"];
type GapPage = components["schemas"]["GapPage"];
const filters = Object.keys(gapGroupLabels) as Array<keyof typeof gapGroupLabels>;
const endpoint = "/api/v1/subscriptions/gaps";
const limit = 30;

export function SubscriptionGapsPage() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const filter = filters.find(key => key === params.get("filter")) ?? "all";
  const rawOffset = Number(params.get("offset"));
  const offset = Number.isSafeInteger(rawOffset) && rawOffset > 0 ? rawOffset : 0;
  const action = useActionFeedback();
  const list = useQuery({
    queryKey: ["subscriptions", "gaps", filter, offset],
    queryFn: ({ signal }) => api<GapPage>(`${endpoint}?limit=${limit}&offset=${offset}&filter=${filter}`, { signal }),
    refetchInterval: useVisiblePollInterval(30_000),
  });
  const { data } = list;
  const disabled = action.busy || !data || !!list.error;
  const disabledAll = disabled || !data?.searchable;
  function refresh(deep: boolean, gap?: Gap) {
    // 服务端将缺省和空列表解释为全部待搜。单集没有原任务时不能退化成全量补搜。
    if (gap && (!gap.canSearch || !gap.taskId)) return;
    void action.run(() => post(`${endpoint}/refresh`, {
      ...(gap ? { taskIds: [gap.taskId] } : {}),
      deep,
    }), `${gap ? gap.title + " " + episodeCoordinateLabel(gap.season, gap.episode) : "可补搜的缺集"}已加入${deep ? "深度" : ""}补搜队列`);
  }

  return <>
    <SubscriptionSections active="gaps" />
    <PageHeader title="缺集管理" actions={[
      { key: "sources", label: "外部来源", onSelect: () => navigate("/config?tab=sources") },
      { key: "deep", label: "全部深度补搜", disabled: disabledAll, onSelect: () => refresh(true) },
      { key: "refresh", label: "全部补搜", primary: true, disabled: disabledAll, onSelect: () => refresh(false) },
    ]} />
    {list.error && <ErrorState error={list.error} />}
    {list.isLoading && <Loading />}
    {data && <div className="panel-stack">
      {data.inventoryBlocked > 0 && <aside className="list-row" role="status">
        <div>{data.inventoryBlocked} 个订阅等待库存核对，暂未计入缺集。</div>
        <Link className="button-link" to="/library/assets">查看库存</Link>
      </aside>}
      <SegmentedFilter label="缺集状态" value={filter}
        options={filters.map(key => [key, `${gapGroupLabels[key]} ${data.counts[key]}`])}
        onChange={value => setParams(value === "all" ? {} : { filter: value })} />
      <ActionNotice feedback={action.feedback} />
      {!data.items.length ? <Empty>{offset ? "本页已无缺集" : filter === "all" ? "暂无已确认的缺集" : "此状态下暂无缺集"}</Empty> :
        <div className="list">
          {data.items.map(gap => <article className="list-row gap-row" aria-label={`${gap.title} ${episodeCoordinateLabel(gap.season, gap.episode)}`}
            key={`${gap.subscriptionId}:${gap.season}:${gap.episode}`}>
            <div>
              <div className="row-actions">
                <strong>{gap.title} · {episodeCoordinateLabel(gap.season, gap.episode)}</strong>
                <Status value={gap.group === "review" ? "warning" : gap.group} label={gapGroupLabels[gap.group]} />
              </div>
              <p>{gap.reason}</p>
              {gap.nextSearchAt && <p>下次补搜 {dateTimeLabel(gap.nextSearchAt)}</p>}
            </div>
            <div className="row-actions">
              <Link className="button-link" to={subscriptionUrl(gap)} state={{ gapSearch: params.toString() }}>查看分集</Link>
              {gap.taskId && <Link className="button-link" to={jobDetailUrl(`media:${gap.taskId}`)}>查看任务</Link>}
              {gap.canSearch && gap.taskId && <>
                <button disabled={disabled} onClick={() => refresh(false, gap)}>补搜</button>
                <button disabled={disabled} onClick={() => refresh(true, gap)}>深度补搜</button>
              </>}
            </div>
            <SearchHistory gap={gap} />
          </article>)}
        </div>}
      <OffsetPager offset={offset} limit={limit} total={data.total} label="缺集分页" disabled={list.isFetching}
        onChange={next => setParams({ filter, offset: String(next) })} />
    </div>}
  </>;
}

function SearchHistory({ gap }: { gap: Gap }) {
  return <details>
    <summary>检索记录 · {gap.searches.length}</summary>
    {gap.firstSeenAt && <p>首次发现 {dateTimeLabel(gap.firstSeenAt)}</p>}
    {gap.searches.map((item, index) => <p key={index}>
      <strong>{sourceLabel(item.source)} · {item.status}</strong>
      {" · "}{item.hits} 条 · {dateTimeLabel(item.checkedAt)}
      {(item.scope || item.query) && <><br />{[item.scope, item.query].filter(Boolean).join(" · ")}</>}
    </p>)}
  </details>;
}

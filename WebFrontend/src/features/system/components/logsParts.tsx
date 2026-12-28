import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId } from "react";
import { Search, X } from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";
import { useDebouncedValue, useVisiblePollInterval } from "../../../hooks";
import { api, ApiError } from "../../../api";
import { Empty, ErrorState, FilterBar, ImeInput, Loading, Status } from "../../../shared/ui";
import type { LogPage } from "../../../types";
import { logLevelLabels } from "../../../uiLabels";

const DAY = { month: "numeric", day: "numeric" } as const;
const CLOCK = { hour: "2-digit", minute: "2-digit" } as const;

function moment(value: string): string {
  if (!Number.isFinite(Date.parse(value))) return "时间未知";
  return new Date(value).toLocaleString("zh-CN", { ...DAY, ...CLOCK });
}

/** 同一天的窗口不必把日期说两遍——作业几乎都在同一天内跑完。 */
function windowLabel(since: string, until: string): string {
  if (!since) return `${moment(until)} 之前`;
  if (!until) return `${moment(since)} 之后`;
  const start = new Date(since);
  const end = new Date(until);
  if (!Number.isFinite(+start) || !Number.isFinite(+end)) return "时间未知";
  return start.toDateString() === end.toDateString()
    ? `${moment(since)} – ${end.toLocaleTimeString("zh-CN", CLOCK)}`
    : `${moment(since)} – ${moment(until)}`;
}

// The endpoint reads a local index snapshot, not Telegram. Only request it after
// deliberate navigation; these totals are neither a log filter nor a job trace.
function TelegramIndexSnapshot() {
  const state = useQuery({
    queryKey: ["telegram-recent-index"],
    queryFn: ({ signal }) => api<{ jobId?: string; bodyLinkCount?: number; entityLinkCount?: number;
      buttonLinkCount?: number; unresolved115Count?: number }>("/api/v1/telegram/index/status", { signal }),
    retry: false,
  });
  const fields = [["正文命中", state.data?.bodyLinkCount], ["实体命中", state.data?.entityLinkCount],
    ["按钮命中", state.data?.buttonLinkCount], ["未解析 115 引用", state.data?.unresolved115Count]] as const;
  return <CardSection className="field-group" aria-labelledby="index-diagnostic-title">
    <h2 id="index-diagnostic-title">最近一次频道索引</h2>
    {state.isPending ? <Loading /> : state.isError ? <p>索引统计暂不可用。</p> : !state.data?.jobId ? <p>尚无索引记录。</p> :
      <><dl className="stat-grid compact">{fields.map(([label, value]) => <div className="detail-grid" key={label}><dt>{label}</dt><dd>{typeof value === "number" ? value.toLocaleString("zh-CN") : "—"}</dd></div>)}</dl>
        <p>下方为全站日志。</p></>}
    <Link to="/config?tab=channels">返回资源频道</Link>
  </CardSection>;
}

export function LogsPanel() {
  const client = useQueryClient();
  const [params, setParams] = useSearchParams();
  const level = params.get("level") || (params.get("since") || params.get("until") ? "all" : "problems");
  const categoryOptions = useId();
  const category = params.get("category") || "";
  const since = params.get("since") || "";
  const until = params.get("until") || "";
  // 清掉时间窗要一次动两个参数，所以这里直接改 search params：useFilters 的
  // update 一次只认一个键，连着调两次会互相覆盖。
  const patch = (changes: Record<string, string>) => setParams((current) => {
    for (const [key, value] of Object.entries(changes)) {
      if (value) current.set(key, value);
      else current.delete(key);
    }
    return current;
  });

  const debouncedCategory = useDebouncedValue(category);
  const query = new URLSearchParams({ level: level === "all" ? "" : level, category: debouncedCategory, limit: "200" });
  if (since) query.set("since", since);
  if (until) query.set("until", until);
  const scope = query.toString();
  const poll = useVisiblePollInterval(5000);
  const logs = useInfiniteQuery({
    queryKey: ["logs", scope],
    initialPageParam: "",
    queryFn: ({ pageParam, signal }) => {
      const params = new URLSearchParams(scope);
      if (pageParam) params.set("cursor", pageParam);
      return api<LogPage>(`/api/v1/logs?${params}`, { signal });
    },
    getNextPageParam: (last, _pages, _cursor, cursors) =>
      last.nextCursor && !cursors.includes(last.nextCursor) ? last.nextCursor : undefined,
    retry: false,
    gcTime: 0,
    // Refresh the active cursor chain in order, without multiplying polling
    // traffic or clearing a load-more error before the user can retry it.
    refetchInterval: result => !result.state.error && poll && poll * Math.max(1, result.state.data?.pages.length ?? 1),
  });
  const rows = new Map<string, LogPage["items"][number]>();
  const legacyOccurrences = new Map<string, number>();
  for (const item of logs.data?.pages.flatMap(page => page.items) ?? []) {
    if (item.eventId) {
      rows.set(item.eventId, item);
    } else {
      // A legacy backend has no event identity. Keep distinct occurrences,
      // including messages whose visible fields are byte-for-byte the same.
      const textKey = JSON.stringify([item.timestamp, item.level, item.category, item.message]);
      const occurrence = (legacyOccurrences.get(textKey) ?? 0) + 1;
      legacyOccurrences.set(textKey, occurrence);
      rows.set(`legacy:${textKey}:${occurrence}`, item);
    }
  }
  const expiredCursor = logs.isFetchNextPageError && logs.error instanceof ApiError && [400, 409].includes(logs.error.status);
  const stillFiltering = category !== debouncedCategory;
  const first = logs.data?.pages[0];
  const oldest = first?.oldestEventAt, newest = first?.newestEventAt;
  const hasWindow = Boolean(since || until);
  const outside = !!(until && oldest && Date.parse(until) < Date.parse(oldest)) ||
    !!(since && newest && Date.parse(since) > Date.parse(newest));
  const partial = !outside && !!(since && oldest && Date.parse(since) < Date.parse(oldest) ||
    until && newest && Date.parse(until) > Date.parse(newest));
  const windowEmpty = !oldest || !newest ? "无可用的日志时间范围，无法核实历史情况" :
    outside ? "所选时段不在当前日志范围内" : partial ? "所选时段仅部分在当前日志范围内，未找到匹配记录" : "该时段的现存日志中没有匹配记录";

  return (
    <>
      {params.get("diagnostic") === "telegram-index" && <TelegramIndexSnapshot />}
      {(since || until) && (
        <p className="log-window" role="status">
          {/* 作业还在跑时没有终点，说「起点之后」比编一个「到现在」诚实。 */}
          只看 {windowLabel(since, until)} 这段时间的全站日志
          {oldest && newest && <span> · 现存记录：{windowLabel(oldest, newest)}</span>}
          <Button variant="outline" type="button" onClick={() => patch({ since: "", until: "", level })}>
            <X size={14} />看全部
          </Button>
        </p>
      )}
      <FilterBar
        filters={[{
          key: "level", segmented: true,
          label: "日志级别",
          value: level,
          onChange: (value) => patch({ level: value }),
          options: [["problems", "警告及以上"], ["all", "全部级别"], ["ERROR", "错误"], ["WARNING", "警告"], ["INFO", "信息"]],
        }]}
      >
        <div className="filter-search">
          <Search size={16} aria-hidden="true" />
          <ImeInput aria-label="日志分类" list={categoryOptions} autoComplete="off" value={category}
            onChange={event => patch({ category: event.target.value })} placeholder="筛选日志分类" />
          <datalist id={categoryOptions}>
            {["main", "pansou", "pipeline", "telegram"].map(name => <option key={name} value={name} />)}
          </datalist>
        </div>
      </FilterBar>
      {logs.isLoading || stillFiltering ? <Loading /> : !logs.data && logs.error ? (
        <div className="detail-stack">
          <ErrorState error={logs.error} />
          <div className="row-actions"><Button variant="outline" type="button" disabled={logs.isFetching} onClick={() => void logs.refetch()}>重试读取</Button></div>
        </div>
      ) : !rows.size ? (
        <Empty action={level === "problems" && !category && !since && !until ? <Button variant="outline" type="button" onClick={() => patch({ level: "all" })}>查看全部日志</Button> : (level !== "all" || category || since || until) &&
          <Button variant="outline" type="button" onClick={() => patch({ level: "all", category: "", since: "", until: "" })}>清除筛选</Button>}>
          {hasWindow ? windowEmpty : level === "problems" && !category && !since && !until ? "暂无异常日志" : level !== "all" || category || since || until ? "没有匹配的日志" : "暂无日志"}
        </Empty>
      ) : (
        <div className="detail-stack">
          <section className="log-view" aria-label="日志记录">
            {[...rows].map(([id, item]) => (
              <article key={id}>
                <time>{moment(item.timestamp)}</time>
                <Status value={item.level.toLowerCase()} label={logLevelLabels[item.level] || item.level} />
                <code>{item.category}</code>
                <p>{item.message}</p>
              </article>
            ))}
          </section>
          {(logs.isFetchNextPageError || logs.isRefetchError) && <p role="status" className="text-warning">
            {expiredCursor ? "较早的分页已失效，已保留当前记录。" : logs.isFetchNextPageError
              ? "暂时无法加载更早日志，已保留当前记录。" : "暂时无法刷新日志，已保留当前记录。"}
          </p>}
          {(logs.hasNextPage || logs.isRefetchError) && <div className="row-actions">
            {expiredCursor && <Button variant="outline" type="button" onClick={() => void client.resetQueries({ queryKey: ["logs", scope], exact: true })}>重新读取日志</Button>}
            {logs.hasNextPage && !expiredCursor && <Button variant="outline" type="button" disabled={logs.isFetching} aria-busy={logs.isFetchingNextPage}
              onClick={() => void logs.fetchNextPage({ cancelRefetch: false })}>
              {logs.isFetchingNextPage ? "正在加载…" : logs.isFetchNextPageError ? "重试加载更早日志" : "加载更早日志"}
            </Button>}
            {logs.isRefetchError && <Button variant="outline" type="button" disabled={logs.isFetching} onClick={() => void logs.refetch()}>重试刷新</Button>}
          </div>}
        </div>
      )}
    </>
  );
}

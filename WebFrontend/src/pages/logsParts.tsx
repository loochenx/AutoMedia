import { useQuery } from "@tanstack/react-query";
import { X } from "lucide-react";
import { useSearchParams } from "react-router-dom";
import { useDebouncedValue } from "../hooks";
import { api } from "../api";
import { Empty, ErrorState, FilterBar, ImeInput, Loading, Status } from "../components/UI";
import { logLevelLabels } from "../uiLabels";

/** 一条运行日志，见 app/log_buffer.py 里写入的字段。 */
type LogEntry = {
  timestamp: string;
  level: string;
  category: string;
  message: string;
};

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

/**
 * 运行日志。它曾经是一个顶级入口，和任务详情的事件流各说各的——同一次失败在
 * 两处都有记录，却没有任何一句话说明该看哪个。现在它是任务中心的一个页签，
 * 并且接受一个时间窗：从某个作业跳过来时，只显示它运行的那几分钟。
 */
export function LogsPanel() {
  const [params, setParams] = useSearchParams();
  const level = params.get("level") || "";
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
  const query = new URLSearchParams({ level, category: debouncedCategory, limit: "200" });
  if (since) query.set("since", since);
  if (until) query.set("until", until);
  const logs = useQuery({
    queryKey: ["logs", query.toString()],
    queryFn: () => api<{ items: LogEntry[] }>(`/api/v1/logs?${query}`),
    refetchInterval: () => document.hidden ? false : 5000,
  });

  return (
    <>
      {(since || until) && (
        <p className="log-window" role="status">
          {/* 作业还在跑时没有终点，说「起点之后」比编一个「到现在」诚实。 */}
          只看 {windowLabel(since, until)} 这段时间
          <button type="button" onClick={() => patch({ since: "", until: "" })}>
            <X size={14} />看全部
          </button>
        </p>
      )}
      <FilterBar
        filters={[{
          key: "level", segmented: true,
          label: "日志级别",
          value: level,
          onChange: (value) => patch({ level: value }),
          options: [["", "全部级别"], ["ERROR", "错误"], ["WARNING", "警告"], ["INFO", "信息"]],
        }]}
      >
        <ImeInput aria-label="日志分类" value={category} onChange={(event) => patch({ category: event.target.value })} placeholder="分类" />
      </FilterBar>
      {logs.isLoading ? <Loading /> : logs.error ? <ErrorState error={logs.error} /> : !logs.data?.items.length ? (
        <Empty hint={since || until
          ? "这段时间里没有留下日志，取消时间窗再看看。"
          : "当前筛选条件下没有记录，放宽级别或清空分类再看看。"}>暂无日志</Empty>
      ) : (
        <section className="log-view">
          {logs.data.items.map((item, index) => (
            <article key={`${item.timestamp}-${index}`}>
              <time>{moment(item.timestamp)}</time>
              <Status value={item.level.toLowerCase()} label={logLevelLabels[item.level] || item.level} />
              <code>{item.category}</code>
              <p>{item.message}</p>
            </article>
          ))}
        </section>
      )}
    </>
  );
}

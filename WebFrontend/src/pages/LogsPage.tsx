import { useQuery } from "@tanstack/react-query";
import { api } from "../api";
import { Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { useFilters } from "../hooks";

export function LogsPage() {
  const [filters, update] = useFilters({ level: "", category: "" });
  const query = new URLSearchParams({ ...filters, limit: "200" });
  const logs = useQuery({ queryKey: ["logs", query.toString()], queryFn: () => api<{ items: any[] }>(`/api/v1/logs?${query}`), refetchInterval: 5000 });
  return <><PageHeader eyebrow="OPERATING LOGS" title="运行日志" description="用于诊断进程与集成运行情况；任务的持久化时间线请在任务中心查看。" /><div className="filter-bar"><select value={filters.level} onChange={(event) => update("level", event.target.value)}><option value="">全部级别</option><option value="ERROR">错误</option><option value="WARNING">警告</option><option value="INFO">信息</option></select><input value={filters.category} onChange={(event) => update("category", event.target.value)} placeholder="分类前缀" /></div>{logs.isLoading ? <Loading /> : logs.error ? <ErrorState error={logs.error} /> : !logs.data?.items.length ? <Empty>暂无运行日志</Empty> : <section className="log-view">{logs.data.items.map((item, index) => <article key={`${item.timestamp}-${index}`}><time>{new Date(item.timestamp).toLocaleString("zh-CN")}</time><Status value={item.level.toLowerCase()} label={item.level} /><code>{item.category}</code><p>{item.message}</p></article>)}</section>}</>;
}

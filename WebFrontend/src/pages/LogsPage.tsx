import { useQuery } from "@tanstack/react-query";
import { api } from "../api";
import { Empty, ErrorState, ImeInput, Loading, PageHeader, Status } from "../components/UI";
import { useFilters } from "../hooks";
import { logLevelLabels } from "../uiLabels";

export function LogsPage() {
  const [filters, update] = useFilters({ level: "", category: "" });
  const query = new URLSearchParams({ ...filters, limit: "200" });
  const logs = useQuery({ queryKey: ["logs", query.toString()], queryFn: () => api<{ items: any[] }>(`/api/v1/logs?${query}`), refetchInterval: () => document.hidden ? false : 5000 });
  return (
    <>
      <PageHeader title="运行日志" />
      <div className="filter-bar">
        <select value={filters.level} onChange={(event) => update("level", event.target.value)}>
          <option value="">全部级别</option>
          <option value="ERROR">错误</option>
          <option value="WARNING">警告</option>
          <option value="INFO">信息</option>
        </select>
        <ImeInput value={filters.category} onChange={(event) => update("category", event.target.value)} placeholder="分类" />
      </div>
      {logs.isLoading ? <Loading /> : logs.error ? <ErrorState error={logs.error} /> : !logs.data?.items.length ? (
        <Empty hint="当前筛选条件下没有记录，放宽级别或清空分类再看看。">暂无日志</Empty>
      ) : (
        <section className="log-view">
          {logs.data.items.map((item, index) => (
            <article key={`${item.timestamp}-${index}`}>
              <time>{new Date(item.timestamp).toLocaleString("zh-CN")}</time>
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

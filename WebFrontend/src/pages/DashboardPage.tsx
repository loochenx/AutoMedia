import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, RefreshCw, Search, Server } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, ErrorState, Loading, PageHeader, Stat, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";

type Dashboard = Record<string, any>;

export function DashboardPage() {
  const navigate = useNavigate();
  const action = useActionFeedback();
  const dashboard = useQuery({
    queryKey: ["dashboard"],
    queryFn: () => api<Dashboard>("/api/v1/dashboard"),
    refetchInterval: 30_000,
  });
  const status = useQuery({
    queryKey: ["system-status"],
    queryFn: () => api<Dashboard>("/api/v1/system/status"),
    refetchInterval: 15_000,
  });
  const jobs = useQuery({
    queryKey: ["job-summary"],
    queryFn: () => api<Dashboard>("/api/v1/jobs/summary"),
    refetchInterval: 15_000,
  });
  if (dashboard.isLoading) return <Loading />;
  if (dashboard.error) return <ErrorState error={dashboard.error} />;
  const data = dashboard.data || {};
  const jobModules = jobs.data?.modules || {};
  const task = Object.values(jobModules).reduce(
    (result: { waitingUser: number; failed: number }, module: any) => ({
      waitingUser: result.waitingUser + Number(module?.waitingUser || 0),
      failed: result.failed + Number(module?.failed || 0),
    }),
    { waitingUser: 0, failed: 0 },
  );
  const connections = data.connections || {};
  const pansou = connections.pansou || {};
  const refresh = pansou.resourceRefresh || {};
  const drives = Array.isArray(connections.drives)
    ? connections.drives
    : Array.isArray(connections.pan115)
      ? connections.pan115
      : [];
  const components = status.data?.components || {};
  const degraded = Object.values(components).filter(
    (item: any) => !item?.ready,
  );
  return (
    <>
      <PageHeader
        eyebrow="OVERVIEW"
        title="首页"
        description="优先处理风险与人工事项，再关注媒体入库趋势。"
        actions={
          <>
            <button onClick={() => navigate("/discover")}>
              <Search size={16} />发现媒体
            </button>
            <button
              className="primary"
              disabled={action.busy}
              onClick={() =>
                void action.run(async () => {
                  const result = await post("/api/v1/library/sync");
                  await Promise.all([
                    dashboard.refetch(),
                    jobs.refetch(),
                    status.refetch(),
                  ]);
                  return result;
                }, "已创建 Emby 同步作业，可在右下角查看进度")
              }
            >
              <RefreshCw size={16} />同步 Emby
            </button>
          </>
        }
      />
      {(degraded.length > 0 ||
        Number(task.waitingUser || 0) > 0 ||
        Number(task.failed || 0) > 0) && (
        <section className="priority-strip">
          <AlertTriangle size={19} />
          <div>
            <strong>需要关注</strong>
            <p>
              {degraded.length} 个内部组件异常 · {task.waitingUser || 0}{" "}
              个任务等待人工 · {task.failed || 0} 个任务失败
            </p>
          </div>
          <button onClick={() => navigate("/jobs")}>前往处理</button>
        </section>
      )}
      <ActionNotice feedback={action.feedback} />
      <section className="stat-grid">
        <Stat label="订阅" value={data.stats?.subscriptions ?? 0} />
        <Stat label="入库任务" value={data.stats?.activeTasks ?? 0} />
        <Stat
          label="等待人工"
          value={task.waitingUser ?? 0}
          tone="warning"
        />
        <Stat label="失败" value={task.failed ?? 0} tone="danger" />
      </section>
      <section className="panel">
        <div className="panel-head">
          <div>
            <p className="eyebrow">PANSOU RESOURCE REFRESH</p>
            <h2>订阅资源刷新</h2>
          </div>
          <Status value={pansou.configured ? "ok" : "warning"} label={pansou.configured ? "已配置" : "未配置"} />
        </div>
        <div className="list">
          <article className="list-row"><div><strong>最近完成</strong><p>{refresh.lastCompletedAt || "暂无刷新记录"}</p></div></article>
          <article className="list-row"><div><strong>等待查询</strong><p>{refresh.queueDepth || 0} 个本地查询作业</p></div><Status value={refresh.rateLimitedUntil ? "warning" : "ok"} label={refresh.rateLimitedUntil ? "限流退避中" : "正常"} /></article>
        </div>
      </section>
      <div className="two-column">
        <section className="panel">
          <div className="panel-head">
            <div>
              <p className="eyebrow">115 ACCOUNTS</p>
              <h2>云盘运行状态</h2>
            </div>
            <Server size={18} />
          </div>
          <div className="list">
            {drives.length ? (
              drives.map((drive: any) => (
                <article className="list-row" key={drive.id || drive.driveId}>
                  <div>
                    <strong>{drive.name || "115 网盘"}</strong>
                    <p>{drive.queueDepth || 0} 个请求排队</p>
                  </div>
                  <Status
                    value={
                      drive.circuitState !== "closed"
                        ? "failed"
                        : !drive.credentialConfigured || drive.credentialValid === false
                          ? "warning"
                          : "ok"
                    }
                    label={
                      drive.circuitState !== "closed"
                        ? "熔断中"
                        : !drive.credentialConfigured
                          ? "未配置凭证"
                          : drive.credentialValid === false
                          ? "凭证失效"
                          : "正常"
                    }
                  />
                </article>
              ))
            ) : (
              <p className="muted">尚未配置 115 网盘</p>
            )}
          </div>
        </section>
        <section className="panel">
          <div className="panel-head">
            <div>
              <p className="eyebrow">INTERNAL SERVICES</p>
              <h2>服务就绪状态</h2>
            </div>
          </div>
          <div className="list">
            {Object.entries(components).map(([name, component]: any) => (
              <article className="list-row" key={name}>
                <div>
                  <strong>{name}</strong>
                  <p>{component.lastError || (component.disabled ? "已停用" : "运行正常")}</p>
                </div>
                <Status
                  value={component.ready ? "ok" : "failed"}
                  label={component.ready ? "就绪" : "异常"}
                />
              </article>
            ))}
          </div>
        </section>
      </div>
    </>
  );
}

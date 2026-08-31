import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, CircleAlert, CircleX, Clapperboard, ListTodo, RefreshCw, Search, Server } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, ErrorState, Loading, PageHeader, Stat, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { dateTimeLabel } from "../uiLabels";

type Dashboard = Record<string, any>;

const componentLabels: Record<string, string> = {
  database: "数据库",
  pipeline: "媒体流程",
  jobWorker: "作业执行器",
  scheduler: "定时计划",
  redirect: "重定向服务",
  redirectSupervisor: "重定向服务",
  job: "作业执行器",
};

export function DashboardPage() {
  const navigate = useNavigate();
  const action = useActionFeedback();
  const dashboard = useQuery({
    queryKey: ["dashboard"],
    queryFn: () => api<Dashboard>("/api/v1/dashboard"),
    refetchInterval: () => document.hidden ? false : 30_000,
  });
  const status = useQuery({
    queryKey: ["system-status"],
    queryFn: () => api<Dashboard>("/api/v1/system/status"),
    refetchInterval: () => document.hidden ? false : 15_000,
  });
  const jobs = useQuery({
    queryKey: ["job-summary"],
    queryFn: () => api<Dashboard>("/api/v1/jobs/summary"),
    refetchInterval: () => document.hidden ? false : 15_000,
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
  const pan115Drives = drives.filter((drive: any) => !drive.kind || drive.kind === "pan115");
  const invalidDriveCount = pan115Drives.filter((drive: any) => drive.credentialValid === false).length;
  const circuitDriveCount = pan115Drives.filter((drive: any) => drive.circuitState && drive.circuitState !== "closed").length;
  const missingDriveCount = pan115Drives.filter((drive: any) => !drive.credentialConfigured).length;
  const components = status.data?.components || {};
  const degraded = Object.values(components).filter(
    (item: any) => !item?.ready,
  );
  const priorityItems = [
    invalidDriveCount ? `${invalidDriveCount} 个 115 Cookie 失效` : "",
    circuitDriveCount ? `${circuitDriveCount} 个 115 请求暂停` : "",
    missingDriveCount ? `${missingDriveCount} 个 115 未配置 Cookie` : "",
    degraded.length ? `${degraded.length} 个内部组件异常` : "",
    task.waitingUser ? `${task.waitingUser} 个任务等待人工` : "",
    task.failed ? `${task.failed} 个任务失败` : "",
  ].filter(Boolean);
  const hasCredentialIssue = invalidDriveCount > 0 || missingDriveCount > 0;
  return (
    <>
      <PageHeader
        title="首页"
        actions={
          <>
            <button onClick={() => navigate("/subscriptions")}>
              <Search size={16} />发现媒体
            </button>
            <button
              className="primary"
              disabled={action.busy}
              onClick={() =>
                void action.run(async () => {
                  // 同步 Emby 在首页、配置中心、计划与维护三处都能进；三处发的
                  // 是同一条 operations 路径，名字也从同一张表来。
                  const result = await post("/api/v1/operations/emby.sync/run");
                  await Promise.all([
                    dashboard.refetch(),
                    jobs.refetch(),
                    status.refetch(),
                  ]);
                  return result;
                }, "同步已开始")
              }
            >
              <RefreshCw size={16} />同步 Emby
            </button>
          </>
        }
      />
      {priorityItems.length > 0 && (
        <section className="priority-strip">
          <AlertTriangle size={19} />
          <div>
            <strong>需处理</strong>
            <p>{priorityItems.join(" · ")}</p>
          </div>
          <button onClick={() => navigate(hasCredentialIssue ? "/config?section=services&tab=115" : "/jobs")}>
            {hasCredentialIssue ? "更新 Cookie" : "前往处理"}
          </button>
        </section>
      )}
      <ActionNotice feedback={action.feedback} />
      <section className="stat-grid">
        <Stat label="订阅" value={data.stats?.subscriptions ?? 0} icon={<Clapperboard size={16} />} />
        <Stat label="入库任务" value={data.stats?.activeTasks ?? 0} icon={<ListTodo size={16} />} />
        <Stat
          label="等待人工"
          value={task.waitingUser ?? 0}
          tone="warning"
          icon={<CircleAlert size={16} />}
        />
        <Stat label="失败" value={task.failed ?? 0} tone="danger" icon={<CircleX size={16} />} />
      </section>
      <section className="panel">
        <div className="panel-head">
          <div>
            <h2>资源刷新</h2>
          </div>
          <Status value={pansou.configured ? "ok" : "warning"} label={pansou.configured ? "已配置" : "未配置"} />
        </div>
        <div className="list">
          <article className="list-row"><div><strong>最近刷新</strong><p>{refresh.lastCompletedAt ? dateTimeLabel(refresh.lastCompletedAt) : "暂无记录"}</p></div></article>
          <article className="list-row"><div><strong>队列</strong><p>{refresh.queueDepth || 0}</p></div><Status value={refresh.rateLimitedUntil ? "warning" : "ok"} label={refresh.rateLimitedUntil ? "限流中" : "正常"} /></article>
        </div>
      </section>
      <div className="two-column">
        <section className="panel">
          <div className="panel-head">
            <div>
              <h2>115 网盘</h2>
            </div>
            <Server size={18} />
          </div>
          <div className="list">
            {pan115Drives.length ? (
              pan115Drives.map((drive: any) => (
                <article className="list-row" key={drive.id || drive.driveId}>
                  <div>
                    <strong>{drive.name || "115 网盘"}</strong>
                    <p>队列 {drive.queueDepth || 0}</p>
                  </div>
                  <Status
                    value={
                      drive.credentialValid === false
                        ? "failed"
                        : drive.circuitState !== "closed"
                          ? "failed"
                          : !drive.credentialConfigured
                            ? "warning"
                            : "ok"
                    }
                    label={
                      drive.credentialValid === false
                        ? "凭证失效"
                        : drive.circuitState !== "closed"
                          ? "熔断中"
                          : !drive.credentialConfigured
                            ? "未配置 Cookie"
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
              <h2>服务状态</h2>
            </div>
          </div>
          <div className="list">
            {Object.entries(components).map(([name, component]: any) => (
                <article className="list-row" key={name}>
                  <div>
                    <strong>{componentLabels[name] || "内部组件"}</strong>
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

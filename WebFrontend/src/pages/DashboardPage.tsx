import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, CalendarClock, Clapperboard, ListTodo, PackageCheck, RefreshCw, Server } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, ErrorState, Loading, PageHeader, Stat, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";
import type {
  DashboardDrive, DashboardResponse, JobSummaryResponse, SystemStatus,
} from "../types";
import { countdownLabel, dateTimeLabel, operationName } from "../uiLabels";

const componentLabels: Record<string, string> = {
  database: "数据库",
  pipeline: "媒体流程",
  jobWorker: "作业执行器",
  scheduler: "定时计划",
  redirect: "重定向服务",
  redirectSupervisor: "重定向服务",
  telegram: "Telegram",
  job: "作业执行器",
};

export function DashboardPage() {
  const navigate = useNavigate();
  const action = useActionFeedback();
  const dashboard = useQuery({
    queryKey: ["dashboard"],
    queryFn: () => api<DashboardResponse>("/api/v1/dashboard"),
    refetchInterval: () => document.hidden ? false : 30_000,
  });
  const status = useQuery({
    queryKey: ["system-status"],
    queryFn: () => api<SystemStatus>("/api/v1/system/status"),
    refetchInterval: () => document.hidden ? false : 15_000,
  });
  const jobs = useQuery({
    queryKey: ["job-summary"],
    queryFn: () => api<JobSummaryResponse>("/api/v1/jobs/summary"),
    refetchInterval: () => document.hidden ? false : 15_000,
  });
  if (dashboard.isLoading) return <Loading />;
  if (dashboard.error) return <ErrorState error={dashboard.error} />;
  const data: DashboardResponse = dashboard.data || {};
  const jobModules = jobs.data?.modules || {};
  const task = Object.values(jobModules).reduce<{ waitingUser: number; failed: number }>(
    (result, module) => ({
      waitingUser: result.waitingUser + Number(module?.waitingUser || 0),
      failed: result.failed + Number(module?.failed || 0),
    }),
    { waitingUser: 0, failed: 0 },
  );
  const connections = data.connections || {};
  const pansou = connections.pansou || {};
  const refresh = pansou.resourceRefresh || {};
  const drives: DashboardDrive[] = connections.drives || connections.pan115 || [];
  const pan115Drives = drives.filter((drive) => !drive.kind || drive.kind === "pan115");
  const components = status.data?.components || {};
  const degraded = Object.values(components).filter((item) => !item?.ready);
  // 115 的凭证与熔断由全站告警条说，它挂在每一页的顶上；首页再数一遍，就成了
  // 同一件事在同一屏里说两遍，还各给一个按钮。这条只留「要人去处理」的部分：
  // 任务归任务中心，内部组件异常的明细就在本页下面的「服务状态」里。
  const priorityItems = [
    task.waitingUser ? `${task.waitingUser} 个任务等待人工` : "",
    task.failed ? `${task.failed} 个任务失败` : "",
    degraded.length ? `${degraded.length} 个内部组件异常` : "",
  ].filter(Boolean);
  const hasTaskIssue = Boolean(task.waitingUser || task.failed);
  const imported = Number(data.stats?.importedRecently || 0);
  const previous = Number(data.stats?.importedPreviously || 0);
  const trend = imported === previous ? "" : imported > previous
    ? `，多 ${imported - previous}`
    : `，少 ${previous - imported}`;
  const resources = data.resources || {};
  const checkable = Math.max(Number(resources.resourceCount || 0)
    - Number(resources.notCheckableCount || 0), 0);
  return (
    <>
      <PageHeader
        title="首页"
        actions={[
          // 「发现媒体」原来摆在这儿，点了就是跳到订阅页——侧边栏第一项就是
          // 订阅，页头再放一个入口只是把同一条路走两遍。
          {
            key: "emby-sync",
            label: "同步 Emby",
            icon: <RefreshCw size={16} />,
            primary: true,
            disabled: action.busy,
            onSelect: () => void action.run(async () => {
              // 同步 Emby 在首页、配置中心、计划与维护三处都能进；三处发的
              // 是同一条 operations 路径，名字也从同一张表来。
              const result = await post("/api/v1/operations/emby.sync/run");
              await Promise.all([
                dashboard.refetch(),
                jobs.refetch(),
                status.refetch(),
              ]);
              return result;
            }, "同步已开始"),
          },
        ]}
      />
      {priorityItems.length > 0 && (
        <section className="priority-strip">
          <AlertTriangle size={19} />
          <div>
            <strong>需处理</strong>
            <p>{priorityItems.join(" · ")}</p>
          </div>
          {hasTaskIssue && (
            <button onClick={() => navigate("/jobs")}>前往任务中心</button>
          )}
        </section>
      )}
      <ActionNotice feedback={action.feedback} />
      {/* 「等待人工」「失败」两块原来也在这一排。它们不为零的时候，上面那条
          需处理已经把同样的数字说了一遍并给了去处；为零的时候，两个大大的
          0 占掉半排位置，谁也不会去看。留下的四块换成会动的数字。 */}
      <section className="stat-grid">
        <Stat label="订阅" value={data.stats?.subscriptions ?? 0} icon={<Clapperboard size={16} />} />
        <Stat label="入库任务" value={data.stats?.activeTasks ?? 0} icon={<ListTodo size={16} />} />
        <Stat
          label="近 7 天入库"
          value={imported}
          hint={`上一个 7 天 ${previous}${trend}`}
          icon={<PackageCheck size={16} />}
        />
        <Stat
          label="下次计划"
          value={countdownLabel(data.nextRun?.at)}
          hint={data.nextRun ? operationName(data.nextRun.id) : "没有启用中的定时计划"}
          icon={<CalendarClock size={16} />}
        />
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
          {/* 分母去掉「不适用」那一批：不能检测的资源算进可用率只会把它稀释成噪声。 */}
          <article className="list-row">
            <div>
              <strong>可用资源</strong>
              <p>
                {checkable ? `${resources.availableCount || 0} / ${checkable} 条` : "暂无资源"}
                {resources.uncheckedCount ? ` · ${resources.uncheckedCount} 条待检测` : ""}
              </p>
            </div>
          </article>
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
                <article className="list-row" key={drive.id}>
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
          {/* 五行「运行正常」不是信息。全好的时候一行说完，坏了才把坏的那几个
              摊开——要看的从来是异常的那一个，不是正常的那四个。 */}
          <div className="list">
            {degraded.length === 0 ? (
              <article className="list-row">
                <div>
                  <strong>内部服务</strong>
                  <p>{Object.keys(components).length} 个组件全部就绪</p>
                </div>
                <Status value="ok" label="正常" />
              </article>
            ) : (
              <>
                {Object.entries(components)
                  .filter(([, component]) => !component?.ready)
                  .map(([name, component]) => (
                    <article className="list-row" key={name}>
                      <div>
                        <strong>{componentLabels[name] || "内部组件"}</strong>
                        <p>{component.lastError || (component.disabled ? "已停用" : "未就绪")}</p>
                      </div>
                      <Status value="failed" label="异常" />
                    </article>
                  ))}
                <p className="muted">
                  其余 {Object.keys(components).length - degraded.length} 个组件正常
                </p>
              </>
            )}
          </div>
        </section>
      </div>
    </>
  );
}

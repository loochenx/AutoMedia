import { useQuery, useQueryClient } from "@tanstack/react-query";
import { FileText, ListX, Pause, RefreshCw, Trash2, Wand2 } from "lucide-react";
import { useState } from "react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { StrmOrphanDrawer } from "../components/StrmOrphanDrawer";
import { ActionNotice, Empty, ErrorState, Loading, MoreMenu, PageHeader, Status, useConfirm } from "../components/UI";
import { stateLabel } from "../contexts/JobTrackerContext";
import { useActionFeedback } from "../hooks";
import type { CursorPage, JobSummary } from "../types";
import { pipelineStageLabel, sourceLabel } from "../uiLabels";
import { jobDetailUrl, subscriptionUrl } from "./jobParts";

const functions = [
  ["search", "检索"],
  ["transfer", "转存"],
  ["organize", "整理"],
  ["strm", "STRM"],
  ["emby", "Emby 入库"],
  ["sync", "同步与索引"],
  ["system", "系统作业"],
] as const;

// 进度条的含义是「这件事正在往前走」。终态作业的条停在执行中断的位置，
// 排队中的作业根本还没开始——两者画出来都像在跑。只给真正在跑的作业留条，
// 半途失败的作业改说一句话：停在哪里是信息，进度条不是。
function JobProgress({ job }: { job: JobSummary }) {
  const total = job.progress?.total ?? null;
  const current = job.progress?.current ?? 0;
  const unit = job.progress?.unit || "";
  const partial = total != null && total > 0 && current > 0 && current < total;
  if (job.state === "running") {
    return (
      <div className="progress-row">
        <progress max={100} value={total != null && total > 0 ? job.progress?.percent ?? undefined : undefined} />
        <span>{total != null && total > 0 ? `${current}/${total} ${unit}` : "处理中"}</span>
      </div>
    );
  }
  // 等待资源停在第 2 阶段是因为它压根没开始，不是因为它走到了那里。
  // 「已处理 2/11 阶段」在这里只是一个会被读成进度的常数。
  if (!partial || job.state === "waiting_resource") return null;
  const stopped = job.state === "cancelled" ? "取消前完成" : job.state === "failed" ? "中断于" : "已处理";
  return <p className="job-progress-note">{stopped} {current}/{total} {unit}</p>;
}

export function JobsPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const legacyModule = params.get("module");
  const legacyFunction = legacyModule === "resources" || legacyModule === "media"
    ? "search"
    : legacyModule === "sync" || legacyModule === "system"
      ? legacyModule
      : null;
  const active = params.get("function")
    || legacyFunction
    || localStorage.getItem("mediaauto.jobs.function")
    || "search";
  // Job detail used to open in a drawer over this page. Keep the old query
  // parameters working for bookmarks and the task tracker's older links.
  const legacyJobId = params.get("job") || params.get("task");
  const queryClient = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [orphansOpen, setOrphansOpen] = useState(false);
  // 库级维护动作留在任务中心：它们排的是作业，结果也只在这里看得到。
  const maintain = (path: string, message: string, body?: unknown) =>
    void action.run(() => post<any>(path, body), message);
  const summary = useQuery({
    queryKey: ["job-summary"],
    queryFn: () => api<any>("/api/v1/jobs/summary"),
    refetchInterval: () => document.hidden ? false : 3000,
  });
  const list = useQuery({
    queryKey: ["jobs", active],
    queryFn: () =>
      api<CursorPage<JobSummary>>(`/api/v1/jobs?function=${encodeURIComponent(active)}&limit=100`),
    refetchInterval: () => document.hidden ? false : 3000,
  });
  const selectFunction = (functionName: string) => {
    localStorage.setItem("mediaauto.jobs.function", functionName);
    setParams({ function: functionName });
  };
  const clearCompleted = () => void action.run(async () => {
      const result = await post<{
      deletedJobs: number;
      hiddenMediaTasks: number;
      clearedAt: string;
    }>("/api/v1/jobs/clear-completed");
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["jobs"], refetchType: "all" }),
      queryClient.invalidateQueries({ queryKey: ["job-summary"], refetchType: "all" }),
      queryClient.invalidateQueries({ queryKey: ["job"], refetchType: "all" }),
      queryClient.invalidateQueries({ queryKey: ["dashboard"], refetchType: "all" }),
    ]);
    return result;
  }, (result) => {
    const total = result.deletedJobs + result.hiddenMediaTasks;
    return total
      ? `已清理 ${total} 个已完成任务，媒体历史已保留`
      : "暂无已完成任务";
  });
  // 失败记录没有任何自动清理途径：prune 只删成功与取消，「清空已完成」也绕开
  // 失败。原因修好之后，页面上最显眼的仍然是几个月前的尸体。
  const clearFailed = () => {
    void action.run(async () => {
      const result = await post<{ deletedJobs: number }>("/api/v1/jobs/clear-failed");
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["jobs"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["job-summary"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["dashboard"], refetchType: "all" }),
      ]);
      return result;
    }, (result) => `已删除 ${result.deletedJobs} 条失败记录`);
  };
  const act = async (path: string) => {
    return action.run(async () => {
      const result = await post(path);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["jobs"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["job"], refetchType: "all" }),
        queryClient.invalidateQueries({ queryKey: ["job-summary"], refetchType: "all" }),
      ]);
      return result;
    }, path.endsWith("/cancel") ? "已请求安全取消" : "已从当前失败阶段重新进入队列");
  };

  if (legacyJobId) return <Navigate replace to={jobDetailUrl(legacyJobId)} />;

  return (
    <>
      <PageHeader
        title="任务中心"
        actions={
          <>
            <button disabled={action.busy} onClick={clearCompleted}>
              <Trash2 size={16} />清空已完成
            </button>
            <button
              disabled={action.busy || !summary.data?.clearableFailedCount}
              onClick={() => confirmation.ask({
                title: "清除失败记录",
                message: `将永久删除 ${summary.data?.clearableFailedCount || 0} 条失败的作业记录，删除后无法再重试它们。媒体任务不受影响。`,
                confirmLabel: "确认删除",
                onConfirm: clearFailed,
              })}
            >
              <Trash2 size={16} />清除失败记录
            </button>
            <MoreMenu
              label="维护"
              items={[
                {
                  key: "strm-rebuild",
                  label: "重建 STRM",
                  icon: <RefreshCw size={16} />,
                  disabled: action.busy,
                  onSelect: () => maintain(
                    "/api/v1/system/strm/rebuild", "已开始重建 STRM 文件",
                  ),
                },
                {
                  key: "strm-generate",
                  label: "全量生成 STRM（预览）",
                  icon: <Wand2 size={16} />,
                  disabled: action.busy,
                  onSelect: () => maintain(
                    "/api/v1/system/strm/generate", "已开始比对 115 媒体目录",
                    { mode: "preview" },
                  ),
                },
                {
                  key: "strm-generate-apply",
                  label: "全量生成 STRM（写入）",
                  icon: <Wand2 size={16} />,
                  disabled: action.busy,
                  onSelect: () => {
                    // 写入只补齐缺失、修正本服务自己写过的文件；接管别的工具
                    // 写入的 STRM 是另一回事，界面上不给这个入口。
                    confirmation.ask({
                      title: "全量生成 STRM",
                      message: "将按 115 媒体目录补齐缺失的 STRM 并修正地址过期的。其它工具写入的文件不会被改动。",
                      confirmLabel: "开始生成",
                      danger: false,
                      onConfirm: () => maintain(
                        "/api/v1/system/strm/generate", "已开始生成 STRM",
                        { mode: "apply" },
                      ),
                    });
                  },
                },
                {
                  key: "strm-orphans",
                  label: "STRM 孤儿清单",
                  icon: <ListX size={16} />,
                  onSelect: () => setOrphansOpen(true),
                },
                {
                  key: "metadata-rebuild",
                  label: "重建元数据",
                  icon: <FileText size={16} />,
                  disabled: action.busy,
                  onSelect: () => maintain(
                    "/api/v1/system/metadata/rebuild", "已开始重建媒体元数据",
                  ),
                },
                {
                  key: "metadata-force",
                  label: "强制重刮元数据",
                  icon: <FileText size={16} />,
                  disabled: action.busy,
                  onSelect: () => {
                    confirmation.ask({
                      title: "强制重刮元数据",
                      message: "将覆盖所有媒体目录已有的 NFO 与海报。",
                      confirmLabel: "覆盖重刮",
                      onConfirm: () => maintain(
                        "/api/v1/system/metadata/rebuild", "已开始强制重刮元数据",
                        { force: true },
                      ),
                    });
                  },
                },
              ]}
            />
          </>
        }
      />
      {orphansOpen && <StrmOrphanDrawer onClose={() => setOrphansOpen(false)} />}
      <div className="module-tabs">
        {functions.map(([functionName, label]) => {
          const counts = summary.data?.functions?.[functionName] || {};
          return (
            <button
              key={functionName}
              className={active === functionName ? "active" : ""}
              onClick={() => selectFunction(functionName)}
            >
              <span>{label}</span>
              <small>
                {counts.running || 0} 运行 · {counts.waitingUser || 0} 人工 ·{" "}
                {counts.failed || 0} 失败
              </small>
            </button>
          );
        })}
      </div>
      <div className="queue-summary" aria-label="队列状态">
        {([['system', '系统与人工'], ['resources', '资源检索'], ['sync', '同步与索引']] as const).map(([lane, label]) => {
          const queue = summary.data?.queue?.[lane] || {};
          return (
            <div className="queue-summary-item" key={lane}>
              <span>{label}</span>
              <strong>{queue.running || 0} 运行 · {queue.queued || 0} 排队</strong>
              {queue.oldestWaitSeconds > 0 && <small>最长等待 {Math.floor(queue.oldestWaitSeconds / 60)} 分钟</small>}
            </div>
          );
        })}
      </div>
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      {list.isLoading ? <Loading /> : list.error ? <ErrorState error={list.error} /> : !list.data?.items.length ? <Empty hint="切换上方分类可以查看其他任务，定时执行在「自动化」里安排。">当前分类没有任务</Empty> : (
        <section className="job-list">
          {list.data.items.map((job) => (
            <article className="job-card" key={job.id}>
              <button className="job-card-main" onClick={() => navigate(jobDetailUrl(job.id))}>
                <div className="job-title"><Status value={job.state} label={stateLabel(job.state)} /><strong>{job.title}</strong></div>
                {/* 阶段名跟左边的状态徽标重复时就不再说第二遍
                    （「等待资源」的卡片曾经写着「检索 · 等待资源」）。 */}
                <p>{[
                  job.functionLabel || "任务",
                  pipelineStageLabel(job.stage) === stateLabel(job.state) ? "" : pipelineStageLabel(job.stage),
                  sourceLabel(job.source),
                ].filter(Boolean).join(" · ")}</p>
                {/* Surfacing the reason here saves opening every failed job to
                    find out whether it was a timeout, a backoff or a real error.
                    Some failures carry only a code, which still says more than
                    an empty row. */}
                {(job.error?.message || job.error?.code) && (
                  <p className="job-failure">{job.error.message || job.error.code}</p>
                )}
                <JobProgress job={job} />
              </button>
              <div className="job-actions">
                {job.canRetry && <button disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/retry`)}><RefreshCw size={15} />重试</button>}
                {job.canCancel && <button disabled={action.busy} onClick={() => void act(`/api/v1/jobs/${encodeURIComponent(job.id)}/cancel`)}><Pause size={15} />取消</button>}
                {job.module === "media" && job.subscriptionId && <button onClick={() => navigate(subscriptionUrl(job))}>查看订阅</button>}
              </div>
            </article>
          ))}
        </section>
      )}
    </>
  );
}

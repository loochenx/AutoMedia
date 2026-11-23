import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading, Status } from "../components/UI";
import { markFormSaved, useActionFeedback } from "../hooks";
import type { JobState, JobSummary } from "../types";
import { fileSizeLabel, packRowStatusLabel } from "../uiLabels";

type PackRow = {
  taskId: string;
  season: number;
  episode: number;
  title?: string | null;
  status: string;
  fileId?: string | null;
  fileName?: string | null;
  path?: string | null;
  size: number;
  note?: string | null;
  selected: boolean;
  options: { fileId: string; name: string; size: number; path: string }[];
};

type Choice = { fileId: string; checked: boolean };

export type Resumable = {
  jobId: string;
  state: string;
  remainingCount: number;
  url: string;
};

/** 补集扫描预览，见 job_center/center.py 的 _share_cherry_pick() 写入的 preview。 */
type PackPreview = {
  url: string;
  subscriptionId: string;
  rows: PackRow[];
  wantedCount: number;
  matchedCount: number;
  seasonUnknownCount: number;
  fileCount: number;
  directoriesVisited: number;
  truncated: string | null;
  truncatedNote?: string | null;
};

/** 补集扫描作业的查询结果，见 job_center/read_model.py 的 pack_scan()。 */
type PackScanResult = {
  state: JobState;
  progress: JobSummary["progress"];
  detail: string | null;
  error: JobSummary["error"];
  preview: PackPreview | null;
};

export function episodeCode(season: number, episode: number) {
  return `S${String(season).padStart(2, "0")}E${String(episode).padStart(2, "0")}`;
}

/**
 * 一集有多个候选文件时，路径里共有的那一段区分不了任何东西。去掉全部候选共有的
 * 目录前缀，剩下的正好是它们的差别——通常就是文件名，同名不同目录时会带上目录。
 */
export function optionLabels(options: PackRow["options"]): string[] {
  const parts = options.map((option) => (option.path || option.name || "").split("/"));
  const first = parts[0] || [];
  let shared = 0;
  while (shared < first.length - 1 && parts.every((value) => value[shared] === first[shared])) {
    shared += 1;
  }
  return parts.map((value) => value.slice(shared).join("/"));
}

// 要核对的是文件名——省略号从尾巴上砍，砍掉的正好是版本号那一段，留下的是各行
// 都一样的目录前缀。改成主显文件名，完整路径挂在 title 上备查。
function fileLabel(row: PackRow): string {
  return row.fileName || row.path?.split("/").pop() || "—";
}

// 服务端没挑出默认文件时退到第一个候选，否则这一行勾上了也提交不了。
function defaultFileId(row: PackRow): string {
  return row.fileId || row.options[0]?.fileId || "";
}

/**
 * 手动补集：贴一个分享链接，把它读成「哪一集对应哪个文件」，人工确认后再转存。
 *
 * 三屏：填链接 → 等扫描 → 核对表格。扫描只读不写，确认之前 115 上什么都不会变，
 * 所以中途关掉对话框没有任何后果。
 *
 * 作业号存在地址里而不是组件里。扫描是分钟级的 115 目录读取，还占着账号的速率
 * 预算；它以前活在 useState 里，弹窗一关就没了，而任务中心并不渲染这张核对表，
 * 于是那次扫描只能重来一遍。放进 `?scan=` 之后，关窗口、刷新、后退都能接回去。
 */
export function PackFillDialog({
  subscriptionId,
  scanId,
  onClose,
  onDone,
  onRestart,
}: {
  subscriptionId: string;
  scanId?: string;
  onClose: () => void;
  onDone: () => Promise<void>;
  /**
   * 「换个链接」在批量补集里是死路：它落回「贴一个分享链接」那一屏，而那是另
   * 一个功能的入口。宿主给了出口就用它的，没给就还是原来的行为——订阅详情页
   * 那条路径一个字都不用改。
   */
  onRestart?: { label: string; run: () => void };
}) {
  const [params, setParams] = useSearchParams();
  const client = useQueryClient();
  const jobId = scanId || params.get("scan") || "";
  const [url, setUrl] = useState("");
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const action = useActionFeedback();

  const setScan = (next: string | null) => setParams((current) => {
    const value = new URLSearchParams(current);
    if (next) value.set("scan", next);
    else value.delete("scan");
    return value;
  }, { replace: true });

  const scan = useQuery({
    queryKey: ["pack-scan", subscriptionId, jobId],
    queryFn: () => api<PackScanResult>(
      `/api/v1/subscriptions/${subscriptionId}/pack/scan/${encodeURIComponent(jobId || "")}`,
    ),
    enabled: Boolean(jobId),
    // 一次 115 目录读取要一秒，一个分享扫完通常在分钟级；两秒一问既跟得上进度，
    // 也不会把速率预算浪费在轮询上。
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      return state && ["succeeded", "failed", "cancelled"].includes(state) ? false : 2000;
    },
  });

  const preview = scan.data?.preview;
  const rows = useMemo(() => preview?.rows || [], [preview?.rows]);
  const backLabel = onRestart?.label || "换个链接";
  const restart = () => {
    if (onRestart) return onRestart.run();
    setScan(null);
    setChoices({});
  };

  // 上一次扫描剩下的东西。扫描是分钟级的 115 目录读取，走开一次就再也回不去
  // 才是原来的样子——作业还在，只是没有门。
  const resumable = useQuery({
    queryKey: ["pack-resume", subscriptionId],
    queryFn: () => api<{ scan: Resumable | null }>(
      `/api/v1/subscriptions/${subscriptionId}/pack/scan`,
    ),
    enabled: !jobId,
  });
  const previous = resumable.data?.scan;

  useEffect(() => {
    if (!rows.length) return;
    setChoices((current) => {
      if (Object.keys(current).length) return current;
      return Object.fromEntries(rows.map((row) => [
        row.taskId,
        { fileId: defaultFileId(row), checked: row.selected },
      ]));
    });
  }, [rows]);

  const selected = rows.filter((row) => choices[row.taskId]?.checked && choices[row.taskId]?.fileId);
  const pickableRows = rows.filter((row) => row.options.length > 0);
  const setAll = (checked: boolean) => setChoices((current) => Object.fromEntries(rows.map((row) => [
    row.taskId,
    {
      fileId: current[row.taskId]?.fileId || defaultFileId(row),
      checked: checked && row.options.length > 0,
    },
  ])));

  if (!jobId) {
    return (
      <section className="pack-panel">
        {previous && (
          <>
            <p className="form-hint">
              {previous.state === "succeeded"
                ? `上次扫描还有 ${previous.remainingCount} 集没挑，不用再读一遍目录。`
                : "上次的扫描还在读目录，读完就能挑。"}
            </p>
            <div className="button-row">
              <button type="button" onClick={() => setScan(previous.jobId)}>接着挑</button>
            </div>
          </>
        )}
        <label className="field-group">
          <span>分享链接</span>
          <input
            id="pack-url"
            value={url}
            disabled={action.busy}
            placeholder="https://115.com/s/xxxxx?password=1234"
            onChange={(event) => setUrl(event.target.value)}
          />
        </label>
        {/* 访问码本来就能从链接里解出来（password / pwd / code / receive_code / p
            五个参数和 #password= 片段都认），但没人说过，于是看着像得先手工拆开。 */}
        <p className="form-hint">
          粘贴完整链接及访问码。预览仅匹配待补集，确认前不转存、不写入资源库。
        </p>
        <div className="pack-foot">
          <button
            className="primary"
            disabled={action.busy || !url.trim()}
            onClick={event => {
              const button = event.currentTarget;
              void action.run(async () => {
                const result = await post<{ jobId: string }>(
                  `/api/v1/subscriptions/${subscriptionId}/pack/scan`,
                  { url: url.trim() },
                );
                if (button.isConnected) {
                  markFormSaved(button);
                  setScan(result.jobId);
                }
                return result;
              });
            }}
          >
            开始扫描
          </button>
        </div>
        <ActionNotice feedback={action.feedback} />
      </section>
    );
  }

  if (scan.isLoading) return <Loading>正在读取这次扫描的进度</Loading>;
  // 地址里的作业号可能已经过期或对不上这条订阅，那时接口回 404。这一屏以前是
  // 死路：既然扫描号现在能从地址带进来，它就必须留一个出口。
  if (scan.error) {
    return (
      <section className="pack-panel">
        <ErrorState error={scan.error} />
        <div className="pack-foot">
          <button onClick={restart}>{backLabel}</button>
        </div>
      </section>
    );
  }
  const state = scan.data?.state;
  if (state === "failed" || state === "cancelled") {
    return (
      <section className="pack-panel">
        <Empty hint={state === "cancelled" ? "换个链接可以重新扫一次。" : scan.data?.error?.message || "扫描没有完成"}>
          {state === "cancelled" ? "扫描已取消" : "这个分享没有读出来"}
        </Empty>
        <div className="pack-foot">
          <button onClick={restart}>{backLabel}</button>
        </div>
      </section>
    );
  }
  if (!preview) {
    return (
      <section className="pack-panel">
        <Loading>{scan.data?.detail || "正在读取分享目录"}</Loading>
        <p className="form-hint">
          扫描在后台跑，关掉这个窗口不会打断它；下次打开「手动补集」还是这一次的进度。
        </p>
        <div className="pack-foot">
          <button
            disabled={action.busy}
            onClick={() => void action.run(async () => {
              const result = await post(`/api/v1/jobs/${encodeURIComponent(jobId)}/cancel`);
              await scan.refetch();
              return result;
            })}
          >
            取消扫描
          </button>
        </div>
        <ActionNotice feedback={action.feedback} />
      </section>
    );
  }

  return (
    <section className="pack-panel">
      <p className="muted">
        {preview.wantedCount} 个缺集，对上了 {preview.matchedCount} 集
        {preview.seasonUnknownCount ? `，另有 ${preview.seasonUnknownCount} 集季号不明` : ""}
      </p>
      {preview.truncatedNote && <p className="pack-warn">{preview.truncatedNote}</p>}
      {/* 一个整包分享常常一次对上十几集，一集一集点过去太笨——照搬孤儿清单那对按钮。 */}
      <div className="button-row">
        <button
          type="button"
          disabled={action.busy || selected.length === pickableRows.length}
          onClick={() => setAll(true)}
        >
          全选可选的 {pickableRows.length} 集
        </button>
        <button type="button" disabled={action.busy || !selected.length} onClick={() => setAll(false)}>
          取消选择
        </button>
      </div>
      <div className="pack-rows">
        {rows.map((row) => {
          const choice = choices[row.taskId];
          const pickable = row.options.length > 0;
          const labels = row.options.length > 1 ? optionLabels(row.options) : [];
          return (
            <div className={`pack-row${choice?.checked ? " is-picked" : ""}`} key={row.taskId}>
              <label className="pack-pick">
                <input
                  type="checkbox"
                  checked={Boolean(choice?.checked)}
                  disabled={action.busy || !pickable}
                  aria-label={`选中 ${episodeCode(row.season, row.episode)}`}
                  onChange={(event) => setChoices((current) => ({
                    ...current,
                    [row.taskId]: {
                      fileId: current[row.taskId]?.fileId || defaultFileId(row),
                      checked: event.target.checked,
                    },
                  }))}
                />
                <strong>{episodeCode(row.season, row.episode)}</strong>
              </label>
              <div className="pack-file">
                {row.title && <span className="muted">{row.title}</span>}
                {row.options.length > 1 ? (
                  <select
                    disabled={action.busy}
                    value={choice?.fileId || defaultFileId(row)}
                    aria-label={`${episodeCode(row.season, row.episode)} 的版本`}
                    onChange={(event) => setChoices((current) => ({
                      ...current,
                      [row.taskId]: {
                        fileId: event.target.value,
                        checked: current[row.taskId]?.checked ?? row.selected,
                      },
                    }))}
                  >
                    {/* 大小放最前面：下拉在手机上装不下整行，被省略号吃掉的应该是最
                        不重要的那一头，而挑版本时先看的就是这个数。 */}
                    {row.options.map((option, index) => (
                      <option key={option.fileId} value={option.fileId} title={option.path}>
                        {fileSizeLabel(option.size)} · {labels[index]}
                      </option>
                    ))}
                  </select>
                ) : (
                  <span className="pack-path" title={row.path || undefined}>{fileLabel(row)}</span>
                )}
                {row.note && <span className="muted">{row.note}</span>}
              </div>
              <div className="pack-meta">
                {/* 十行里九行都写「已对上」，那个徽章就不再是信息了。只标出例外。 */}
                {row.status !== "matched"
                  && <Status value={row.status} label={packRowStatusLabel(row.status)} />}
                <span className="muted">{fileSizeLabel(row.size)}</span>
              </div>
            </div>
          );
        })}
      </div>
      <div className="pack-foot">
        <button disabled={action.busy} onClick={restart}>{backLabel}</button>
        <button
          className="primary"
          disabled={action.busy || !selected.length}
          onClick={event => {
            const button = event.currentTarget;
            void action.run(async () => {
              const result = await post<{ episodeCount: number }>(
                `/api/v1/subscriptions/${subscriptionId}/pack/commit`,
                {
                  url: preview.url,
                  selections: selected.map((row) => ({
                    taskId: row.taskId,
                    fileId: choices[row.taskId].fileId,
                    fileName: (
                      row.options.find((option) => option.fileId === choices[row.taskId].fileId)?.name
                      || row.fileName
                    ),
                  })),
                },
              );
              if (button.isConnected) markFormSaved(button);
              void client.invalidateQueries({ queryKey: ["pack-scan", subscriptionId], refetchType: "none" });
              await onDone();
              if (button.isConnected) {
                if (!scanId) onClose();
                else {
                  const updated = await scan.refetch();
                  if (button.isConnected && updated.isSuccess && !updated.data?.preview?.rows.some(row => row.options.length)) onClose();
                }
              }
              return result;
            }, scanId ? "已排队转存" : undefined);
          }}
        >
          转存选中的 {selected.length} 集
        </button>
      </div>
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}

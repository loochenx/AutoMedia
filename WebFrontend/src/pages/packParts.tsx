import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";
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

export function episodeCode(season: number, episode: number) {
  return `S${String(season).padStart(2, "0")}E${String(episode).padStart(2, "0")}`;
}

/**
 * 手动补集：贴一个分享链接，把它读成「哪一集对应哪个文件」，人工确认后再转存。
 *
 * 三屏：填链接 → 等扫描 → 核对表格。扫描只读不写，确认之前 115 上什么都不会变，
 * 所以中途关掉对话框没有任何后果。
 */
export function PackFillDialog({
  subscriptionId,
  onClose,
  onDone,
}: {
  subscriptionId: string;
  onClose: () => void;
  onDone: () => Promise<void>;
}) {
  const [url, setUrl] = useState("");
  const [jobId, setJobId] = useState<string | null>(null);
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const action = useActionFeedback();

  const scan = useQuery({
    queryKey: ["pack-scan", subscriptionId, jobId],
    queryFn: () => api<any>(
      `/api/v1/subscriptions/${subscriptionId}/pack/scan/${encodeURIComponent(jobId || "")}`,
    ),
    enabled: Boolean(jobId),
    // 一次 115 目录读取要一秒，一个分享扫完通常在分钟级；两秒一问既跟得上进度，
    // 也不会把速率预算浪费在轮询上。
    refetchInterval: (query) => {
      const state = (query.state.data as any)?.state;
      return state && ["succeeded", "failed", "cancelled"].includes(state) ? false : 2000;
    },
  });

  const preview = scan.data?.preview;
  const rows: PackRow[] = preview?.rows || [];

  useEffect(() => {
    if (!rows.length) return;
    setChoices((current) => {
      if (Object.keys(current).length) return current;
      return Object.fromEntries(rows.map((row) => [
        row.taskId,
        { fileId: row.fileId || "", checked: row.selected },
      ]));
    });
  }, [rows]);

  const selected = rows.filter((row) => choices[row.taskId]?.checked && choices[row.taskId]?.fileId);

  if (!jobId) {
    return (
      <section className="pack-panel">
        <label className="field-group">
          <span>分享链接</span>
          <input
            value={url}
            placeholder="https://115.com/s/..."
            onChange={(event) => setUrl(event.target.value)}
          />
        </label>
        <p className="form-hint">
          只读这个分享里的文件名，对上还在等待资源的集；确认之前不会转存，也不会写进网络资源库。
        </p>
        <div className="pack-foot">
          <button
            className="primary"
            disabled={action.busy || !url.trim()}
            onClick={() => void action.run(async () => {
              const result = await post<{ jobId: string }>(
                `/api/v1/subscriptions/${subscriptionId}/pack/scan`,
                { url: url.trim() },
              );
              setJobId(result.jobId);
              return result;
            })}
          >
            开始扫描
          </button>
        </div>
        <ActionNotice feedback={action.feedback} />
      </section>
    );
  }

  if (scan.isLoading) return <Loading />;
  if (scan.error) return <ErrorState error={scan.error} />;
  if (scan.data?.state === "failed") {
    return (
      <section className="pack-panel">
        <Empty hint={scan.data.error?.message || "扫描没有完成"}>这个分享没有读出来</Empty>
        <div className="pack-foot">
          <button onClick={() => { setJobId(null); setChoices({}); }}>换个链接</button>
        </div>
      </section>
    );
  }
  if (!preview) {
    return (
      <section className="pack-panel">
        <Loading />
        <p className="muted">{scan.data?.detail || "正在读取分享目录"}</p>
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
      <div className="pack-rows">
        {rows.map((row) => {
          const choice = choices[row.taskId];
          const pickable = row.options.length > 0;
          return (
            <div className={`pack-row${choice?.checked ? " is-picked" : ""}`} key={row.taskId}>
              <label className="pack-pick">
                <input
                  type="checkbox"
                  checked={Boolean(choice?.checked)}
                  disabled={!pickable}
                  aria-label={`选中 ${episodeCode(row.season, row.episode)}`}
                  onChange={(event) => setChoices((current) => ({
                    ...current,
                    [row.taskId]: {
                      fileId: current[row.taskId]?.fileId || row.fileId || "",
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
                    value={choice?.fileId || row.fileId || ""}
                    aria-label={`${episodeCode(row.season, row.episode)} 的版本`}
                    onChange={(event) => setChoices((current) => ({
                      ...current,
                      [row.taskId]: {
                        fileId: event.target.value,
                        checked: current[row.taskId]?.checked ?? row.selected,
                      },
                    }))}
                  >
                    {row.options.map((option) => (
                      <option key={option.fileId} value={option.fileId}>
                        {option.path}（{fileSizeLabel(option.size)}）
                      </option>
                    ))}
                  </select>
                ) : (
                  <span className="pack-path">{row.path || "—"}</span>
                )}
                {row.note && <span className="muted">{row.note}</span>}
              </div>
              <div className="pack-meta">
                <Status value={row.status} label={packRowStatusLabel(row.status)} />
                <span className="muted">{fileSizeLabel(row.size)}</span>
              </div>
            </div>
          );
        })}
      </div>
      <div className="pack-foot">
        <button disabled={action.busy} onClick={() => { setJobId(null); setChoices({}); }}>换个链接</button>
        <button
          className="primary"
          disabled={action.busy || !selected.length}
          onClick={() => void (async () => {
            const outcome = await action.run(async () => {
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
              await onDone();
              return result;
            });
            if (outcome) onClose();
          })()}
        >
          转存选中的 {selected.length} 集
        </button>
      </div>
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}

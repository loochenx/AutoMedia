import { useQuery } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { api, post } from "../../api";
import { ActionNotice, Empty, ErrorState, Loading } from "../../components/UI";
import { useActionFeedback } from "../../hooks";
import type { components } from "../../generated/api";
import type { TaskCandidate } from "../../types";
import { fileSizeLabel } from "../../uiLabels";
import { CandidateCard } from "../candidateParts";

export function candidateDialogTitle(episode: string | null) {
  const [season, number] = (episode || "").split("x");
  if (!season || !number) return "选择资源";
  return `为 S${season.padStart(2, "0")}E${number.padStart(2, "0")} 选择资源`;
}

export function filesDialogTitle(episode: string | null) {
  const [season, number] = (episode || "").split("x");
  if (!season || !number) return "指认转存回来的文件";
  return `为 S${season.padStart(2, "0")}E${number.padStart(2, "0")} 指认文件`;
}

export function TransferFilePicker({
  taskId,
  onDone,
  onConfirmed,
  verify = false,
}: {
  taskId: string;
  verify?: boolean;
  onDone: () => Promise<void>;
  onConfirmed: (result?: "adopted" | "replaced") => void;
}) {
  const files = useQuery({
    queryKey: ["transfer-files", taskId, verify],
    queryFn: ({ signal }) => api<components["schemas"]["TransferFilePage"]>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/transfer-files${verify ? "?verify=true" : ""}`,
      { signal },
    ),
    refetchOnWindowFocus: false,
    retry: false,
  });
  const action = useActionFeedback();
  if (files.isLoading) return <Loading />;
  if (files.error) return <ErrorState error={files.error} />;
  const rows = files.data?.files || [];
  const recovery = files.data?.recovery;
  if (verify) {
    const remote = files.data?.remoteCheck;
    return <section>
      <p>{remote?.reason || recovery?.reason || "暂未取得原目录核对结果"}</p>
      {remote && <p>已核对 {remote.directoryCount} 个目录、{remote.fileCount} 个文件。</p>}
      {remote?.matchedFileName && <p>候选文件：{remote.matchedFileName}</p>}
      <p>本次仅核对原目录，不会重新提交转存。</p>
    </section>;
  }
  if (recovery?.status === "adopt_existing") {
    return <section>
      <p>{recovery.reason}</p>
      <button className="primary" disabled={action.busy} onClick={() => void (async () => {
        const outcome = await action.run(async () => {
          await post(`/api/v1/tasks/${encodeURIComponent(taskId)}/adopt-existing`, {
            fileId: recovery.suggestedFileId, taskVersion: recovery.taskVersion,
            transferVersion: recovery.transferVersion, assetId: recovery.localAssetId,
            assetVersionId: recovery.localAssetVersionId,
          });
          await onDone();
          return true;
        });
        if (outcome) onConfirmed("adopted");
      })()}>核验并收编已有文件</button>
      <ActionNotice feedback={action.feedback} />
    </section>;
  }
  if (!rows.length && !recovery?.canReplaceSource) {
    return <Empty hint={recovery?.reason || "请核对原结果或换源。"}>未收到视频文件</Empty>;
  }
  return (
    <section className="candidate-section">
      {rows.length > 0 && <p>指认后按这一集的季集重命名入库，原文件名不参与命名。</p>}
      {recovery && rows.length > 0 && <p>{recovery.reason}</p>}
      {rows.map((file) => (
        <article className="candidate" key={file.fileId}>
          <div>
            <strong>{file.name}</strong>
            {recovery?.suggestedFileId === file.fileId && <p>与本集匹配</p>}
            <p>{fileSizeLabel(file.size)}</p>
          </div>
          <button
            className="primary"
            disabled={action.busy || (recovery != null && !["ready", "choose_file"].includes(recovery.status))}
            onClick={() => void (async () => {
              const outcome = await action.run(async () => {
                await post(`/api/v1/tasks/${encodeURIComponent(taskId)}/confirm-file`, {
                  fileId: file.fileId, taskVersion: recovery?.taskVersion,
                  transferVersion: recovery?.transferVersion ?? undefined,
                });
                await onDone();
                return true;
              });
              if (outcome) onConfirmed();
            })()}
          >
            就是这个
          </button>
        </article>
      ))}
      {recovery?.canReplaceSource && recovery.transferVersion && <>
        <p>换源会为本集重新找资源，并保留原转存记录。</p>
        <button disabled={action.busy} onClick={() => void (async () => {
          const outcome = await action.run(async () => {
            await post(`/api/v1/tasks/${encodeURIComponent(taskId)}/replace-source`, {
              taskVersion: recovery.taskVersion,
              transferVersion: recovery.transferVersion,
            });
            await onDone();
            return true;
          });
          if (outcome) onConfirmed("replaced");
        })()}>换源补集</button>
      </>}
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}

export function SubscriptionCandidates({
  taskId,
  onDone,
  onSelected,
}: {
  taskId: string;
  onDone: () => Promise<void>;
  onSelected: () => void;
}) {
  const candidates = useQuery({
    queryKey: ["candidates", taskId],
    queryFn: ({ signal }) => api<TaskCandidate[]>(`/api/v1/tasks/${encodeURIComponent(taskId)}/candidates`, { signal }),
  });
  const action = useActionFeedback();
  if (candidates.isLoading) return <Loading />;
  if (candidates.error) return <ErrorState error={candidates.error} />;
  const hasCheckable = (candidates.data || []).some((item) => item.linkCheckApplicable !== false && item.transferType !== "ed2k" && item.transferType !== "magnet");
  return (
    <section className="candidate-section">
      <div className="candidate-tools">
        <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${encodeURIComponent(taskId)}/candidates/refresh`); await candidates.refetch(); await onDone(); return result; }, "候选已刷新")}><RefreshCw size={15} />从资源库刷新</button>
        {hasCheckable && <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${encodeURIComponent(taskId)}/candidates/check`); await candidates.refetch(); return result; }, "检测已提交")}>检测链接有效性</button>}
      </div>
      {!candidates.data?.length ? <Empty hint="可重新检索或添加来源。">暂无候选资源</Empty> : candidates.data.map((item) => (
        <CandidateCard
          key={item.id}
          item={item}
          busy={action.busy}
          onSelect={() => void (async () => {
            const outcome = await action.run(async () => {
              await post(`/api/v1/tasks/${encodeURIComponent(taskId)}/select-candidate`, {
                candidateId: item.id,
                force: item.transferType === "share" && ["locked", "uncertain", "unsupported"].includes(item.linkState || ""),
              });
              await onDone();
              return true;
            });
            if (outcome) onSelected();
          })()}
        />
      ))}
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}

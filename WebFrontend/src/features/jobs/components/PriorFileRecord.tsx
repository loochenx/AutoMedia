import { useQuery } from "@tanstack/react-query";
import { api } from "../../../api";
import { Loading } from "../../../shared/ui";

const reasons = {
  no_local_candidate: "本地没有能对应本集的旧文件记录。",
  placeholder_changed: "原任务已变化，不能使用这条记录入库。",
  original_account_unproven: "无法确认原下载账号，不能用当前账号核验。",
  exact_reader_unavailable: "暂不能只核验这个文件，未查询云盘。",
} as const;

type LocalRecord = { localCandidate: boolean; canImport: false; reasonCode: keyof typeof reasons; reason: string };

// Only local evidence is available for historical acquisitions. Unknown server
// versions or shapes are read-only as well; never fall back to listing a drive.
export function PriorFileRecord({ taskId }: { taskId: string }) {
  const query = useQuery({
    queryKey: ["prior-file-preflight", taskId],
    queryFn: ({ signal }) => api<LocalRecord>(`/api/v1/tasks/${encodeURIComponent(taskId)}/prior-file-preflight`, { signal }),
    retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false,
  });
  if (query.isPending && !query.isPaused) return <Loading />;
  const data = query.data;
  if (query.error || !data || data.canImport !== false || typeof data.localCandidate !== "boolean"
    || typeof data.reason !== "string" || !Object.hasOwn(reasons, data.reasonCode)) {
    return <p role="status">暂时无法读取旧文件记录。未查询云盘，未提交入库。</p>;
  }
  return <section aria-label="旧文件记录">
    {data.localCandidate && <strong>本地有候选文件，尚未核验</strong>}
    <p role="status">{reasons[data.reasonCode]}</p>
  </section>;
}

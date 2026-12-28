import { Button } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { api, post } from "../../../api";
import { useActionFeedback } from "../../../hooks";
import { ActionNotice, ErrorState, Loading } from "../../../shared/ui";
import type { TaskCandidate } from "../../../types";
import { candidateBlockReason, candidateTitle } from "../../resources/components/candidateParts";

// Inspect/refresh the local snapshot only. A new valid option becomes an ordinary inbox
// decision; this read view never submits a source, checks 115, or accepts stale eligibility.
export function BlockedSources({taskId, reloadTask}: {taskId: string; reloadTask: () => Promise<void>}) {
  const path = "/api/v1/tasks/" + encodeURIComponent(taskId) + "/candidates";
  const action = useActionFeedback();
  const rows = useQuery({queryKey:["blocked-sources", taskId],
    queryFn:({signal}) => api<TaskCandidate[]>(path, {signal})});
  return <section aria-label="候选来源记录">
    {rows.isLoading ? <Loading /> : rows.error ? <ErrorState error={rows.error} /> :
      <ul>{rows.data?.map(item => <li key={item.id}><strong>{candidateTitle(item)}</strong>
        <p>{candidateBlockReason(item) || "来源状态已更新，请刷新任务"}</p></li>)}</ul>}
    {rows.data && !rows.error && !rows.data.some(item => item.selectionBlockCode === "invalid_context") &&
      <Button variant="outline" disabled={action.busy} onClick={() => void action.run(async () => {
      await post(path + "/refresh");
      const result = await rows.refetch({throwOnError:true});
      await reloadTask();
      return result.data?.some(item => !candidateBlockReason(item));
    }, available => available ? "已找到可选来源" : "仍无可选来源，未重新下载")}>从本地资源库刷新</Button>}
    <ActionNotice feedback={action.feedback} />
  </section>;
}

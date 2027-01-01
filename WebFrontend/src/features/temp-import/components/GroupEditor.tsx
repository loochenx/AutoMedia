import { Button } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, post } from "../../../api";
import { useActionFeedback } from "../../../hooks";
import { ActionNotice, ErrorState, Loading, useConfirm } from "../../../shared/ui";
import { ManualAssignment } from "./ManualAssignment";
import type { TempImportGroupDetail as Detail } from "../../../types";

// Only the server can attest a retained file and exact native coordinate.
// Arbitrary ID/season offsets are not authorization to move an unverified file.
export function GroupEditor({runId,groupId,onChanged}: {
  runId: string; groupId: string; onChanged: () => Promise<void>;
}) {
  const action = useActionFeedback();
  const confirm = useConfirm();
  const path = `/api/v1/temp-import/runs/${encodeURIComponent(runId)}/groups/${encodeURIComponent(groupId)}`;
  const detail = useQuery({
    queryKey: ["temp-import-group", runId, groupId],
    queryFn: ({signal})=>api<Detail>(path,{signal}),
  });
  if(detail.isLoading) return <Loading/>;
  if(detail.error) return <ErrorState error={detail.error}/>;
  const group=detail.data;
  if(!group) return null;
  const files=group.files ?? [];
  const file=files.length===1?files[0]:null;
  const target=group.selection;
  const ready=!!file && !!target && Number.isSafeInteger(group.revision) && file.season!=null && file.episode!=null;
  const canImport = ready && group.canImport===true;
  const canRetry = ready && group.canRetry===true;
  const submit=(retry:boolean)=> {
    if(!ready||!file||!target) return;
    confirm.ask({
      title:retry?"重试尚未执行的入库":"核对指定文件",
      message:`${file.source.name} → ${target.title} S${file.season}E${file.episode}。仅处理此文件，不覆盖已有资产。`,
      confirmLabel:retry?"确认重试":"确认入库",
      onConfirm:()=>void action.run(async()=>{
        await post(`${path}/${retry?"retry":"import"}`,{ revision:group.revision,tmdbId:target.tmdbId,kind:target.kind,season:file.season,episode:file.episode,fileId:file.fileId });
        await onChanged(); await detail.refetch();
      },"入库作业已排队"),
    });
  };
  return <div className="temp-import-detail">
    {confirm.element}
    <ActionNotice feedback={action.feedback} />
    {group.reason&&<p>{group.reason}</p>}
    {target&&<p>目标：{target.title}{file?.episode!=null? ` · S${file.season}E${file.episode}`:""}</p>}
    {group.jobId&&<p><Link to={`/jobs/${encodeURIComponent(group.jobId)}`}>查看关联入库作业</Link></p>}
    {typeof group.transferId==="string"&&group.transferId&&<p><Link to={`/resources/transfers/${encodeURIComponent(group.transferId)}`}>查看转存记录</Link></p>}
    {files.map(f=><div className="temp-import-file" key={f.fileId}>
      <strong>{f.source.name}</strong><p className="muted">{f.source.path}</p>
      {f.result?.actualPath&&<p>已入库：{f.result.actualPath}{f.result.strmDone?" · STRM 已生成":""}</p>}
    </div>)}
    {canImport&&<Button disabled={action.busy} onClick={()=>submit(false)}>本组入库</Button>}
    {canRetry&&<Button variant="outline" disabled={action.busy} onClick={()=>submit(true)}>重试未执行项</Button>}
    {group.canChoose===true&&file&&Number.isSafeInteger(group.revision)&&<ManualAssignment key={group.revision} path={path} revision={group.revision!} fileId={file.fileId} options={group.options??[]} retryChoice={group.retryChoice} existingChoice={canImport||canRetry} onChanged={async()=>{await onChanged();await detail.refetch()}}/>}
    {!canImport&&!canRetry&&group.canChoose!==true&&group.status!=="imported"&&group.status!=="queued"&&<p className="muted">当前没有可安全提交的操作。请核对原记录。</p>}
  </div>;
}

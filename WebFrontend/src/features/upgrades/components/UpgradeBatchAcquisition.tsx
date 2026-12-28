import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../../api";
import type { components } from "../../../generated/api";

type Group = components["schemas"]["AcquisitionGroup"];
type Ticket = components["schemas"]["AcquisitionGroupTicket"];

export function UpgradeBatchAcquisition({run,disabled,onAuthorize}:{run:string;disabled:boolean;onAuthorize:(previewId:string)=>void}) {
  const [open,setOpen] = useState(false);
  const [picked,setPicked] = useState("");
  const [ticket,setTicket] = useState<Ticket|null>(null);
  const client = useQueryClient();
  const prefix = "/api/v1/upgrade-runs/"+encodeURIComponent(run);
  const discoveryKey = ["upgrade","acquisition-groups",run];
  const groups = useQuery({
    queryKey:discoveryKey, enabled:open && !disabled, retry:false, refetchOnWindowFocus:false,
    queryFn:()=>api<Group[]>(prefix+"/acquisition-groups"),
  });
  const preview = useMutation({
    mutationFn:(groupId:string)=>api<Ticket>(prefix+"/acquisition-group-preview",{
      method:"POST",body:JSON.stringify({groupId}),
    }),
    onSuccess:setTicket,
    retry:false,
  });
  return <details className="upgrade-batch-acquisition" onToggle={(event)=>setOpen(event.currentTarget.open)}>
    <summary>查找同一分享的多集文件</summary>
    <p className="muted">只合并能逐集核实的文件。整批只发一次获取请求，所有原版都保留。</p>
    {disabled && <p role="status">当前有获取任务，先等原请求核对完。</p>}
    {open && !disabled && <>
      {groups.isPending && <p role="status">正在查资源库…</p>}
      {groups.error && <p role="alert">{groups.error.message}</p>}
      {groups.data?.length===0 && <p>没有可安全合并的同分享候选。可以缩小到一季或逐集核对。</p>}
      {!ticket && !!groups.data?.length && <div className="button-row">
        <Label>选择同分享候选 <NativeSelect value={picked} disabled={preview.isPending} onChange={event=>{
          preview.reset();setPicked(event.target.value);
        }}>
          <option value="">请选择</option>
          {groups.data.map(group=><option key={group.id} value={group.id}>{group.title} · {group.count} 集</option>)}
        </NativeSelect></Label>
        <Button variant="outline" disabled={!picked || preview.isPending} onClick={()=>preview.mutate(picked)}>核对整批文件</Button>
      </div>}
      {preview.isPending && <p role="status">正在核对每集文件，没有提交获取。</p>}
      {preview.error && <p role="alert">{preview.error.message}</p>}
      {ticket && <div className="upgrade-ticket">
        <p><strong>已核对 {ticket.items.length} 个文件</strong></p>
        <details><summary>查看逐集文件</summary><ul>
          {ticket.items.map(file=><li key={file.itemId}>{file.name} · {(file.size/1024/1024).toFixed(0)} MB</li>)}
        </ul></details>
        <div className="button-row">
          <Button onClick={()=>{onAuthorize(ticket.previewId);setTicket(null);preview.reset();}}>
            获取 {ticket.items.length} 个文件，保留原版
          </Button>
          <Button variant="outline" onClick={()=>{setTicket(null);preview.reset();void client.invalidateQueries({queryKey:discoveryKey});}}>返回</Button>
        </div>
      </div>}
    </>}
  </details>;
}

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { api, post } from "../../../api";
import type { StrmOrphanListResponse, StrmQuarantineOperation as Op, StrmQuarantineRestoreTicket as Ticket } from "../../../types";
import { Dialog, Empty, ErrorState, Loading } from "../../../shared/ui";
import { strmQuarantineLabels } from "../../../uiLabels";

const listURL = "/api/v1/system/strm/orphans";
const url = listURL + "/quarantine";
type Confirmation = { op: Op; ticket?: Ticket };
export function StrmOrphanDialog({ onClose }: { onClose: () => void }) {
  const client = useQueryClient();
  const [confirm, setConfirm] = useState<Confirmation | null>(null);
  const [result, setResult] = useState<Op | null>(null);
  const preview = useQuery({ queryKey: ["strm-orphans"], queryFn: () => api<StrmOrphanListResponse>(listURL) });
  const [cursors,setCursors] = useState<string[]>([""]);
  const cursor=cursors[cursors.length-1];
  const history = useQuery({queryKey:["strm-quarantine",cursor],queryFn:()=>api<{items:Op[];nextCursor?:string}>(url+(cursor?"?cursor="+encodeURIComponent(cursor):""))});
  const change = useMutation({mutationFn:(task:()=>Promise<void>)=>task()});
  const refresh = async (op: Op) => {
    setConfirm(null); setResult(op);
    await Promise.all([client.invalidateQueries({queryKey:["strm-orphans"]}),client.invalidateQueries({queryKey:["strm-quarantine"]})]);
  };
  const data = preview.data;
  return <Dialog title="STRM 孤儿清单" onClose={onClose}>
    {preview.isLoading && <Loading />}
    {preview.error && <ErrorState error={preview.error} />}
    {history.error && <ErrorState error={history.error} />}
    {change.error && <ErrorState error={change.error} />}
    {confirm && <section aria-label="确认本地操作">
      <p className="break-all">{confirm.op.path}</p>
      <p>{confirm.ticket?"仅在原位置空闲时恢复。":"只移入本地隔离区，不删除文件，不改动云盘。"}</p>
      <Button size="sm" disabled={change.isPending} onClick={()=>change.mutate(async()=>{
        const {op,ticket}=confirm;
        const r=await post<Op>(url+"/"+op.id+(ticket?"/restore":"/confirm"),{confirm:true,digest:op.digest,...(ticket?{ticket:ticket.ticket}:{})});
        await refresh(r);
      })}>{confirm.ticket?"确认恢复原位":"确认移入隔离区"}</Button>
      <Button variant="ghost" size="sm" disabled={change.isPending} onClick={()=>setConfirm(null)}>取消</Button>
    </section>}
    {result && <p role="status">{strmQuarantineLabels[result.state]}：{result.path}</p>}
    {data && <>
      {data.state !== "complete" && <p role="status">目录尚未核实，请先扫描媒体目录。</p>}
      {(data.protectedTotal ?? 0) > 0 && <p role="status">{data.protectedTotal} 个文件有历史交付凭证，当前归属未核实，已保护。</p>}
      {data.state === "complete" && !data.items.length && <Empty>本次盘点未发现可列为孤儿的 STRM。</Empty>}
      {!!data.items.length && <>
        <p>这些本地文件未登记。共享目录仅可查看。</p>
        <ul>{data.items.map(item => <li className="break-all" key={item.path}>{item.path}
          {item.canPreview && item.itemId && data.state==="complete" && <Button size="sm" variant="outline" disabled={!!confirm||change.isPending} onClick={()=>change.mutate(async()=>{
            const op=await post<Op>(url+"/preview",{rootId:item.rootId,scanId:item.scanId,itemId:item.itemId});
            setResult(null);setConfirm({op});
          })}>预览隔离</Button>}
        </li>)}</ul>
        {data.truncated === true && <p>仅显示前 500 个文件。</p>}
      </>}
    </>}
    {!!history.data?.items?.length && <section><h3>隔离记录</h3><ul>{history.data.items.map(op=><li className="break-all" key={op.id}>
      {op.path} · {strmQuarantineLabels[op.state]}{" "}
      {op.state==="held" && <Button size="sm" variant="outline" disabled={!!confirm||change.isPending} onClick={()=>change.mutate(async()=>{const ticket=await post<Ticket>(url+"/"+op.id+"/restore-preview",{digest:op.digest});setResult(null);setConfirm({op,ticket});})}>恢复原位</Button>}
      {["moving","restoring","review"].includes(op.state) && <Button size="sm" variant="outline" disabled={!!confirm||change.isPending} onClick={()=>change.mutate(async()=>refresh(await post<Op>(url+"/"+op.id+"/reconcile",{digest:op.digest})))}>核对本地结果</Button>}
    </li>)}</ul></section>}
    {cursors.length>1 && <Button size="sm" variant="ghost" onClick={()=>setCursors(cs=>cs.slice(0,-1))}>上一页记录</Button>}
    {history.data?.nextCursor && <Button size="sm" variant="ghost" onClick={()=>setCursors(cs=>[...cs,history.data!.nextCursor!])}>下一页记录</Button>}
  </Dialog>;
}

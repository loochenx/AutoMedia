import { Label } from "@/components/ui/label";
import { CardSection } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { api, ApiError } from "../../../api";
import { Empty, ErrorState, Loading } from "../../../shared/ui";
import type { components } from "../../../generated/api";
import { dateTimeLabel, upgradeLabels } from "../../../uiLabels";

type Page = components["schemas"]["RunPage"];
type Receipt = components["schemas"]["CheckReceipt"];
type Legacy = {id:string;created_at:string;state:string;items:number};
const base="/api/v1/";
const states=[["","全部状态"],["preview","预览"],["authorized","已授权"],["completed","已完成"],
  ["satisfied","已达标"],["cancelled","已取消"],["superseded","已被替代"]];

export function RuleCheckReceipt({rule,check,sending,onRun}:{rule:string;check:string;sending:boolean;onRun:(id:string)=>void}) {
  const query=useQuery({
    queryKey:["upgrade","check-receipt",rule,check],
    enabled:!sending,retry:false,
    queryFn:({signal})=>api<Receipt>(base+"upgrade-rules/"+encodeURIComponent(rule)+"/checks/"+encodeURIComponent(check),{signal}),
    refetchInterval:q=>q.state.data?.state==="scheduled" ? 5000 : false,
  });
  const result=query.data;
  return <CardSection aria-label="本次规则检查">
    <h2>本次规则检查</h2>
    <p role="status">{sending ? "正在提交检查…" : query.error ? "未能核对本次检查，不会重新提交。" :
      result?.state==="scheduled" ? "已排队，等待规则检查。" :
      result?.state==="superseded" ? "检查前规则已变化，本次未执行。" :
      result?.state==="checked" ? "检查完成，可查看对应结果。" : "正在核对本次检查…"}</p>
    {result?.runId && <Button variant="outline" onClick={()=>onRun(result.runId!)}>查看本次结果</Button>}
    {result?.executionRunId && result.executionRunId!==result.runId &&
      <Button variant="outline" onClick={()=>onRun(result.executionRunId!)}>查看本次换版计划</Button>}
    {query.error && <Button variant="outline" disabled={query.isFetching} onClick={()=>void query.refetch()}>重新核对本次检查</Button>}
  </CardSection>;
}

export function UpgradeHistory({onRun}:{onRun:(id:string)=>void}) {
  const [params,setParams]=useSearchParams();
  const rule=params.get("rule") || "", state=params.get("runState") || "";
  const edge=params.get("edge") || "", newer=params.get("dir")==="newer";
  const page=useQuery({
    queryKey:["upgrade","history",rule,state,edge,newer],
    queryFn:async({signal}):Promise<{page:Page}|{legacy:Legacy[]}>=>{
      const search=new URLSearchParams({limit:"30"});
      if(rule) search.set("ruleId",rule); if(state) search.set("state",state);
      if(edge) {search.set("edge",edge);search.set("newer",String(newer));}
      try {
        const result=await api<Page>(base+"upgrade-runs/page?"+search,{signal});
        if(!Number.isInteger(result?.total) || result.total<0 || !Array.isArray(result?.items)
            || result.items.some(row=>!row || typeof row.id!=="string" || typeof row.createdAt!=="string"))
          throw new Error("记录返回格式无效");
        return {page:result};
      } catch(error) {
        // Never present an unrelated list as the scoped result on an older server.
        if(!(error instanceof ApiError) || error.status!==404 || rule || state || edge) throw error;
        const entries=await api<Legacy[]>(base+"upgrade-runs?offset=0",{signal});
        return {legacy:Array.isArray(entries)?entries:[]};
      }
    },
  });
  const change=(edit:(next:URLSearchParams)=>void)=>setParams(previous=>{
    const next=new URLSearchParams(previous);next.delete("edge");next.delete("dir");edit(next);return next;
  });
  const jump=(anchor:string,direction:string)=>change(next=>{next.set("edge",anchor);next.set("dir",direction);});
  const data=page.data && "page" in page.data ? page.data.page : undefined;
  return <CardSection aria-label="洗版记录">
    <div className="button-row"><h2>{rule?"这条规则的记录":"全部洗版记录"}</h2>
      {rule && <Button variant="outline" onClick={()=>change(n=>{n.delete("rule");n.delete("check");})}>查看全部规则及手动记录</Button>}
      <Label>记录状态<NativeSelect value={state} onChange={e=>change(n=>e.target.value?n.set("runState",e.target.value):n.delete("runState"))}>
        {states.map(([k,v])=><option value={k} key={k}>{v}</option>)}</NativeSelect></Label></div>
    {page.isLoading && <Loading/>}
    {page.error && <><ErrorState error={page.error}/>{edge && <Button variant="outline" onClick={()=>change(()=>{})}>返回记录首页</Button>}</>}
    {data && <><p className="muted">共 {data.total} 条记录</p>
      {!data.items.length && <Empty>没有符合条件的记录</Empty>}
      {data.items.map(row=><div className="upgrade-row" key={row.id}><div>
        <strong>{row.title || (row.tmdbId ? "TMDB "+row.tmdbId : "历史计划")}</strong>
        <p>{row.ruleId?"长期规则":"手动计划"} · {dateTimeLabel(row.createdAt)} · {row.season!=null ? "第 "+row.season+" 季 · " : ""}{row.items} 项</p>
        <p>{[row.delivered && "已交付 "+row.delivered,row.skipped && "跳过或已达标 "+row.skipped,
               row.review && "待确认 "+row.review,row.uncertain && "原操作待核对 "+row.uncertain].filter(Boolean).join(" · ")}</p>
      </div><Badge variant="secondary">{upgradeLabels[row.state] || "需关注"}</Badge><Button variant="outline" onClick={()=>onRun(row.id)}>查看计划</Button></div>)}
      <div className="button-row">{data.newer && <Button variant="outline" onClick={()=>jump(data.newer!,"newer")}>上一页</Button>}
        {data.older && <Button variant="outline" onClick={()=>jump(data.older!,"older")}>下一页</Button>}
        {edge && !data.items.length && <Button variant="outline" onClick={()=>change(()=>{})}>返回记录首页</Button>}</div></>}
    {page.data && "legacy" in page.data && <><p className="muted">旧服务仅提供最近 100 条记录。</p>
      {page.data.legacy.map(row=><div className="upgrade-row" key={row.id}>{dateTimeLabel(row.created_at)} · {row.items} 项
        <Button variant="outline" onClick={()=>onRun(row.id)}>查看计划</Button></div>)}</>}
  </CardSection>;
}

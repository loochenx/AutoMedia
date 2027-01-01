import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useLatestMutation } from "../../../shared/useLatestMutation";
import { useQuery } from "@tanstack/react-query";
import { Link, useLocation, useSearchParams } from "react-router-dom";
import { ApiError, api } from "../../../api";
import { ErrorState, Loading } from "../../../shared/ui";
import { upgradeLabels } from "../../../uiLabels";

export type RecycleDecision = "keep" | "restore";
type Receipt = {entry:{id:string;state:string;asset_path?:string;mediaId?:string|null};result:{id:string;version:number}|null};

export function RecycleOperationReceipt({entry,operation,decision,version}:{
  entry:string;operation:string;decision:RecycleDecision;version:number;
}) {
  const submission = useLatestMutation({
    mutationKey: ["recycle-decision"],
    predicate: mutation => (mutation.state.variables as { operation?: string } | undefined)?.operation === operation,
  });
  const busy = submission?.status === "pending";
  const rejected = submission?.error instanceof ApiError && submission.error.status >= 400 && submission.error.status < 500;
  const [params] = useSearchParams();
  const location = useLocation();
  const back = new URLSearchParams(params);
  for(const key of ["op","decision","rev","entry","pending","decisionAt"]) back.delete(key);
  const result = useQuery({
    queryKey:["recycle-receipt",entry,operation,decision,version],
    queryFn:({signal})=>api<Receipt>("/api/v1/recycle-entries/"+encodeURIComponent(entry)+"/operations/"+
      encodeURIComponent(operation)+"?"+new URLSearchParams({decision,version:String(version)}),{signal}),
    enabled:!busy,retry:false,
  });
  const receipt=result.data;
  return <CardSection aria-label="本次操作结果">
    <h3>{decision==="keep"?"保留结果":"恢复结果"}</h3>
    {busy || result.isLoading ? <Loading/> : rejected ? <ErrorState error={submission.error}/> : result.error ? <ErrorState error={result.error}/> :
      receipt?.entry?.state === "legacy_unverified" ? <p>旧操作没有文件回执，未确认恢复或回收。</p> : receipt?.result ? <>
        <p>{decision==="keep"?"已确认保留文件。":"恢复请求已受理。"}
          {receipt.entry.asset_path && " "+receipt.entry.asset_path}
          {" · "+(upgradeLabels[receipt.entry.state] || "待核对")}</p>
        {decision==="restore" && <Link to={"/library/upgrades?view=upgrade-runs&run="+encodeURIComponent(receipt.result.id)}>查看这次恢复记录</Link>}
        {receipt.entry.mediaId && <Link to={"/library/"+encodeURIComponent(receipt.entry.mediaId)}>返回作品</Link>}
      </> : <p>暂未查到这次操作的回执。请核对原请求，不要重复提交。</p>}
    <Button variant="outline" disabled={busy || result.isFetching} onClick={()=>void result.refetch()}>核对本次结果</Button>
    <Link to={{search:back.toString()}} state={location.state}>返回回收列表</Link>
  </CardSection>;
}

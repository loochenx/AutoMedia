import { useQuery } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { Link,Navigate,useLocation } from "react-router-dom";
import { decisionHref,decisionOrigin,decisionTarget,readDecision } from "../../features/jobs/decisionInbox";
import { recycleReceipt } from "../../features/resources/model/recycleReceipt";
import { Empty,ErrorState,Loading } from "../../shared/ui";

export function NativeDecisionBoundary({children}:{children:ReactNode}){
  const loc=useLocation();
  const params=new URLSearchParams(loc.search);
  const id=params.get("pending");
  // Older receipt bookmarks still carry a decision that may already be closed.
  const receipt = id && loc.pathname === "/resources/recycle" && recycleReceipt(params);
  if (receipt && id === "recycle:" + receipt.entry) {
    params.delete("pending");
    params.delete("decisionAt");
    return <Navigate replace to={{ pathname: loc.pathname, search: params.toString() }} state={loc.state} />;
  }
  return id ? <Checked key={loc.pathname+loc.search} id={id}>{children}</Checked> : children;
}
function Checked({id,children}:{id:string;children:ReactNode}){
  const loc=useLocation();
  const params=new URLSearchParams(loc.search);
  const result=useQuery({queryKey:["native-decision",id],queryFn:({signal})=>readDecision(id,signal),
    refetchOnMount:"always",refetchOnWindowFocus:false,retry:false,staleTime:0});
  if(result.isPaused)return <Empty>网络未连接，暂时无法核对这项待办</Empty>;
  if(result.isPending || (!result.isError && !result.isFetchedAfterMount))return <Loading/>;
  if(result.error)return <ErrorState error={result.error}/>;
  const row=result.data.items.find(i=>i.id===id);
  if(!row)return <Empty action={<Link to="/jobs?state=attention">返回待办</Link>}>这项待办已结束或不再需要处理</Empty>;
  const target=new URL(decisionTarget(row,"all").href,"https://return.invalid");
  const allowed=target.pathname===loc.pathname && params.get("decisionAt")===row.updatedAt &&
    ["run","item","group","status","view","entry"].every(k=>target.searchParams.get(k)===params.get(k));
  if(!allowed)return <Empty action={<Link to={decisionHref(id,row.updatedAt,undefined,decisionOrigin(params.get("returnTo"))||undefined)}>查看最新待办</Link>}>这项待办已有变化</Empty>;
  return children;
}

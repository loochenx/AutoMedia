import { ReviewNextLink } from "../components/ReviewNextLink";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading, OffsetPager, PageHeader, useConfirm } from "../components/UI";
import { useActionFeedback, useDebouncedValue } from "../hooks";
import { createRequestId } from "../requestId";
import { dateTimeLabel, upgradeLabels } from "../uiLabels";
import { TransferBatchDetails } from "./TransferBatchDetails";
import "./upgrade.css";

export type StorageView = "files" | "recycle" | "transfers";
type Item = {
  id:string;path:string|null;original_path?:string;ownership?:string;state:string;version?:number;
  transfer_id?:string;references_count?:number;size?:number;due_at?:string;files?:number;tasks?:number;
  canKeep?:boolean;canRestore?:boolean;failure_code?:string|null;
};
type Page = {items:Item[];total:number};
const titles = { files:"云端文件", recycle:"回收", transfers:"获取记录" } as const;
const states: Record<StorageView,Array<[string,string]>> = {
  files:[["candidate","候选"],["delivered","已入库"],["protected","保护中"],["recycled","已回收"]],
  recycle:[["protected","保护中"],["review","待确认"],["kept","已保留"],["recycled","已回收"]],
  transfers:[["submitted","已提交"],["completed","已完成"],["failed","失败"]],
};
const pageLimit = 50;

export function ResourceStorageNav({view}: {view?:StorageView}) {
  return <nav className="button-row work-tabs resource-storage-nav" aria-label="资源视图">
    <Link className="button-link" aria-current={!view ? "page" : undefined} to="/resources">资源检索</Link>
    {(Object.keys(titles) as StorageView[]).map(id=>
      <Link className="button-link" key={id} to={"/resources?view="+id} aria-current={id===view ? "page" : undefined}>{titles[id]}</Link>)}
  </nav>;
}

function FileDetails({item}: {item:Item}) {
  const [open,setOpen]=useState(false);
  const query=useQuery({
    queryKey:["resource-storage-file",item.id],enabled:open,
    queryFn:({signal})=>api<{history:{path:string;observed_at:string}[]}>("/api/v1/cloud-files/"+encodeURIComponent(item.id),{signal}),
  });
  return <details onToggle={event=>setOpen(event.currentTarget.open)}>
    <summary>查看文件详情</summary>
    <dl className="detail-grid">
      <dt>当前位置</dt><dd>{item.path || "未知"}</dd>
      {item.original_path && item.original_path!==item.path && <><dt>原路径</dt><dd>{item.original_path}</dd></>}
      <dt>有效引用</dt><dd>{item.references_count ?? 0} 项</dd>
    </dl>
    {item.transfer_id && <Link to={"/resources?view=transfers&batch="+encodeURIComponent(item.transfer_id)}>查看原获取批次</Link>}
    {query.isLoading && <Loading />}
    {query.error && <ErrorState error={query.error} />}
    {!!query.data?.history?.length && <ul aria-label="文件核验记录">{query.data.history.map((entry,index)=>
      <li key={index}>{dateTimeLabel(entry.observed_at)} · {entry.path}</li>)}</ul>}
  </details>;
}

export function ResourceStoragePage({view}: {view:StorageView}) {
  const [params,setParams] = useSearchParams();
  const rawOffset=Number(params.get("offset"));
  const offset=Number.isSafeInteger(rawOffset) && rawOffset>0 && rawOffset<=100000 ? rawOffset : 0;
  const keyword=params.get("query") || "";
  const entry=view==="recycle" ? params.get("entry") || "" : "";
  const state=params.get("state") || "";
  const query=useDebouncedValue(keyword,220);
  const batch=params.get("batch") || "";
  const client=useQueryClient();
  const confirmation=useConfirm();
  const action=useActionFeedback();
  const loadingList=useQuery({
    queryKey:["resource-storage",view,query,state,offset,entry],
    queryFn:({signal})=>api<Page>("/api/v1/storage/resources?"+new URLSearchParams({
      view,query,state,offset:String(offset),limit:String(pageLimit),...(entry?{entry}:{}),
    }),{signal}),
    enabled:!batch || view!=="transfers",
  });
  const setFilter=(name:string,value:string)=>setParams(previous=>{
    const next=new URLSearchParams(previous);
    if(name!=="offset") next.delete("offset");
    if(value) next.set(name,value); else next.delete(name);
    return next;
  });
  const send=(item:Item,path:string,payload?:object)=>{
    void action.run(async()=>{
      const data=await post(path,payload);
      await Promise.all([client.invalidateQueries({queryKey:["resource-storage"]}),
        client.invalidateQueries({queryKey:["decision-inbox"]}),client.invalidateQueries({queryKey:["resource-storage-file",item.id]})]);
      return data;
    },"操作已受理");
  };
  const recycleAction=(item:Item,verb:"keep"|"restore")=>{
    if(item.version==null || !(verb==="keep"?item.canKeep:item.canRestore)) return;
    const title=verb==="keep"?"保留原文件":"恢复旧版";
    confirmation.ask({
      title,
      message:verb==="keep"?"保留此文件，不再自动回收。":"恢复这个旧版并暂停该作品的洗版规则；不会删除文件。",
      confirmLabel:title,
      onConfirm:()=>send(item,"/api/v1/recycle-entries/"+encodeURIComponent(item.id)+"/"+verb,
        {operationId:createRequestId(),version:item.version}),
    });
  };
  return <div className="resource-storage">
    <ResourceStorageNav view={view}/>
    <ReviewNextLink/>
    {entry && <Link to="/resources?view=recycle">查看全部回收记录</Link>}
    <PageHeader title={titles[view]}/>
    {confirmation.element}
    <ActionNotice feedback={action.feedback}/>
    {view==="transfers" && batch ? <section className="panel">
      <Link to="/resources?view=transfers">返回获取记录</Link>
      <TransferBatchDetails id={batch} initiallyOpen/>
    </section> : <>
      <div className="upgrade-fields">
        <label>文件或目录<input value={keyword} maxLength={128} onChange={event=>setFilter("query",event.target.value)}/></label>
        <label>状态<select value={state} onChange={event=>setFilter("state",event.target.value)}>
          <option value="">全部状态</option>{states[view].map(([key,label])=><option key={key} value={key}>{label}</option>)}
        </select></label>
      </div>
      {loadingList.isLoading ? <Loading/> : loadingList.error ? <ErrorState error={loadingList.error}/> :
        !loadingList.data?.items?.length ? <Empty>暂无符合条件的记录</Empty> :
        <section className="panel"><ul>{loadingList.data.items.map(item=>{
          const display=item.path?.split("/").filter(Boolean).at(-1) || "批次未记录目录";
          const title=states[view].find(([key])=>key===item.state)?.[1] ?? upgradeLabels[item.state] ?? item.state;
          return <li className="upgrade-row" key={item.id}>
            <div><strong>{display}</strong><p>{title}
              {item.ownership ? " · "+({system:"系统管理",user:"个人文件",external:"外部管理"}[item.ownership] || "归属待核对") : ""}
              {item.due_at && item.state==="protected" ? " · 保护至 "+dateTimeLabel(item.due_at) : ""}</p></div>
            {view==="files" && <FileDetails item={item}/>}
            {view==="transfers" && <Link to={"/resources?view=transfers&batch="+encodeURIComponent(item.id)}>查看批次详情</Link>}
            {view==="recycle" && item.canKeep && <button disabled={action.busy} onClick={()=>recycleAction(item,"keep")}>保留文件</button>}
            {view==="recycle" && item.canRestore && <button disabled={action.busy} onClick={()=>recycleAction(item,"restore")}>恢复旧版</button>}
          </li>;
        })}</ul>
        <OffsetPager label={titles[view]+"分页"} offset={offset} limit={pageLimit} total={loadingList.data.total}
          disabled={loadingList.isFetching} onChange={next=>setFilter("offset",next?String(next):"")}/>
        </section>}
    </>}
  </div>;
}

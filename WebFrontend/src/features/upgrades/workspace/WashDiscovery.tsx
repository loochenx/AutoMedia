import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { NativeRadio } from "@/components/ui/checkbox";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { ApiError, timedApi } from "../../../api";
import type { components } from "../../../generated/api";
import { createRequestId } from "../../../requestId";
import { Dialog, ErrorState, Loading } from "../../../shared/ui";
import type { ReadRequest } from "./workspaceModel";

type Schemas=components["schemas"];
type CatalogSource=Schemas["WashCatalogSource"];
type CatalogResult=Schemas["WashCatalogSources"];
type ManifestResult=Schemas["WashManifestResult"];
const root="/api/v1/wash";
const cooldownMs=10*60_000;
const noStartDetail="本次核实未发起，请重新查看资源";
const disabledLabels:Record<NonNullable<CatalogSource["disabledReason"]>,string>={
  execution_disabled:"暂未开放核实",acquisition_disabled:"暂未开放获取",target_unavailable:"当前版本暂不能换版",
  account_blocked:"账号需等待",check_in_progress:"已有资源核实中",cooldown:"请稍后核实",account_unavailable:"账号不可用",
};
const canCheck=(source:CatalogSource|undefined|null)=>source?.canCheck===true&&source.disabledReason===null;
const disabledLabel=(source:CatalogSource)=>source.disabledReason&&disabledLabels[source.disabledReason]||"当前暂不能核实资源";

const exactRequest=(r:ReadRequest):ReadRequest=>({...r,mode:"recommended",sourceIds:[]});
export async function readCatalogSources(request:ReadRequest,signal?:AbortSignal):Promise<CatalogResult>{
  const result=await timedApi<CatalogResult>(root+"/catalog-sources",{method:"POST",body:JSON.stringify(exactRequest(request)),signal});
  if(!result||!Array.isArray(result.items)||typeof result.limited!=="boolean"||result.items.length>12||
      new Set(result.items.map(s=>s.id)).size!==result.items.length||
      result.items.some(s=>!s||typeof s.name!=="string"||!s.name||typeof s.id!=="string"||!/^[a-f0-9]{64}$/.test(s.id)||!Number.isSafeInteger(s.possibleEpisodes)||s.possibleEpisodes<1||s.possibleEpisodes>40||
          typeof s.canCheck!=="boolean"||(s.canCheck?s.disabledReason!==null:!s.disabledReason||!Object.hasOwn(disabledLabels,s.disabledReason))))
    throw new Error("资源清单未核实");
  return result;
}
export async function checkOneSource(request:ReadRequest,source:CatalogSource,operationId:string):Promise<ManifestResult>{
  if(!canCheck(source))throw new Error("当前暂不能核实资源");
  const body:Schemas["WashManifestRequest"]={workspace:exactRequest(request),sourceId:source.id,operationId,confirm:true};
  const result=await timedApi<ManifestResult>(root+"/source-manifest",{method:"POST",body:JSON.stringify(body)},45000);
  if(!result||result.state!=="ready"||!Number.isSafeInteger(result.verifiedEpisodes)||result.verifiedEpisodes<=0||
     result.verifiedEpisodes>source.possibleEpisodes||!Number.isFinite(Date.parse(result.expiresAt))||Date.parse(result.expiresAt)<=Date.now())
    throw new Error("核实结果无效");
  return result;
}

type CheckMarker={operationId:string;until:number;state:"pending"|"ready"|"unknown";scopeKey:string};
function readMarker(key:string):CheckMarker|null {
  const raw=localStorage.getItem(key);
  if(raw===null)return null;
  const marker=JSON.parse(raw);
  if(!marker||typeof marker.operationId!=="string"||!Number.isFinite(marker.until)||
      !["pending","ready","unknown"].includes(marker.state)||typeof marker.scopeKey!=="string")throw new Error("核实记录不可用");
  return marker;
}
function scopeKey(r:ReadRequest){return JSON.stringify([r.scope,r.scope==="season"?r.season:null,r.goal]);}
function storeMarker(key:string,marker:CheckMarker){
  localStorage.setItem(key,JSON.stringify(marker));
  if(readMarker(key)?.operationId!==marker.operationId)throw new Error("无法保留本次核实记录");
}
function initialMarker(key:string){try{return {marker:readMarker(key),unavailable:false};}catch{return {marker:null,unavailable:true};}}

export function WashDiscovery({request,primary,blocked,onBusyChange,onReady}:{
  request:ReadRequest;primary:boolean;blocked:boolean;onBusyChange:(busy:boolean)=>void;onReady:()=>void;
}){
  const client=useQueryClient();
  const unit=request.kind==="tv"?"集":"部";
  const key="automedia:wash-source-check:"+request.kind+":"+request.tmdbId;
  const scope=scopeKey(request);
  const [stored,setStored]=useState(()=>initialMarker(key));
  const [open,setOpen]=useState(false);
  const [catalog,setCatalog]=useState<CatalogResult|null>(null);
  const [loading,setLoading]=useState(false);
  const [failure,setFailure]=useState<unknown>();
  const [selected,setSelected]=useState("");
  const [confirm,setConfirm]=useState<CatalogSource|null>(null);
  const [busy,setBusy]=useState(false);
  const [ready,setReady]=useState<{sourceId:string;result:ManifestResult}|null>(null);
  const [message,setMessage]=useState("");
  const [clock,setClock]=useState(Date.now);
  const resultHeading=useRef<HTMLHeadingElement|null>(null);
  const seenCatalog=useRef<CatalogResult|null>(null);
  const abort=useRef<AbortController|null>(null);
  const latch=useRef(false);
  const catalogLatch=useRef(false);
  const alive=useRef(false);
  const callbacks=useRef({onBusyChange,onReady});
  callbacks.current={onBusyChange,onReady};
  useEffect(()=>{
    alive.current=true;
    return ()=>{alive.current=false;abort.current?.abort();};
  },[]);
  useEffect(()=>{
    const update=(event:StorageEvent)=>{if(event.key===key||event.key===null){setStored(initialMarker(key));setClock(Date.now());}};
    window.addEventListener("storage",update); return()=>window.removeEventListener("storage",update);
  },[key]);
  useEffect(()=>{
    const until=Math.max(stored.marker?.until??0,ready?Date.parse(ready.result.expiresAt):0);
    if(until<=Date.now())return;
    const timer=window.setTimeout(()=>setClock(Date.now()),Math.min(2**31-1,until-Date.now()+20));
    return()=>window.clearTimeout(timer);
  },[stored.marker?.until,ready]);
  useEffect(()=>{
    if(open&&catalog&&!loading&&seenCatalog.current!==catalog){
      seenCatalog.current=catalog;
      const heading=resultHeading.current;
      if(heading){heading.focus({preventScroll:true});heading.scrollIntoView({block:"nearest"});}
    }
  },[open,catalog,loading]);
  const cooldown=!!stored.marker&&stored.marker.until>clock;
  const verified=!!ready&&Date.parse(ready.result.expiresAt)>clock;
  const unavailable=blocked||busy||stored.unavailable||cooldown;
  const selectedSource=catalog?.items.find(s=>s.id===selected);
  const eligible=catalog?.items.some(canCheck)===true;
  const show=async()=>{
    setClock(Date.now());
    if(catalogLatch.current)return;
    if(open){abort.current?.abort();setOpen(false);setSelected("");setConfirm(null);setLoading(false);return;}
    catalogLatch.current=true;setOpen(true);setSelected("");setCatalog(null);setFailure(undefined);setLoading(true);
    if(!cooldown)setMessage("");
    abort.current?.abort();const controller=new AbortController();abort.current=controller;
    try{const result=await readCatalogSources(request,controller.signal);if(!controller.signal.aborted&&alive.current)setCatalog(result);}
    catch(error){if(!controller.signal.aborted&&alive.current)setFailure(error);}
    finally{catalogLatch.current=false;if(!controller.signal.aborted&&alive.current)setLoading(false);}
  };
  const perform=async(source:CatalogSource)=>{
    if(latch.current||blocked||!canCheck(source)||!canCheck(selectedSource)||source.id!==selected||unavailable)return;
    latch.current=true;setConfirm(null);setBusy(true);setMessage("");callbacks.current.onBusyChange(true);
    let marker:CheckMarker|null=null;
    try{
      const current=readMarker(key);
      if(current&&current.until>Date.now())throw new Error("已有本次核实，请稍后查看。");
      marker={operationId:createRequestId(),until:Date.now()+cooldownMs,state:"pending",scopeKey:scope};
      storeMarker(key,marker);setStored(initialMarker(key));
      const result=await checkOneSource(request,source,marker.operationId);
      if(readMarker(key)?.operationId===marker.operationId){
        storeMarker(key,{...marker,state:"ready",until:Math.max(marker.until,Date.parse(result.expiresAt))});
      }
      if(alive.current){setReady({sourceId:source.id,result});setSelected("");setOpen(false);setStored(initialMarker(key));setMessage("");}
      // Only re-read the local workspace, never start another manifest check or
      // automatically select/authorize a newly discovered source.
      if(alive.current)callbacks.current.onReady();
      else void client.invalidateQueries({queryKey:["wash-workspace"]});
    }catch(error){
      // Only the explicit server preflight response proves this exact check
      // never started. A generic 409 or timeout could follow an actual GET.
      const noStart=error instanceof ApiError&&error.status===409&&error.message===noStartDetail;
      if(marker){
        try{
          if(readMarker(key)?.operationId===marker.operationId){
            if(noStart)localStorage.removeItem(key);
            else storeMarker(key,{...marker,state:"unknown"});
          }
        }catch{/* Fail closed; no automatic retry. */}
      }
      if(alive.current){
        setStored(initialMarker(key));
        if(noStart){setOpen(false);setCatalog(null);setSelected("");}
        setMessage(noStart?noStartDetail+"。":marker?"核实结果未确认。未发起获取。":"暂不能核实资源。");
      }
    }finally{
      latch.current=false;
      if(alive.current){setBusy(false);callbacks.current.onBusyChange(false);}
    }
  };
  return <section className="wash-discovery" aria-label="查找资源">
    <Button type="button" variant={primary && !open ? "default" : "ghost"} aria-expanded={open} onClick={()=>void show()} disabled={busy||loading}>{open?"收起查找":"查找资源"}</Button>
    {busy?<Loading>正在核实所选资源…</Loading>:message?<p role="status">{message}</p>:
      verified?<p role="status">已核实{ready!.result.verifiedEpisodes}{unit}文件范围。</p>:
      cooldown&&stored.marker?.state!=="ready"?<p role="status">上次核实结果未确认，暂不重复核实。</p>:
      cooldown&&stored.marker?.scopeKey===scope?<p className="muted">已检查所选资源。</p>:null}
    {stored.unavailable&&<p role="alert">暂不能记录本次核实。请检查浏览器存储。</p>}
    {cooldown&&!busy&&!verified&&<Button type="button" variant="ghost" onClick={()=>callbacks.current.onReady()}>刷新换版清单</Button>}
    {open&&<div className="wash-discovery-results">
      {blocked&&!cooldown&&!busy&&<p className="muted">当前暂不能核实资源。</p>}
      {loading?<Loading>正在查找资源…</Loading>:failure?<ErrorState error={failure}/>:catalog&&<>
        <h3 ref={resultHeading} tabIndex={-1}>待核实资源</h3>
        {catalog.items.length===0&&<p className="muted">{catalog.limited?"范围较大，可按季查找。":"暂无待核实资源"}</p>}
        {catalog.items.length>0&&<fieldset className="wash-options" aria-label="待核实资源">
          {catalog.items.map(source=>{
            const checked=verified&&source.id===ready!.sourceId;
            return <Label className="wash-source" key={source.id}>
              <NativeRadio name="wash-catalog-source" checked={selected===source.id} disabled={unavailable||checked||!canCheck(source)}
                onChange={()=>setSelected(source.id)}/>
              <span><strong>{source.name}</strong>{checked?<small>文件范围已核实</small>:!canCheck(source)&&<small>{disabledLabel(source)}</small>}</span>
              <span className="wash-cost">{checked?ready!.result.verifiedEpisodes+unit:"可能覆盖"+source.possibleEpisodes+unit}</span>
            </Label>;
          })}
          {catalog.limited&&<p className="muted">仅展示部分资源。</p>}
        </fieldset>}
        {eligible&&<Button variant="outline" type="button" disabled={!canCheck(selectedSource)||unavailable} onClick={()=>selectedSource&&canCheck(selectedSource)&&setConfirm(selectedSource)}>核实所选资源</Button>}
      </>}
    </div>}
    {confirm&&<Dialog title="核实此资源？" presentation="sheet" className="wash-dialog" initialFocus="[data-wash-cancel]" onClose={()=>setConfirm(null)}>
      <strong>{confirm.name}</strong>
      <p>可能覆盖{confirm.possibleEpisodes}{unit}</p>
      <p>仅检查所选资源的文件范围，不获取或换版。</p>
      <div className="button-row dialog-footer"><Button variant="outline" type="button" data-wash-cancel onClick={()=>setConfirm(null)}>取消</Button>
      <Button type="button" disabled={unavailable||!canCheck(selectedSource)} onClick={()=>void perform(confirm)}>确认核实</Button></div>
    </Dialog>}
  </section>;
}

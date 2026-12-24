import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "../../../api";
import type { Scope, Work } from "./workspaceModel";
import { batchMatchesIntent, clearIntent, executeSubmit, executeCancel, intentKey, loadIntent, persistIntent, readBatch, readCancelOperation, readOperation, scopedIntent, type BatchReceipt, type CancelReceipt, type Command, type FrozenPreview, type UndoPreview, type Intent } from "./washExecution";

type Stored = {intent:Intent|null; broken:boolean};
function stored(work:Work):Stored {
  try { return {intent:loadIntent(work),broken:false}; }
  catch { return {intent:null,broken:true}; }
}
function knownConflict(error:unknown) { return error instanceof ApiError && error.status===409; }

export function useWashAdmission(work:Work) {
  const client=useQueryClient();
  const workRef=useRef(work);
  const [storage, setStorage]=useState<Stored>(()=>stored(work));
  const [busy,setBusy]=useState(false);
  const [message,setMessage]=useState("");
  const [receipt,setReceipt]=useState<BatchReceipt|null>(null);
  const [command,setCommand]=useState<Command|null>(null);
  const latch=useRef(false);
  const sync=useCallback(()=>setStorage(stored(workRef.current)),[]);
  useEffect(()=>{
    const update=(event:StorageEvent)=>{if(event.key===intentKey(workRef.current) || event.key===null)sync();};
    window.addEventListener("storage",update);
    return ()=>window.removeEventListener("storage",update);
  },[sync]);
  const refresh = useCallback(()=>{
    void client.invalidateQueries({queryKey:["wash-batches"]});
    void client.invalidateQueries({queryKey:["wash-workspace"]});
  },[client]);
  const accept=useCallback((intent:Intent,batch:BatchReceipt)=>{
    const work=workRef.current;
    if(!batchMatchesIntent(work,intent,batch)) throw new Error("提交回执未核实");
    clearIntent(work,intent); sync(); setCommand(null); setMessage(""); setReceipt(batch); refresh();
  },[refresh,sync]);
  const acceptCancel=useCallback((intent:Extract<Intent,{action:"cancel"}>,result:CancelReceipt)=>{
    accept(intent,result.batch);
    const unit=result.batch.kind==="movie"?"部":"集";
    setMessage(result.outcome==="stopped"?"本次已停止"+result.stopped+unit+"。":
      "本次没有可停止的任务。");
  },[accept]);
  const perform=async (cmd:Command,replay=false)=>{
    if(latch.current) return;
    latch.current=true; setBusy(true); setMessage("");
    let sent=false,acknowledged=false;
    try {
      const work=workRef.current;
      if(replay){
        if(loadIntent(work)?.operationId!==cmd.intent.operationId) throw new Error("本次提交已变化");
      } else {
        persistIntent(work,cmd.intent); sync();setCommand(cmd);
      }
      sent=true;
      if("previewId" in cmd)accept(cmd.intent,await executeSubmit(cmd));
      else {
        const batch=await executeCancel(cmd.intent);
        acknowledged=true;
        if(batchMatchesIntent(work,cmd.intent,batch)){setReceipt(batch);refresh();}
        // The POST response is only the current batch projection. Only the
        // immutable GET receipt proves which members this exact command stopped.
        acceptCancel(cmd.intent,await readCancelOperation(cmd.intent));
      }
    } catch(error) {
      // A transport timeout or unknown response is not a rejected operation.
      if(sent && !acknowledged && knownConflict(error) && !replay){
        try { clearIntent(workRef.current,cmd.intent);setCommand(null);sync();refresh(); }
        catch { sync(); }
        setMessage(cmd.intent.action==="cancel"?"任务状态已变化，请重新核对。":cmd.intent.action==="undo"?"恢复条件已变化，请重新预览。":"换版条件已变化，请重新预览。");
      } else if(sent) {
        setMessage(cmd.intent.action==="cancel"?"停止结果未确认，请核对结果。":cmd.intent.action==="undo"?"撤销结果未确认，请核对结果。":"提交结果未确认，请核对结果。");sync();
      } else {
        setMessage(error instanceof Error ? error.message : "暂不能提交");sync();
      }
    } finally { latch.current=false;setBusy(false); }
  };
  const lookup=useCallback(async()=>{
    if(latch.current)return;
    const work=workRef.current;
    let intent:Intent|null;
    try { intent=loadIntent(work); }
    catch { sync();return; }
    if(!intent) {sync();return;}
    latch.current=true;setBusy(true);setMessage("");
    try {
      if(intent.action==="cancel"){
        // A terminal batch alone is not evidence that this particular stop
        // command reached the server. Only the exact operation can settle it.
        try{acceptCancel(intent,await readCancelOperation(intent));}
        catch(error){
          // The current batch is useful even when operation lookup is missing.
          // It does not clear the local intent or manufacture a stop outcome.
          try{
            const batch=await readBatch(intent.batchId);
            if(batchMatchesIntent(work,intent,batch)){setReceipt(batch);refresh();}
          }catch{/* Preserve the exact unresolved operation. */}
          throw error;
        }
      } else accept(intent,await readOperation(intent.operationId));
    }
    catch(error) {
      // Expired signed authorization cannot be accepted anew after lock-time
      // expiry. Only a fresh exact lookup 404 after that point permits a new
      // preview. 404 before expiry is not proof that a request failed.
      if(error instanceof ApiError && error.status===404 && intent.action!=="cancel" &&
        Date.parse(intent.expiresAt)+60_000<=Date.now()){
        // Allow several seconds of clock skew. Server remains authoritative
        // and rejects stale or overlapping plans even if the client clock differs.
        try { clearIntent(work,intent);sync();setCommand(null);refresh();setMessage(intent.action==="undo"?"撤销预览已过期，请重新核对。":"预览已过期，请重新核对换版清单。"); }
        catch { sync();setMessage("提交结果未确认，请稍后核对。"); }
      } else {setMessage(intent.action==="cancel"?"停止结果未确认。":intent.action==="undo"?"撤销结果未确认，请稍后核对。":"提交结果未确认，请稍后核对。");sync();}
    } finally {latch.current=false;setBusy(false);}
  },[accept,acceptCancel,refresh,sync]);
  // Reload only checks the existing operation; never replays a command.
  const checked=useRef(false);
  useEffect(()=>{if(!checked.current){checked.current=true;void lookup();}},[lookup]);
  const submit = (scope:Scope,preview:FrozenPreview)=>{
    if(preview.canConfirm!==true || preview.unavailableReason || !Number.isFinite(Date.parse(preview.expiresAt)) || Date.parse(preview.expiresAt)<=Date.now() ||
      !Number.isFinite(Date.parse(preview.deadlineAt)) || Date.parse(preview.deadlineAt)<=Date.now()) {setMessage("预览已失效，请重新预览。");return;}
    try {void perform({intent:scopedIntent(scope,"submit",preview.expiresAt),previewId:preview.previewId,intentHash:preview.intentHash});}
    catch {setMessage("暂不能提交，请重新加载页面。");}
  };
  const cancel = (batch:BatchReceipt)=>{
    if(batch.kind!==work.kind || batch.tmdbId!==work.tmdbId || batch.canCancel!==true)return;
    const scope:Scope=batch.scope==="season" && batch.season!==null?{scope:"season",season:batch.season}:
      batch.scope==="movie"?{scope:"movie"}:{scope:"series"};
    try {void perform({intent:scopedIntent(scope,"cancel",batch.id)});}
    catch {setMessage("暂不能停止，请重新加载页面。");}
  };
  const undo=(batch:BatchReceipt,preview:UndoPreview)=>{
    if(batch.kind!==work.kind||batch.tmdbId!==work.tmdbId||batch.batchType==="undo"||
      preview.canConfirm!==true||preview.eligible<=0||!Number.isFinite(Date.parse(preview.expiresAt))||
      Date.parse(preview.expiresAt)<=Date.now()||!Number.isFinite(Date.parse(preview.deadlineAt))||Date.parse(preview.deadlineAt)<=Date.now()){
      setMessage("撤销预览已失效，请重新预览。");return;
    }
    const scope:Scope=batch.scope==="season"&&batch.season!==null?{scope:"season",season:batch.season}:batch.scope==="movie"?{scope:"movie"}:{scope:"series"};
    try{void perform({intent:scopedIntent(scope,"undo",preview.expiresAt,batch.id),previewId:preview.previewId,intentHash:preview.intentHash});}
    catch{setMessage("暂不能撤销，请重新加载页面。");}
  };
  // Cancellation has no signed preview token: the exact previously consented
  // cancel command can be explicitly replayed after refresh. Submission tokens
  // remain memory-only, so a refresh can only look them up, not replay them.
  const replay:Command|null=command&&command.intent.operationId===storage.intent?.operationId?command:
    storage.intent?.action==="cancel"?{intent:storage.intent}:null;
  return {intent:storage.intent, storageBroken:storage.broken, busy,message,receipt,submit,cancel,undo,lookup,
    canRetry:!!replay,
    retry:()=>{if(replay)void perform(replay,true);},
    blocked:busy || storage.broken || !!storage.intent};
}
export type Admission = ReturnType<typeof useWashAdmission>;

import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach,expect,it,vi } from "vitest";
import { VersionRestoreAction, VersionRestoreReceipt } from "../features/resources/components/VersionRestore";
import type { StorageItem } from "../features/resources/model/storageShared";

const old:StorageItem={id:"old",state:"protected",path:"/cloud/old.mkv",version:1,restoreChoice:{currentAssetId:"cur",currentPath:"/cloud/cur.mp4",grantVersion:2,canPreview:true,tmdbId:42,kind:"tv",season:1}};
const plan={id:"operation",digest:"a".repeat(64),state:"preview",expiresAt:"2027-01-01T15:00:00Z",oldAssetId:"old",currentAssetId:"cur",title:"Fixture",season:1,episode:1,oldPath:"/cloud/old.mkv",currentPath:"/cloud/cur.mp4",assetPath:"/library/one.strm",cloudMoved:false};
const qc=()=>new QueryClient({defaultOptions:{queries:{retry:false}}});
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

it("选择旧版本后核验两份文件的范围，确认一次并进入原操作回执",async()=>{
 const calls:string[]=[];const receipt=vi.fn();
 vi.stubGlobal("fetch",async(input:RequestInfo|URL,init:RequestInit)=>{
  const path=String(input);calls.push(path);
  if(path.endsWith("/version-preview")){expect(JSON.parse(String(init.body))).toEqual({currentAssetId:"cur",version:1,grantVersion:2});return Response.json(plan);}
  if(path.endsWith("/version-restore")){expect(JSON.parse(String(init.body))).toEqual({operationId:plan.id,digest:plan.digest,confirm:true});return Response.json({...plan,state:"restored"});}
  throw Error("unexpected path");
 });
 render(<MemoryRouter><QueryClientProvider client={qc()}><VersionRestoreAction item={old} disabled={false} onReceipt={receipt}/></QueryClientProvider></MemoryRouter>);
 fireEvent.click(screen.getByRole("button",{name:"核验旧版"}));
 // The dialog is rendered before its native showModal effect runs. Wait
 // for the accessible open dialog, not merely a text node in closed DOM.
 const dialog=await screen.findByRole("dialog",{name:"恢复所选旧版"});
 expect(within(dialog).getByText("/cloud/old.mkv")).toBeVisible();
 expect(within(dialog).getByText("/cloud/cur.mp4")).toBeVisible();
 expect(calls).toHaveLength(1);
 const confirm=within(dialog).getByRole("button",{name:"确认恢复"});
 expect(confirm).toBeEnabled();
 fireEvent.click(confirm);
 await vi.waitFor(()=>expect(receipt).toHaveBeenCalledWith("old","operation"));
 expect(calls).toHaveLength(2);
});

it("已受理不冒充成功，待核实操作仅通过原编号核对",async()=>{
 let verified=false;const mutations:string[]=[];
 vi.stubGlobal("fetch",async(input:RequestInfo|URL,init:RequestInit)=>{
  const path=String(input);
  if(path.endsWith("/action-preview")){expect(JSON.parse(String(init.body))).toEqual({digest:plan.digest,action:"reconcile"});return Response.json({ticket:"fresh-session-ticket",action:"reconcile"});}
  if(path.endsWith("/reconcile")){mutations.push(path);verified=true;expect(JSON.parse(String(init.body))).toEqual({digest:plan.digest,confirm:true,ticket:"fresh-session-ticket"});}
  return Response.json({...plan,state:verified?"restored":"review",...(verified?{result:{activeAssetId:"old",preservedAssetId:"cur",protectedBackup:true,pausedRules:[],isCurrent:true}}:{})});
 });
 render(<QueryClientProvider client={qc()}><VersionRestoreReceipt entry="old" operation="operation" onBack={()=>{}}/></QueryClientProvider>);
 await screen.findByText("恢复结果待核实");
 expect(screen.queryByText("旧版已恢复")).toBeNull();
 fireEvent.click(screen.getByRole("button",{name:"核对恢复结果"}));
 await screen.findByText("旧版已恢复");
 expect(mutations).toEqual(["/api/v1/recycle-entries/old/version-operations/operation/reconcile"]);
});

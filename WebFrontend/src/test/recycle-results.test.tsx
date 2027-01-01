import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { ResourceStoragePage, type StorageView } from "../features/resources/pages/ResourceStoragePage";

const row = { id:"old",path:"/test/old.mkv",asset_path:"A.strm",state:"protected",ownership:"system",version:1,
  canRestore:true,canKeep:true };
const resp=(data:unknown)=>new Response(JSON.stringify(data),{headers:{"Content-Type":"application/json"}});
function Address(){ return <output data-testid="url">{useLocation().search}</output>; }
function mount(view:StorageView="recycle",url="/resources?view="+view){
  const client=new QueryClient({defaultOptions:{queries:{retry:false},mutations:{retry:false}}});
  return render(<MemoryRouter initialEntries={[url]}><QueryClientProvider client={client}>
    <ResourceStoragePage view={view}/><Address/></QueryClientProvider></MemoryRouter>);
}
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

it("旧接口的空、字符串、非整数许可不展示操作，缺失引用数不是零",async()=>{
  const variants=[{canKeep:"false",canRestore:"true"}, {canKeep:null,canRestore:null},
    {canKeep:false,canRestore:false}, {version:undefined}, {version:null}, {version:0}, {version:"1"},{version:1.5}];
  vi.stubGlobal("fetch",async(input:RequestInfo|URL)=>{
    const path=String(input);
    if(path.includes("view=files")) return resp({items:[{...row}],total:1});
    if(path.includes("/cloud-files/")) return resp({history:[]});
    return resp({total:variants.length,items:variants.map((variant,i)=>({...row,...variant,id:String(i)}))});
  });
  const first=mount();
  expect(await screen.findAllByText("old.mkv")).toHaveLength(variants.length);
  expect(screen.queryByRole("button",{name:"保留文件"})).toBeNull();
  expect(screen.queryByRole("button",{name:"恢复旧版"})).toBeNull();
  first.unmount();mount("files");
  fireEvent.click(await screen.findByRole("button",{name:"查看文件详情"}));
  expect(screen.getByText("未知")).toBeInTheDocument();
  expect(screen.queryByText("0 项")).toBeNull();
});

it("恢复前能取消；提交断线后刷新只查原回执并定位准确记录",async()=>{
  const posts:{url:string;operationId:string;version:number}[]=[];
  let committed=false;
  vi.stubGlobal("fetch",async(input:RequestInfo|URL,init?:RequestInit)=>{
    const url=String(input);
    if(init?.method==="POST"){
      posts.push({url,...JSON.parse(String(init.body))});
      committed=true;
      throw new Error("response lost");
    }
    if(url.includes("/operations/")){
      expect(url).toContain("/old/operations/"+posts[0].operationId+"?decision=restore&version=1");
      return resp({entry:{...row,state:"restoring",mediaId:"asset:root:movie:13"},
        result:committed?{id:"exact-run",version:2}:null});
    }
    return resp({items:[committed?{...row,version:2,canRestore:false,canKeep:false,state:"restoring"}:row],total:1});
  });
  const page=mount();
  fireEvent.click(await screen.findByRole("button",{name:"恢复旧版"}));
  let dialog=screen.getByRole("dialog");
  expect(within(dialog).getByText(/A.strm.*暂停.*不删除文件/)).toBeInTheDocument();
  fireEvent.click(within(dialog).getByRole("button",{name:"取消"}));
  expect(posts).toHaveLength(0);
  fireEvent.click(screen.getByRole("button",{name:"恢复旧版"}));
  dialog=screen.getByRole("dialog");
  fireEvent.click(within(dialog).getByRole("button",{name:"恢复旧版"}));
  expect(await screen.findByRole("link",{name:"查看这次恢复记录"})).toHaveAttribute("href","/library/upgrades?view=upgrade-runs&run=exact-run");
  expect(screen.getByText(/恢复请求已受理。/)).toHaveTextContent("恢复中");
  const address=screen.getByTestId("url").textContent!;
  expect(posts).toHaveLength(1);
  expect(posts[0].url).toBe("/api/v1/recycle-entries/old/restore");
  page.unmount();mount("recycle","/resources"+address);
  fireEvent.click(await screen.findByRole("button",{name:"核对本次结果"}));
  await screen.findByRole("link",{name:"返回作品"});
  expect(posts).toHaveLength(1);
  await waitFor(()=>expect(screen.queryByRole("button",{name:"恢复旧版"})).toBeNull());
});

it("历史恢复仅登记过状态，不显示成功、不引导用户再次执行",async()=>{
  vi.stubGlobal("fetch",async(input:RequestInfo|URL,init?:RequestInit)=>{
    expect(init?.method ?? "GET").toBe("GET");
    if(String(input).includes("/operations/"))return resp({entry:{id:"old",state:"legacy_unverified"},result:null});
    return resp({items:[{...row,version:2,state:"legacy_unverified",canKeep:false,canRestore:false}],total:1});
  });
  mount("recycle","/resources?view=recycle&entry=old&op=sample&decision=restore&rev=1");
  expect(await screen.findByText("旧操作没有文件回执，未确认恢复或回收。")).toBeInTheDocument();
  expect(screen.queryByText(/恢复请求已受理/)).toBeNull();
  expect(screen.queryByRole("link",{name:"查看这次恢复记录"})).toBeNull();
  expect(screen.queryByRole("button",{name:"恢复旧版"})).toBeNull();
});

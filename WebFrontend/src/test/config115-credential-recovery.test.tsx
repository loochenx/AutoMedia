import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { ConfigurationPage } from "@/features/system/pages/ConfigurationPage";
import { SettingsEditor } from "@/features/system/config/persistent/SettingsEditor";
import { readSettings, revisioned, type Snapshot, useSettingsQuery } from "@/features/system/config/persistent/model";

afterEach(()=>{cleanup();vi.unstubAllGlobals();});
const field=(configured:boolean) => ({state:"stored", source:"legacy-env", sensitive:true, configured, supported:true, editable:false, restartRequired:false});
const snapshot=(config:Record<string,unknown>) => ({
  revision:1,effectiveRevision:1,restartRequiredKeys:[], portableKeys:[], fields:{...config,
    localMediaRoot:{...field(true), sensitive:false,editable:true,value:"/base"}},
});
function OtherEditor(){
  const query=useSettingsQuery();
  return revisioned(query.data) ? <SettingsEditor section="paths" snapshot={query.data as Snapshot}/> : null;
}
it.each([
  {response:snapshot({}),hold:false},
  {response:snapshot({pan115Cookie:{...field(false),configured:"not-a-boolean"}}),hold:true},
  {response:{},hold:true}, {response:null,hold:true},
  {response:[],hold:true}, {response:{tempDir:"/legacy"},hold:true},
])("凭据未核实不推断为未配置；局部读取失败不覆盖别处草稿，恢复后区分真/假 %#",async ({response:invalid,hold})=>{
  let data:unknown=snapshot({});
  const reads:string[]=[];
  let release: (()=>void)|undefined;
  vi.stubGlobal("fetch",vi.fn(async (url:string,options?:RequestInit)=>{
    const path=String(url); reads.push((options?.method??"GET")+" "+path);
    if (release === undefined && path.endsWith("/settings") && hold && reads.length>=3) {
      // The explicitly delayed response tests coalescing repeated click attempts.
      await new Promise<void>(resolve=>{ release=resolve; });
    }
    return new Response(JSON.stringify(path.endsWith("/settings") ? data : []),{headers:{"Content-Type":"application/json"}});
  }));
  const client=new QueryClient({defaultOptions:{queries:{retry:false}}});
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/system/config/115?return=maintenance&operation=local.check"]}>
    <Routes><Route path="/system/config/:tab" element={<><ConfigurationPage/><OtherEditor/></>}/></Routes>
  </MemoryRouter></QueryClientProvider>);
  expect(await screen.findByText("登录凭据：未核实")).toBeInTheDocument();
  expect(screen.queryByText("登录凭据：未配置")).toBeNull();
  expect(screen.queryByText("登录凭据：已配置")).toBeNull();
  const dirty=await screen.findByRole("textbox",{name:"NAS 本地根目录"});
  fireEvent.change(dirty,{target:{value:"/draft"}});
  // No provider query is started for a credential missing from the snapshot.
  expect(reads).toEqual(["GET /api/v1/settings"]);
  const read=()=>screen.getByRole("button",{name:"重新读取配置"});
  data=invalid;
  fireEvent.click(read());
  await waitFor(()=>expect(reads).toHaveLength(2));
  await waitFor(()=>expect(read()).toBeEnabled());
  expect(screen.getByText("登录凭据：未核实")).toBeInTheDocument();
  expect(dirty).toHaveValue("/draft");
  expect(client.getQueryData(["settings"])).toEqual(snapshot({}));
  expect(reads).toEqual(["GET /api/v1/settings","GET /api/v1/settings"]);
  expect(screen.queryByText("暂无网盘")).toBeNull();
  data=snapshot({pan115Cookie:field(false)});
  fireEvent.click(read());
  if(hold){
    await waitFor(()=>expect(read()).toBeDisabled());
    fireEvent.click(read());
    expect(reads).toHaveLength(3);
    release!();
  }
  expect(await screen.findByText("登录凭据：未配置")).toBeInTheDocument();
  expect(dirty).toHaveValue("/draft");
  expect(reads).toEqual(expect.arrayContaining(["GET /api/v1/drives","GET /api/v1/drives/115/risk-status"]));
  expect(reads.every(value=>value.startsWith("GET "))).toBe(true);
  data=snapshot({pan115Cookie:field(true)});
  await client.refetchQueries({queryKey:["settings"]});
  expect(await screen.findByText("登录凭据：已配置")).toBeInTheDocument();
  expect(dirty).toHaveValue("/draft");
});
it.each([snapshot({pan115Cookie:{...field(false),configured:null}}),{},null,[],{items:[]},{tempDir:7},{restartRequiredKeys:[]}])(
"首个无效配置禁止回落旧概念，只能重新读取并恢复 %#",async(initial)=>{
  let valid=false;
  const calls:string[]=[];
  vi.stubGlobal("fetch",vi.fn(async(url:string,init?:RequestInit)=>{
    calls.push((init?.method??"GET")+" "+url);
    return new Response(JSON.stringify(String(url).endsWith("/settings")?
      (valid?snapshot({pan115Cookie:field(true)}):initial):[]),{headers:{"Content-Type":"application/json"}});
  }));
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><MemoryRouter initialEntries={["/system/config/115"]}>
    <Routes><Route path="/system/config/:tab" element={<ConfigurationPage/>}/></Routes>
  </MemoryRouter></QueryClientProvider>);
  expect(await screen.findByText("登录凭据：未核实")).toBeInTheDocument();
  expect(screen.queryByText("登录凭据：未配置")).toBeNull();
  expect(calls).toEqual(["GET /api/v1/settings"]);
  valid=true;
  fireEvent.click(screen.getByRole("button",{name:"重新读取配置"}));
  expect(await screen.findByText("登录凭据：已配置")).toBeInTheDocument();
  expect(calls.filter(c=>c==="GET /api/v1/settings")).toHaveLength(2);
  expect(calls.every(c=>c.startsWith("GET "))).toBe(true);
});

it("真实旧版字段可读取；一旦已读修订版，同一客户端即使缓存清空也禁止降级", async()=>{
  let payload:unknown={tempDir:"",tmdbUseProxy:false};
  const client=new QueryClient(), signal=new AbortController().signal;
  vi.stubGlobal("fetch",vi.fn(async()=>new Response(JSON.stringify(payload),{headers:{"Content-Type":"application/json"}})));
  expect(await readSettings(client,signal)).toEqual(payload);
  payload=snapshot({pan115Cookie:field(true)});
  expect(await readSettings(client,signal)).toEqual(payload);
  client.clear();
  payload={tempDir:"/legacy",tmdbUseProxy:false};
  await expect(readSettings(client,signal)).rejects.toThrow("配置数据不完整");
  expect(await readSettings(new QueryClient(),signal)).toEqual(payload);
  const partialClient=new QueryClient();
  payload={revision:2,fields:null};
  await expect(readSettings(partialClient,signal)).rejects.toThrow("配置数据不完整");
  payload={tempDir:"/legacy"};
  await expect(readSettings(partialClient,signal)).rejects.toThrow("配置数据不完整");
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { ConfigurationPage } from "@/features/system/pages/ConfigurationPage";
import { SettingsEditor } from "@/features/system/config/persistent/SettingsEditor";
import { revisioned, type Snapshot, useSettingsQuery } from "@/features/system/config/persistent/model";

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
it.each([undefined, {pan115Cookie:{...field(false),configured:"not-a-boolean"}}] as const)("凭据未核实不推断为未配置；局部读取失败不覆盖别处草稿，恢复后区分真/假 %#",async (invalid)=>{
  let data:unknown=snapshot({});
  const reads:string[]=[];
  let release: (()=>void)|undefined;
  vi.stubGlobal("fetch",vi.fn(async (url:string,options?:RequestInit)=>{
    const path=String(url); reads.push((options?.method??"GET")+" "+path);
    if (release === undefined && path.endsWith("/settings") && invalid && reads.length>=3) {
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
  if (invalid) data=snapshot(invalid);
  fireEvent.click(read());
  await waitFor(()=>expect(reads).toHaveLength(2));
  await waitFor(()=>expect(read()).toBeEnabled());
  expect(screen.getByText("登录凭据：未核实")).toBeInTheDocument();
  expect(dirty).toHaveValue("/draft");
  data=snapshot({pan115Cookie:field(false)});
  fireEvent.click(read());
  if(invalid){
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
it("首个畸形 revisioned 配置禁止回落旧概念，只能重新读取并恢复",async()=>{
  let valid=false;
  const calls:string[]=[];
  vi.stubGlobal("fetch",vi.fn(async(url:string,init?:RequestInit)=>{
    calls.push((init?.method??"GET")+" "+url);
    return new Response(JSON.stringify(String(url).endsWith("/settings")?
      snapshot({pan115Cookie:valid?field(true):{...field(false),configured:null}}):[]),{headers:{"Content-Type":"application/json"}});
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

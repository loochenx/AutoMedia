import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DisabledRecovery, useDisabledRecovery } from "../features/system/config/DisabledRecovery";

function Plans({group = "operation_schedule"}: {group?: "operation_schedule"|"inventory_schedule"|"telegram_channels"|"external_sources"}) {
  return <DisabledRecovery group={group} list={useDisabledRecovery(group)} />;
}

afterEach(()=>{cleanup();vi.unstubAllGlobals();});
it("旧计划保留原频率，修改名称不启用计划", async()=>{
  let title="资源刷新"; const changes: unknown[]=[];
  vi.stubGlobal("fetch", vi.fn(async (_url: RequestInfo|URL, init?: RequestInit)=>{
    if(init?.method==="PATCH"){const p=JSON.parse(String(init.body));changes.push(p);title=p.title;return new Response(JSON.stringify({}), {headers:{"content-type":"application/json"}});}
    return new Response(JSON.stringify([{id:"1".repeat(64),group:"operation_schedule",title,editVersion:1,cron:"15 */12 * * *",zone:"Asia/Shanghai"}]), {headers:{"content-type":"application/json"}});
  }));
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><Plans /></QueryClientProvider>);
  fireEvent.click(await screen.findByText("旧版停用计划 · 1"));
  expect(screen.getByText("15 */12 * * * · Asia/Shanghai")).toBeInTheDocument();
  expect(screen.queryByRole("button",{name:"启用"})).toBeNull();
  fireEvent.click(screen.getByRole("button",{name:"修改名称：资源刷新"}));
  fireEvent.change(screen.getByLabelText("显示名称"),{target:{value:"旧资源计划"}});
  fireEvent.click(screen.getByRole("button",{name:"保存"}));
  await waitFor(()=>expect(screen.getByText("旧资源计划")).toBeInTheDocument());
  expect(changes).toEqual([{title:"旧资源计划",editVersion:1}]);
});

function respond(payload: unknown,status=200) {
  return new Response(JSON.stringify(payload),{status,headers:{"content-type":"application/json"}});
}
function mount(group: Parameters<typeof Plans>[0]["group"]) {
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><Plans group={group}/></QueryClientProvider>);
}
it("名称冲突后保留停用状态，重新编辑使用最新版本",async()=>{
  let title="旧来源", version=1;
  const changes: unknown[]=[];
  vi.stubGlobal("fetch",vi.fn(async (_url: RequestInfo|URL,init?: RequestInit)=>{
    if(init?.method==="PATCH"){
      const p=JSON.parse(String(init.body)); changes.push(p);
      if(changes.length===1){title="已修改来源";version=2;return respond({detail:"名称已变更"},409);}
      title=p.title;version++;return respond({});
    }
    return respond([{id:"2".repeat(64),group:"external_sources",title,editVersion:version}]);
  }));
  mount("external_sources");
  fireEvent.click(await screen.findByText("旧版停用来源 · 1"));
  fireEvent.click(screen.getByRole("button",{name:"修改名称：旧来源"}));
  fireEvent.change(screen.getByLabelText("显示名称"),{target:{value:"第一次编辑"}});
  fireEvent.click(screen.getByRole("button",{name:"保存"}));
  await screen.findByRole("alert");
  expect(screen.getByRole("button",{name:"保存"})).toBeDisabled();
  fireEvent.click(screen.getByRole("button",{name:"取消"}));
  fireEvent.click(await screen.findByRole("button",{name:"修改名称：已修改来源"}));
  fireEvent.change(screen.getByLabelText("显示名称"),{target:{value:"最终名称"}});
  fireEvent.click(screen.getByRole("button",{name:"保存"}));
  expect(await screen.findByText("最终名称")).toBeInTheDocument();
  expect(screen.getByText("已停用")).toBeInTheDocument();
  expect(changes).toEqual([{title:"第一次编辑",editVersion:1},{title:"最终名称",editVersion:2}]);
});
it("19 个频道仅展示旧名称和停用、不提供启用操作",async()=>{
  const rows=Array.from({length:19},(_,i)=>({id:String(i).padStart(64,"0"),title:`旧频道 ${i+1}`,group:"telegram_channels",editVersion:1}));
  vi.stubGlobal("fetch",vi.fn(async()=>respond(rows)));
  mount("telegram_channels");
  fireEvent.click(await screen.findByText("旧版停用频道 · 19"));
  expect(screen.getAllByText("已停用")).toHaveLength(19);
  expect(screen.queryByRole("button",{name:"启用"})).toBeNull();
});
it("扫描原间隔可核对且不可直接执行",async()=>{
  vi.stubGlobal("fetch",vi.fn(async()=>respond([{id:"3".repeat(64),title:"旧扫描",group:"inventory_schedule",editVersion:1,intervalSeconds:900}])));
  mount("inventory_schedule");
  fireEvent.click(await screen.findByText("旧版停用扫描 · 1"));
  expect(screen.getByText("每 900 秒")).toBeInTheDocument();
  expect(screen.queryByRole("button",{name:"执行"})).toBeNull();
});

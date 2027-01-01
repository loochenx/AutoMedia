import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach,expect,it,vi } from "vitest";
import UpgradePage from "../features/upgrades/pages/UpgradePage";

const assets=[{id:"asset",path:"剧集/测试剧/Season 1/测试.strm",ownership:"system",
  identity:{kind:"tv",tmdb_id:13,season:1}}];
const rule={id:"rule-a",version:1,enabled:1,policy:{kind:"tv",tmdbId:13,season:1,resolution:2160,hours:24}};
function Address(){return <span data-testid="address">{useLocation().search}</span>;}
function open(search:string) {
  return render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}>
    <MemoryRouter initialEntries={["/library/upgrades"+search]}><Address/><UpgradePage/></MemoryRouter>
  </QueryClientProvider>);
}
afterEach(()=>{cleanup();vi.unstubAllGlobals();});
it("立即检查丢回执后只读核对同一请求；刷新和打开本次结果不重复检查",async()=>{
  const commands:string[]=[];const reads:string[]=[];
  vi.stubGlobal("fetch",async(url:string,init:RequestInit)=>{
    const u=new URL(url,"http://local");const path=u.pathname;
    if(init.method==="POST"){commands.push(JSON.parse(String(init.body)).operationId);throw new TypeError("断线");}
    reads.push(path);
    if(path.endsWith("/upgrade-capabilities"))return Response.json({});
    if(path.endsWith("/upgrade-assets"))return Response.json(assets);
    if(path.endsWith("/upgrade-rules"))return Response.json([rule]);
    if(path.endsWith("/upgrade-runs/page"))return Response.json({items:[],total:0,newer:null,older:null});
    if(path.endsWith("/checks/"+commands[0]))return Response.json({state:"checked",runId:"original-run",executionRunId:null});
    if(path.endsWith("/upgrade-runs/original-run"))return Response.json({id:"original-run",state:"preview",items:[],writesEnabled:false});
    throw Error("unexpected "+url);
  });
  const page=open("?view=upgrade-rules");
  fireEvent.click(await screen.findByRole("button",{name:"立即检查"}));
  await screen.findByRole("button",{name:"查看本次结果"});
  expect(commands).toHaveLength(1);
  const address=screen.getByTestId("address").textContent!;
  expect(new URLSearchParams(address).get("check")).toBe(commands[0]);
  page.unmount();open(address);
  fireEvent.click(await screen.findByRole("button",{name:"查看本次结果"}));
  await screen.findByText("当前仅可核对候选，替换已暂停。");
  expect(reads.filter(r=>r.endsWith("/checks/"+commands[0]))).toHaveLength(2);
  expect(commands).toHaveLength(1);
});
it("打开指定规则的历史时不拉整库；返回页沿保留，筛选不混入其他规则",async()=>{
  const requests:string[]=[];
  vi.stubGlobal("fetch",async(url:string,init:RequestInit)=>{
    expect(init.method).not.toBe("POST");
    const u=new URL(url,"http://local");requests.push(u.pathname);
    if(u.pathname.endsWith("/upgrade-runs/r2"))return Response.json({id:"r2",state:"superseded",items:[],writesEnabled:false});
    expect(u.pathname).toBe("/api/v1/upgrade-runs/page");expect(u.searchParams.get("ruleId")).toBe("rule-a");
    const second=u.searchParams.has("edge");if(second) expect(u.searchParams.get("edge")).toBe("r1");
    return Response.json({items:[{id:second?"r2":"r1",ruleId:"rule-a",kind:"tv",tmdbId:13,title:second?"第二页":"第一页",
      createdAt:"2026-12-17T00:00:00Z",season:1,state:"preview",items:1,delivered:0,skipped:0,review:0,uncertain:0}],total:31,
      newer:second?"r2":null,older:second?null:"r1"});
  });
  open("?view=upgrade-runs&rule=rule-a");
  fireEvent.click(await screen.findByRole("button",{name:"下一页"}));await screen.findByText("第二页");
  fireEvent.click(screen.getByRole("button",{name:"查看计划"}));
  await screen.findByText("已被新结果替代 · 0 项");
  fireEvent.click(screen.getByRole("button",{name:"执行记录"}));
  await screen.findByText("第二页");
  expect(new URLSearchParams(screen.getByTestId("address").textContent!).get("edge")).toBe("r1");
  expect(requests.some(r=>r.endsWith("/upgrade-assets"))).toBe(false);
});

it("单项详情不能冒充计划列表提供错误的计划入口",async()=>{
  vi.stubGlobal("fetch",async()=>Response.json({id:"real-run",state:"preview",items:[{id:"item-id",path:"旧文件"}]}));
  open("?view=upgrade-runs");
  await screen.findByText("记录返回格式无效");
  expect(screen.queryByRole("button",{name:"查看计划"})).not.toBeInTheDocument();
});

it("长期规则只取规则清单，不把旧资源记录当成可操作的规则或计划",async()=>{
  const reads:string[]=[];
  vi.stubGlobal("fetch",async(url:string,init:RequestInit)=>{
    expect(init.method || "GET").toBe("GET");
    const u=new URL(url,"http://local");
    if(u.pathname==="/api/v1/upgrade-capabilities") return Response.json({});
    if(u.pathname==="/api/v1/upgrade-assets") return Response.json(assets);
    if(u.pathname==="/api/v1/upgrade-rules"){
      reads.push(u.search);
      return Response.json([rule,{id:"old-batch",run_id:"unrelated",path:"old-file",files:3,tasks:4}]);
    }
    throw Error("unexpected "+url);
  });
  open("?view=upgrade-rules&offset=100");
  await screen.findByText("old-batch · 规则数据不完整");
  expect(reads).toEqual([""]);
  expect(screen.getAllByRole("button",{name:"编辑规则"})).toHaveLength(1);
  expect(screen.getByRole("button",{name:"查看规则记录"})).toBeInTheDocument();
  expect(screen.queryByRole("button",{name:"查看计划"})).not.toBeInTheDocument();
  expect(screen.queryByText("old-file")).not.toBeInTheDocument();
});

it("没有绑定能力时，有回执也不展示授权或归属登记按钮",async()=>{
  vi.stubGlobal("fetch",async(input:RequestInfo|URL)=>{
    const path=String(input);
    if(path.includes("/upgrade-assets"))return Response.json([{...assets[0],versionId:"asset",bindingVersion:1,
      hasReceipt:true,canBind:false,ownership:"unknown"}]);
    if(path.includes("/upgrade-capabilities"))return Response.json({automaticAcquisition:false,automaticReplacement:false});
    return Response.json([]);
  });
  open("?view=upgrade-assets");
  fireEvent.change(await screen.findByLabelText("作品"),{target:{value:"tv-13"}});
  fireEvent.click(await screen.findByText("文件归属 · 1 项未核验"));
  await screen.findByText("有交付回执 · 归属未核验");
  expect(screen.queryByRole("button",{name:"恢复系统管理"})).toBeNull();
  expect(screen.queryByRole("button",{name:"登记个人文件"})).toBeNull();
});

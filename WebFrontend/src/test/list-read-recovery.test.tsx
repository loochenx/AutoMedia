import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { SubscriptionsPage } from "../features/subscriptions/pages/SubscriptionsPage";
import { ResourceStoragePage } from "../features/resources/pages/ResourceStoragePage";
import { configureApi } from "../api";
import { AuthProvider, useAuth } from "../features/auth/AuthContext";

const sample = { id: "row", title:"旧订阅", kind:"tv", season:1, enabled:true, status:"partial" };
const row = { id:"row", path:"/demo/旧文件.mkv", state:"protected", version:1, canKeep:true, canRestore:true };
const json = (data: unknown, status=200) => Response.json(data,{status});
const failed = (n: number) => json({detail:"读取错误 "+n}, n);
const pendingText = "更新失败，显示上次结果";
function mount(page: React.ReactNode, url = "/") {
  const client = new QueryClient({defaultOptions:{queries:{ retry:1, staleTime:30000}, mutations:{retry:false}}});
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[url]}>{page}</MemoryRouter></QueryClientProvider>);
  return client;
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); configureApi({csrf:null, onUnauthorized:()=>{}}); });

it.each([401, 403, 404])("订阅刷新 %s 清除访问资格；随后 503 不再显示旧记录", async status => {
  let code = 200;
  const calls = vi.fn(async () => code === 200 ? json([sample]) : failed(code));
  vi.stubGlobal("fetch", calls);
  const client = mount(<SubscriptionsPage/>);
  expect(await screen.findByText(sample.title)).toBeVisible();
  code = status;
  await act(() => client.invalidateQueries({queryKey:["subscriptions"]}));
  expect(await screen.findByText("读取错误 "+status)).toBeVisible();
  expect(client.getQueryData(["subscriptions",false])).toBeUndefined();
  expect(screen.queryByText(sample.title)).toBeNull();
  code = 503;
  fireEvent.click(screen.getByRole("button",{name:"重试"}));
  expect(await screen.findByText("读取错误 503")).toBeVisible();
  expect(screen.queryByText(sample.title)).toBeNull();
  expect(screen.queryByText(pendingText)).toBeNull();
  expect(calls).toHaveBeenCalledTimes(3);
});

it("首读失败时原位重试；恢复后仅相同筛选的暂态错误可退回最近一次读取", async () => {
  let code=503;
  const calls = vi.fn(async (_:RequestInfo|URL, init?:RequestInit) => {
    expect(init?.method ?? "GET").toBe("GET"); return code===200 ? json([sample]) : failed(code);
  });
  vi.stubGlobal("fetch", calls);
  const client=mount(<SubscriptionsPage/>);
  expect(await screen.findByText("读取错误 503")).toBeVisible();
  expect(screen.queryByText(pendingText)).toBeNull();
  code=200; fireEvent.click(screen.getByRole("button",{name:"重试"}));
  expect(await screen.findByText(sample.title)).toBeVisible();
  code=503; await act(() => client.invalidateQueries({queryKey:["subscriptions"]}));
  expect(await screen.findByText(pendingText)).toBeVisible();
  expect(screen.getByText(sample.title).closest(".poster-card")).toHaveAttribute("aria-disabled","true");
  expect(screen.queryByRole("link",{name:/旧订阅/})).toBeNull();
  fireEvent.change(screen.getByPlaceholderText("筛选我的订阅"),{target:{value:"旧"}});
  expect(await screen.findByText("读取错误 503")).toBeVisible();
  expect(screen.queryByText(sample.title)).toBeNull();
  expect(calls).toHaveBeenCalledTimes(3);
});

it("旧回收确认失效；重试双击只产生一个 GET，恢复后使用最新版本和能力", async () => {
  let fresh=false, count=0;
  const methods:string[]=[];
  let release: () => void = () => {};
  const wait = new Promise<void>(done => {release=done;});
  vi.stubGlobal("fetch",async (input:RequestInfo|URL,init?:RequestInit)=>{
    methods.push(init?.method ?? "GET");
    if (!String(input).includes("/storage/resources")) return json({});
    count++;
    if(count===1) return json({items:[row],total:1});
    if(!fresh) return failed(503);
    await wait;
    return json({items:[{...row,version:2,canRestore:false}],total:1});
  });
  const client=mount(<ResourceStoragePage view="recycle"/>);
  fireEvent.click(await screen.findByRole("button",{name:"恢复旧版"}));
  const old = within(screen.getByRole("dialog")).getByRole("button",{name:"恢复旧版"});
  await act(() => client.invalidateQueries({queryKey:["resource-storage"]}));
  expect(await screen.findByText(pendingText)).toBeVisible();
  expect(screen.queryByRole("dialog")).toBeNull();
  fireEvent.click(old);
  expect(screen.getByRole("button",{name:"恢复旧版"})).toBeDisabled();
  fresh=true;
  const retry=screen.getByRole("button",{name:"重试"});
  fireEvent.click(retry); fireEvent.click(retry);
  act(release);
  await waitFor(()=>expect(screen.queryByText(pendingText)).toBeNull());
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByRole("button",{name:"恢复旧版"})).toBeNull();
  expect(screen.getByRole("button",{name:"保留文件"})).toBeEnabled();
  expect(count).toBe(3);
  expect(methods.every(m=>m==="GET")).toBe(true);
});

it("未渲染新状态前，确认也必须检查当前 query 的状态及版本", async () => {
  const methods:string[]=[];
  vi.stubGlobal("fetch",async (_input:RequestInfo|URL,init?:RequestInit)=>{
    methods.push(init?.method ?? "GET"); return json({items:[row],total:1});
  });
  const client=mount(<ResourceStoragePage view="recycle"/>);
  fireEvent.click(await screen.findByRole("button",{name:"保留文件"}));
  const confirm=within(screen.getByRole("dialog")).getByRole("button",{name:"保留原文件"});
  act(()=>{
    client.setQueriesData({queryKey:["resource-storage"]}, () => ({items:[{...row,version:2}],total:1}));
    confirm.click();
  });
  expect(methods.every(m=>m==="GET")).toBe(true);
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("另一标签切换账号时立即隐藏工作区，且新会话首读 503 不得复用旧记录", async () => {
  let account="before";
  let release:()=>void=()=>{};
  const wait=new Promise<void>(done=>{release=done;});
  vi.stubGlobal("fetch",async (input:RequestInfo|URL)=>{
    if (String(input).includes("/auth/session")) {
      if(account==="after") await wait;
      return json({authenticated:true,csrfToken:account});
    }
    return account==="before" ? json([sample]) : failed(503);
  });
  function Workspace() {const auth=useAuth();return auth.authenticated && !auth.loading ? <SubscriptionsPage/> : <p>正在验证账号</p>;}
  const client=mount(<AuthProvider><Workspace/></AuthProvider>);
  expect(await screen.findByText(sample.title)).toBeVisible();
  account="after";
  act(()=>window.dispatchEvent(new StorageEvent("storage",{key:"automedia.auth.changed",newValue:"now"})));
  expect(await screen.findByText("正在验证账号")).toBeVisible();
  expect(screen.queryByText(sample.title)).toBeNull();
  expect(client.getQueryData(["subscriptions",false])).toBeUndefined();
  act(release);
  expect(await screen.findByText("读取错误 503")).toBeVisible();
  expect(screen.queryByText(sample.title)).toBeNull();
  expect(screen.queryByText(pendingText)).toBeNull();
});

it("服务器会话令牌已变更即使没有其他标签通知，也须清理旧缓存再挂载", async () => {
  let token="before";
  let count=0;
  vi.stubGlobal("fetch",async (input:RequestInfo|URL)=>{
    if(String(input).includes("/auth/session")) return json({authenticated:true,csrfToken:token});
    count++;
    return token==="before" ? json([sample]) : failed(503);
  });
  function Workspace(){const auth=useAuth();return auth.authenticated && !auth.loading ? <SubscriptionsPage/> : null;}
  const client=mount(<AuthProvider><Workspace/></AuthProvider>);
  expect(await screen.findByText(sample.title)).toBeVisible();
  token="after";
  act(()=>window.dispatchEvent(new Event("automedia:refresh-session")));
  expect(await screen.findByText("读取错误 503")).toBeVisible();
  expect(screen.queryByText(sample.title)).toBeNull();
  expect(screen.queryByText(pendingText)).toBeNull();
  expect(client.getQueryData(["subscriptions",false])).toBeUndefined();
  expect(count).toBe(2);
});

it("编辑分页搜索时不请求上一词第一页，也不显示旧选择", async () => {
  const calls:string[]=[];
  vi.stubGlobal("fetch",async (input:RequestInfo|URL)=>{
    const path=String(input); calls.push(path);
    return path.includes("query=A") ? json({items:[row],total:51}) : failed(503);
  });
  mount(<ResourceStoragePage view="files"/>,"/resources/files?query=A&offset=50");
  expect(await screen.findByText("旧文件.mkv")).toBeVisible();
  fireEvent.change(screen.getByRole("searchbox"),{target:{value:"B"}});
  expect(screen.queryByText("旧文件.mkv")).toBeNull();
  expect(await screen.findByText("读取错误 503")).toBeVisible();
  const reqs=calls.filter(url=>url.includes("/storage/resources?")).map(url=>new URL(url,"http://local").searchParams);
  expect(reqs.map(p=>[p.get("query"),p.get("offset")])).toEqual([["A","50"],["B","0"]]);
});

it("文件详情拒绝权限后不显示旧标题、路径或访问记录，重试不触发额外的云端操作", async ()=>{
  let status=200;
  const calls:string[]=[];
  vi.stubGlobal("fetch",async (input:RequestInfo|URL,init?:RequestInit)=>{
    const url=String(input);
    calls.push((init?.method ?? "GET")+" "+url);
    if(url.includes("/cloud-files/")) return status===200 ? json({history:[{path:"/fixture/此前路径",observed_at:"2026-12-01"}]}) : failed(status);
    return json({items:[row],total:1});
  });
  const client=mount(<ResourceStoragePage view="files"/>);
  fireEvent.click(await screen.findByRole("button",{name:"查看文件详情"}));
  expect(await screen.findByText("/fixture/此前路径")).toBeVisible();
  status=403;
  await act(()=>client.invalidateQueries({queryKey:["resource-storage-file"]}));
  const dialog=await screen.findByRole("dialog",{name:"文件详情"});
  expect(within(dialog).queryByText(row.path!)).toBeNull();
  expect(within(dialog).queryByText("/fixture/此前路径")).toBeNull();
  status=503; fireEvent.click(within(dialog).getByRole("button",{name:"重试"}));
  expect(await within(dialog).findByText("读取错误 503")).toBeVisible();
  expect(within(dialog).queryByText("/fixture/此前路径")).toBeNull();
  expect(calls.filter(v=>v.includes("/cloud-files/"))).toHaveLength(3);
  expect(calls.every(v=>v.startsWith("GET "))).toBe(true);
});

it("网关返回 HTTP 200 登录页不算成功，不显示先前的可信行", async () => {
  let loginPage=false;
  vi.stubGlobal("fetch",async () => loginPage ? new Response("<html>Login</html>",{headers:{"Content-Type":"text/html"}})
    : json([sample]));
  const client=mount(<SubscriptionsPage/>);
  expect(await screen.findByText(sample.title)).toBeVisible();
  loginPage=true;
  await act(()=>client.invalidateQueries({queryKey:["subscriptions"]}));
  expect(await screen.findByText("未能读取订阅列表")).toBeVisible();
  expect(screen.queryByText(sample.title)).toBeNull();
  expect(client.getQueryData(["subscriptions",false])).toBeUndefined();
});

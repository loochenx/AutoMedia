import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TempImportPage } from "../features/temp-import/pages/TempImportPage";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function Location() {
  const { search } = useLocation();
  return <p data-testid="search">{search}</p>;
}

function setup(entry: string, endpoint: (url: string) => unknown) {
  const calls: { url: string; method: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, method: init?.method || "GET", body: init?.body ? JSON.parse(init.body as string) : null });
    return Response.json(endpoint(url));
  }));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={[entry]}><TempImportPage /><Location /></MemoryRouter>
  </QueryClientProvider>);
  return calls;
}

it("先明确扫描和自动入库影响，确认后从原地址查这次作业", async () => {
  const calls = setup("/library/import", (url) => {
    if (url.endsWith("/settings")) return { tempDir: "/TempTest" };
    if (url.endsWith("/runs/latest")) return null;
    if (url.endsWith("/sources")) return {root:"/TempTest/人工入库",sampleFolders:1,sampleFiles:0,total:1,partial:false,startFresh:false,scopeToken:"signed-test"};
    if (url.endsWith("/runs")) return { jobId: "new-run" };
    if (url.endsWith("/runs/new-run")) return { runId: "new-run", state: "succeeded",
      directories: { done: 5, total: 5 }, counts: { queued: 2, imported: 1, failed: 1 } };
    return { total: 0, offset: 0, items: [] };
  });
  await screen.findByText("/TempTest/人工入库");
  fireEvent.click(screen.getByRole("button", { name: /^检查入库范围$/ }));
  const dialog = within(await screen.findByRole("dialog"));
  expect(dialog.getByText(/扫描 \/TempTest\/人工入库/)).toBeTruthy();
  expect(dialog.getByText(/无冲突的文件会自动入库/)).toBeTruthy();
  expect(dialog.getByText(/不会覆盖或回收文件/)).toBeVisible();
  expect(calls.filter(({method}) => method === "POST")).toEqual([]);
  expect(dialog.getByRole("button", { name: "开始扫描并入库" })).toBeDisabled();
  fireEvent.click(dialog.getByRole("button",{name:"仅读取一级目录"}));
  await waitFor(() => expect(dialog.getByRole("button",{name:"开始扫描并入库"})).toBeEnabled());
  fireEvent.click(dialog.getByRole("button", { name: "开始扫描并入库" }));
  await waitFor(() => expect(screen.getByTestId("search").textContent).toContain("run=new-run"));
  expect(await screen.findByText("扫描完成", { exact: true })).toBeTruthy();
  expect(screen.getByText(/已入库 1 组.*失败 1 组.*2 组入库中/)).toBeTruthy();
  expect(calls.filter(({method}) => method === "POST")).toEqual([expect.objectContaining({body:{scopeToken:"signed-test",startFresh:false}})]);
});

it("深链接恢复原分组，缺少当前原文件证据时没有入库或替换入口", async () => {
  const selection = { tmdbId: 1, kind: "movie", title: "唯一作品", category: "电影" };
  const source = { name: "source.mkv", path: "/TempTest/人工入库/source.mkv", size: 10 };
  const group = { groupId: "g-1", folder: "待入库", query: "唯一作品", status: "recycle", fileCount: 1, revision: 1, selection,
    candidates: [], files: [{ fileId: "f-1", source, status: "ready", sameEpisode: [], recycle: [] }] };
  const calls = setup("/library/import?run=old-run&group=g-1", url => {
    if (url.endsWith("/settings")) return { tempDir: "/TempTest" };
    if (url.endsWith("/runs/latest")) return { runId: "new-run" };
    if (url.endsWith("/runs/old-run")) return { runId: "old-run", state: "succeeded" };
    if (url.includes("/groups?")) return { items: [], total: 0, offset: 0 };
    if (url.endsWith("/import")) return { requiresConfirmation: true, token: "legacy", conflict: { selection, recycle: true,
      files: [{ fileId: "f-1", source, target: "/Media/source.mkv", toRecycle: ["/Media/old.mkv"], sameEpisode: [] }] } };
    return group;
  });
  expect(await screen.findByText("此记录只读。")).toBeInTheDocument();
  expect(screen.queryByRole("button", {name:"本组入库"})).toBeNull();
  expect(screen.queryByRole("button", {name:"重试未执行项"})).toBeNull();
  expect(calls.every(call=>call.method==="GET")).toBe(true);
});

it.each([true,false])("仅在上次旧预演仍存在时显示历史入口：%s",async(exists)=>{
  window.localStorage.setItem("automedia.manual-temp-preview","prior-test");
  try {
    const calls=setup("/library/import",url=>url.includes("/previews/prior-test")
      ? exists ? {jobId:"prior-test",state:"succeeded",total:0,items:[]} : null
      : url.endsWith("/settings") ? {tempDir:"/test"} : null);
    await waitFor(()=>expect(calls.some(call=>call.url.includes("/previews/prior-test"))).toBe(true));
    if(exists) expect(await screen.findByRole("link",{name:"查看旧预演记录"})).toHaveAttribute("href","/library/import/history/prior-test");
    else expect(screen.queryByRole("link",{name:"查看旧预演记录"})).not.toBeInTheDocument();
    expect(calls.every(call=>call.method==="GET")).toBe(true);
  } finally { window.localStorage.removeItem("automedia.manual-temp-preview"); }
});

it("手动查看目录只读取一次；空目录或取消不提交入库", async () => {
  const calls = setup("/library/import",url=>url.endsWith("/settings") ? {tempDir:"/fixture"} :
    url.endsWith("/sources") ? {root:"/fixture/人工入库",sampleFolders:0,sampleFiles:0,total:0,partial:false,startFresh:false} : null);
  await screen.findByText("/fixture/人工入库");
  fireEvent.click(screen.getByRole("button",{name:"检查入库范围"}));
  const dialog = within(await screen.findByRole("dialog"));
  expect(calls.some(c=>c.url.endsWith("/sources"))).toBe(false);
  fireEvent.click(dialog.getByRole("button",{name:"仅读取一级目录"}));
  await dialog.findByText("此目录为空，没有待入库文件。");
  expect(dialog.getByRole("button",{name:"开始扫描并入库"})).toBeDisabled();
  fireEvent.click(dialog.getByRole("button",{name:"取消"}));
  expect(calls.filter(c=>c.url.endsWith("/sources"))).toHaveLength(1);
  expect(calls.every(c=>c.method==="GET")).toBe(true);
});

it("核对唯一文件后明确确认，带原版本与季集提交指定入库", async () => {
  const selection={tmdbId:7,kind:"tv",title:"Fixture",category:"剧集"};
  const group={groupId:"g",folder:"Fixture S01E01",query:"Fixture",status:"selection_required",fileCount:1,revision:42,canImport:true,canRetry:false,candidates:[],selection,files:[
    {fileId:"g",source:{name:"Fixture.S01E01.mkv",path:"/temp/fixture",size:100},season:1,episode:1,status:"selection_required",sameEpisode:[],recycle:[]}]};
  const calls=setup("/library/import?run=fixture-run&group=g",url=>{
    if(url.endsWith("/settings")) return {tempDir:"/temp"};
    if(url.endsWith("/runs/latest")||url.endsWith("/runs/fixture-run")) return {runId:"fixture-run",state:"succeeded",counts:{selection_required:1}};
    if(url.includes("/groups?")) return {items:[group],total:1,offset:0};
    if(url.endsWith("/import"))return {jobId:"actual-receipt",state:"queued"};
    return group;
  });
  fireEvent.click(await screen.findByRole("button",{name:"本组入库"}));
  expect(await screen.findByRole("dialog",{name:"核对指定文件"})).toHaveTextContent("Fixture.S01E01.mkv");
  expect(calls.every(call=>call.method==="GET")).toBe(true);
  fireEvent.click(screen.getByRole("button",{name:"确认入库"}));
  await waitFor(()=>expect(calls.filter(call=>call.method==="POST")).toEqual([expect.objectContaining({body:{revision:42,tmdbId:7,kind:"tv",season:1,episode:1,fileId:"g"}})]));
});

it("仅核对模式不自动入库", async () => {
  const calls=setup("/library/import",url=>url.endsWith("/settings")?{tempDir:"/fixture"}:
    url.endsWith("/sources")?{root:"/fixture/人工入库",sampleFiles:1,sampleFolders:0,total:1,scopeToken:"test",startFresh:false}:
    url.endsWith("/runs")?{jobId:"review-run"}:null);
  await screen.findByText("/fixture/人工入库");
  fireEvent.click(screen.getByRole("button",{name:"检查入库范围"}));
  const dialog=within(await screen.findByRole("dialog"));
  fireEvent.click(dialog.getByRole("button",{name:"仅读取一级目录"}));
  await waitFor(()=>expect(dialog.getByRole("button",{name:"先核对再入库"})).toBeEnabled());
  fireEvent.click(dialog.getByRole("button",{name:"先核对再入库"}));
  await waitFor(()=>expect(calls.some(c=>c.method==="POST"&&JSON.stringify(c.body)===JSON.stringify({scopeToken:"test",startFresh:true,reviewOnly:true}))).toBe(true));
});

it("模糊文件可纠错到主/别名编号，确认前不提交入库",async()=>{
  const group={groupId:"g",folder:"unknown.mkv",query:"unknown",status:"selection_required",fileCount:1,revision:42,canChoose:true,canImport:false,
    options:[{subscriptionId:"sub",title:"Fixture",kind:"tv",tmdbId:7,season:1}],candidates:[],files:[{fileId:"g",source:{name:"unknown.mkv",path:"/temp/unknown.mkv",size:100}}]};
  const calls=setup("/library/import?run=fixture-run&group=g",url=>{
    if(url.endsWith("/settings"))return {tempDir:"/temp"};
    if(url.endsWith("/runs/latest")||url.endsWith("/runs/fixture-run"))return {runId:"fixture-run",state:"succeeded",counts:{selection_required:1}};
    if(url.includes("/groups?"))return {items:[group],total:1,offset:0};
    if(url.endsWith("/plan"))return {planToken:"review-token",fileName:"unknown.mkv",targetTitle:"Fixture",season:1,episode:2,tmdbId:7};
    if(url.endsWith("/import"))return {jobId:"new-job",state:"queued"};
    return group;
  });
  fireEvent.change(await screen.findByLabelText("目标订阅"),{target:{value:"sub"}});
  fireEvent.change(screen.getByLabelText("TMDB 编号"),{target:{value:"77"}});
  fireEvent.change(screen.getByLabelText("集"),{target:{value:"8"}});
  fireEvent.click(screen.getByRole("button",{name:"核对入库目标"}));
  const dialog=within(await screen.findByRole("dialog",{name:"核对文件与目标"}));
  expect(dialog.getByText(/unknown.mkv.*Fixture.*S1E2/)).toBeInTheDocument();
  expect(calls.filter(c=>c.method==="POST")).toEqual([expect.objectContaining({body:{revision:42,fileId:"g",subscriptionId:"sub",kind:"tv",tmdbId:77,season:1,episode:8,retry:false}})]);
  fireEvent.click(dialog.getByRole("button",{name:"确认入库"}));
  await waitFor(()=>expect(calls.filter(c=>c.method==="POST")).toHaveLength(2));
  expect(calls.at(-1)?.body === null || calls.some(c=>c.url.endsWith("/import")&&JSON.stringify(c.body)===JSON.stringify({planToken:"review-token"}))).toBe(true);
});

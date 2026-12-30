import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { JobReceipt, useJobReceipt } from "../features/jobs/components/JobReceipt";

type FixtureOptions = { response?: Promise<{jobId: string; jobIds?: string[]}>; next?: string; scopeKeys?: string[] };

function Fixture({ response, next, scopeKeys = [] }: FixtureOptions) {
  const {jobId, jobIds, record}=useJobReceipt(...scopeKeys);
  const location=useLocation();
  const navigate=useNavigate();
  return <>
    <button onClick={()=>{
      if (response) void response.then(record);
      else record({jobId:"job:accepted-1"});
    }}>模拟回执</button>
    {next && <button onClick={() => navigate(next)}>换页</button>}
    <span data-testid="all-receipts">{jobIds.join(",")}</span>
    <span data-testid="address">{location.search}</span>
    <span data-testid="path">{location.pathname}</span>
    <JobReceipt jobId={jobId} />
  </>;
}

function open(entry: string, options: FixtureOptions = {}) {
  return render(<QueryClientProvider client={new QueryClient()}>
    <MemoryRouter initialEntries={[entry]}><Fixture {...options} /></MemoryRouter>
  </QueryClientProvider>);
}

afterEach(()=>{cleanup();vi.unstubAllGlobals();});

it("原位显示准确的任务链接，重新打开时只查同一个任务", async ()=>{
  const read=vi.fn(async()=>Response.json({state:"succeeded"}));
  vi.stubGlobal("fetch",read);
  const page=open("/maintenance?filter=local");
  fireEvent.click(screen.getByRole("button",{name:"模拟回执"}));
  const link=await screen.findByRole("link",{name:"查看本次结果"});
  expect(link).toHaveAttribute("href","/jobs/job%3Aaccepted-1");
  const search=screen.getByTestId("address").textContent;
  expect(search).toBe("?filter=local&receipt=job%3Aaccepted-1");
  page.unmount();
  open("/maintenance"+search);
  expect(await screen.findByRole("link",{name:"查看本次结果"})).toHaveAttribute("href","/jobs/job%3Aaccepted-1");
  expect(read.mock.calls).toHaveLength(2);
  expect(read.mock.calls).toEqual([
    ["/api/v1/jobs/job%3Aaccepted-1",expect.objectContaining({credentials:"same-origin"})],
    ["/api/v1/jobs/job%3Aaccepted-1",expect.objectContaining({credentials:"same-origin"})],
  ]);
});

it("不从陌生链接或不合法参数恢复任务", ()=>{
  const read=vi.fn();
  vi.stubGlobal("fetch",read);
  open("/maintenance?receipt=https%3A%2F%2Fexample.org");
  expect(screen.queryByRole("link",{name:"查看本次结果"})).not.toBeInTheDocument();
  expect(read).not.toHaveBeenCalled();
});

function deferredJob() {
  let resolve!: (value: { jobId: string }) => void;
  const response = new Promise<{ jobId: string }>(accept => { resolve = accept; });
  return { response, resolve };
}

it.each<[string, string, string, string[]]>([
  ["同一路径换了当前集", "/subscriptions/gaps?subscriptionId=sub&season=2&episode=3&filter=waiting", "/subscriptions/gaps?subscriptionId=sub&season=2&episode=4&filter=waiting", ["subscriptionId", "season", "episode", "filter", "offset"]],
  ["同一路径换了当前页", "/subscriptions/gaps?filter=waiting&offset=30", "/subscriptions/gaps?filter=waiting&offset=60", ["subscriptionId", "season", "episode", "filter", "offset"]],
  ["同一组件换了媒体作品", "/library/item-a", "/library/item-b", []],
])("%s时不把延迟回执贴到新范围", async (_label, entry, next, scopeKeys) => {
  const read = vi.fn(async () => Response.json({ state: "succeeded" }));
  vi.stubGlobal("fetch", read);
  const { response, resolve } = deferredJob();
  open(entry, { response, next, scopeKeys });
  fireEvent.click(screen.getByRole("button", { name: "模拟回执" }));
  fireEvent.click(screen.getByRole("button", { name: "换页" }));
  await act(async () => { resolve({ jobId: "job:previous-scope" }); });
  const location = (screen.getByTestId("path").textContent ?? "") + (screen.getByTestId("address").textContent ?? "");
  expect(location).toBe(next);
  expect(screen.queryByRole("link", { name: "查看本次结果" })).not.toBeInTheDocument();
  expect(read).not.toHaveBeenCalled();
});

it("同一范围的延迟回执保留最新的无关参数", async () => {
  const read = vi.fn(async () => Response.json({ state: "succeeded" }));
  vi.stubGlobal("fetch", read);
  const { response, resolve } = deferredJob();
  open("/subscriptions/gaps?subscriptionId=sub&filter=waiting&display=old", {
    response, next: "/subscriptions/gaps?subscriptionId=sub&filter=waiting&display=new", scopeKeys: ["subscriptionId", "filter"],
  });
  fireEvent.click(screen.getByRole("button", { name: "模拟回执" }));
  fireEvent.click(screen.getByRole("button", { name: "换页" }));
  await act(async () => { resolve({ jobId: "accepted-in-scope" }); });
  expect(await screen.findByRole("link", { name: "查看本次结果" })).toHaveAttribute("href", "/jobs/job%3Aaccepted-in-scope");
  expect(screen.getByTestId("address")).toHaveTextContent("?subscriptionId=sub&filter=waiting&display=new&receipt=job%3Aaccepted-in-scope");
});

it("同一次跨订阅补搜留下所有作业链接，去重且过滤无效值，刷新后仍能查看", async () => {
  vi.stubGlobal("fetch",vi.fn(async()=>Response.json({state:"succeeded"})));
  const page = open("/subscriptions/gaps?filter=waiting", {response:Promise.resolve({jobId:"job:a",jobIds:["a","b","https://example.test","b"]})});
  fireEvent.click(screen.getByRole("button",{name:"模拟回执"}));
  await screen.findByText("job:a,job:b");
  const search=screen.getByTestId("address").textContent??"";page.unmount();
  open("/subscriptions/gaps"+search);
  expect(screen.getByTestId("all-receipts")).toHaveTextContent("job:a,job:b");
});

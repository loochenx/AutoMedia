import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { JobReceipt, useJobReceipt } from "../components/JobReceipt";

function Fixture() {
  const {jobId, record}=useJobReceipt();
  const location=useLocation();
  return <>
    <button onClick={()=>record({jobId:"job:accepted-1"})}>模拟回执</button>
    <span data-testid="address">{location.search}</span>
    <JobReceipt jobId={jobId} />
  </>;
}

function open(entry: string) {
  return render(<QueryClientProvider client={new QueryClient()}>
    <MemoryRouter initialEntries={[entry]}><Fixture/></MemoryRouter>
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

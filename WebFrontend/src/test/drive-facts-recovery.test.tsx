import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DriveFacts } from "@/features/system/config/persistent/DriveFacts";
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each([
  {drives: {items:[]}, risk: []}, {drives: [], risk: null},
  {drives: [null], risk: []}, {drives: [], risk:[{}]},
  {drives: [{id:"drive", capabilities:{account:{}}}], risk: []},
])("本地资料不完整时不推断账号状态，只能重新读取本地数据 %#",async initial=>{
  let repaired = false;
  const reads: string[] = [];
  vi.stubGlobal("fetch",vi.fn(async (url:string, options?:RequestInit)=>{
    const path = String(url);
    reads.push((options?.method ?? "GET")+" "+path);
    const valid = {drives:[{id:"drive",capabilities:{account:"unknown"}}], risk:[]};
    const data = repaired ? valid : initial;
    return new Response(JSON.stringify(path === "/api/v1/drives" ? data.drives : data.risk),{headers:{"Content-Type":"application/json"}});
  }));
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}>
    <DriveFacts configured />
  </QueryClientProvider>);
  expect(await screen.findByText("账号状态数据不完整")).toBeInTheDocument();
  expect(screen.queryByText(/尚无检查记录|凭证失效|检查正常/)).toBeNull();
  repaired=true;
  fireEvent.click(screen.getByRole("button",{name:"重新读取状态"}));
  expect(await screen.findByText("连接状态：尚无检查记录")).toBeInTheDocument();
  expect(reads.sort()).toEqual(["GET /api/v1/drives","GET /api/v1/drives","GET /api/v1/drives/115/risk-status","GET /api/v1/drives/115/risk-status"]);
});

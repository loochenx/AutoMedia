import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { SubscriptionCandidates } from "../features/subscriptions/components/TransferFilePicker";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("never posts a reviewed source until the user separately confirms its transfer", async () => {
  const requests: unknown[] = [];
  const onSelected = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") {
      requests.push([String(url), JSON.parse(String(init.body))]);
      return Response.json({ jobId: "media:task" });
    }
    return Response.json([{
      id: "reviewed-source", title: "示例剧 · 第 2 季第 12 集", transferType: "magnet",
      requiresNumberingConfirmation: true, coveredEpisodeCount: 1,
    }]);
  }));
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  render(<QueryClientProvider client={client}>
    <SubscriptionCandidates taskId="task" onDone={async () => {}} onSelected={onSelected} />
  </QueryClientProvider>);
  const pick = await screen.findByRole("button", { name: "选择资源" });
  fireEvent.click(pick);
  let dialog = screen.getByRole("dialog", { name: "确认转存本集" });
  expect(requests).toEqual([]);
  fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
  expect(requests).toEqual([]);
  fireEvent.click(pick);
  dialog = screen.getByRole("dialog", { name: "确认转存本集" });
  fireEvent.click(within(dialog).getByRole("button", { name: "确认提交 115" }));
  await waitFor(() => expect(onSelected).toHaveBeenCalledTimes(1));
  expect(requests).toEqual([["/api/v1/tasks/task/select-candidate", {
    candidateId: "reviewed-source", force: false, confirmReviewedNumbering: true,
  }]]);
});

it.each([true, false])("只按手动能力展示选源，所有被拦截=%s", async allBlocked => {
  const rows = [{id:"old",title:"旧来源",transferType:"share",selectionBlockReason:"历史清单不完整"}];
  const manual = {id:"manual",title:"另一来源",transferType:"share",linkState:"bad",autoExcluded:true,
    selectionBlockReason:null,requiresNumberingConfirmation:true};
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") calls.push(String(url));
    return Response.json(allBlocked ? rows : [...rows, manual]);
  }));
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  render(<QueryClientProvider client={client}><SubscriptionCandidates expectedDecisionAt="current" taskId="task"
    onDone={async()=>{}} onSelected={()=>{}} /></QueryClientProvider>);
  const choices = await screen.findAllByRole("button", {name:"选择资源"});
  expect(choices[0]).toBeDisabled();
  if (allBlocked) {
    expect(screen.queryByText(/请选择本集的下载来源/)).toBeNull();
    expect(screen.getByText(/当前没有可选来源/)).toBeVisible();
  } else {
    expect(choices[1]).toBeEnabled();
    fireEvent.click(choices[1]);
    expect(screen.getByRole("dialog", {name:"确认转存本集"})).toBeVisible();
  }
  expect(calls).toEqual([]);
});

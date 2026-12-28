import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import UpgradePage from "../features/upgrades/pages/UpgradePage";

const asset = { id: "item", path: "旧电影.strm", ownership: "system", identity: { kind: "movie", tmdb_id: 901 } };
const rule = { id: "original", enabled: 0, version: 3, policy: { kind: "movie", tmdbId: 901, hours: 24, resolution: 2160, autoReplace: true } };
function visit(search: string, respond: (url: URL, init: RequestInit) => Response) {
  const calls: {path: string; method: string; body?: string}[] = [];
  vi.stubGlobal("fetch", async (input: string, init: RequestInit = {}) => {
    const url = new URL(input, "http://fixture.invalid");
    calls.push({path: url.pathname, method: init.method || "GET", body: init.body?.toString()});
    return respond(url, init);
  });
  render(<QueryClientProvider client={new QueryClient({defaultOptions: {queries: {retry: false}}})}>
    <MemoryRouter initialEntries={["/library/upgrades" + search]}><UpgradePage /></MemoryRouter>
  </QueryClientProvider>);
  return calls;
}
afterEach(() => {cleanup(); vi.unstubAllGlobals();});

it.each([
  {name: "未提供能力端点", response: () => Response.json({}, {status: 404})},
  {name: "能力缺失", response: () => Response.json({})},
  {name: "非布尔兼容字段", response: () => Response.json({automaticAcquisition: "false", automaticReplacement: 1})},
])("旧能力：$name 时保持原自动规则暂停，键盘取消停止不提交", async ({response}) => {
  const calls = visit("?view=upgrade-rules", url => {
    if (url.pathname.endsWith("/upgrade-assets")) return Response.json([asset]);
    if (url.pathname.endsWith("/upgrade-rules")) return Response.json([rule]);
    if (url.pathname.endsWith("/upgrade-capabilities")) return response();
    throw Error("Unexpected call " + url.pathname);
  });
  expect(await screen.findByRole("button", {name: /^启用$/})).toBeDisabled();
  const stop = screen.getByRole("button", {name: /^停止$/});
  stop.focus(); fireEvent.click(stop);
  const dialog = await screen.findByRole("dialog", {name: "停止规则"});
  fireEvent.keyDown(within(dialog).getByRole("button", {name: "确认"}), {key: "Escape"});
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(stop).toHaveFocus();
  expect(calls.filter(c => c.method !== "GET")).toEqual([]);
});

it.each([
  {query: "", status: 404, unscopedFallback: true},
  {query: "&rule=original", status: 404, unscopedFallback: false},
  {query: "", status: 403, unscopedFallback: false},
])("旧洗版历史 $query 状态 $status：只在无范围且旧端点不存在时读取旧列表", async ({query, status, unscopedFallback}) => {
  const calls = visit("?view=upgrade-runs" + query, url => {
    if (url.pathname.endsWith("/upgrade-runs/page")) return Response.json({detail: "无法读取该范围"}, {status});
    if (url.pathname.endsWith("/upgrade-runs")) return Response.json([{id: "legacy", created_at: "2025-01-01", state: "preview", items: 7}]);
    throw Error("Unexpected call " + url.pathname);
  });
  if (unscopedFallback) {
    expect(await screen.findByText("旧服务仅提供最近 100 条记录。")).toBeVisible();
    expect(screen.getByRole("button", {name: "查看计划"})).toBeEnabled();
  } else {
    expect(await screen.findByRole("alert")).toHaveTextContent("无法读取该范围");
    expect(screen.queryByRole("button", {name: "查看计划"})).toBeNull();
  }
  expect(calls.filter(c => c.path.endsWith("/upgrade-runs"))).toHaveLength(unscopedFallback ? 1 : 0);
  expect(calls.filter(c => c.method !== "GET")).toEqual([]);
});

it("v6.0.1 拒绝新预览字段时不删除范围重提，原作品仍可核对", async () => {
  const calls = visit("?view=upgrade-assets", (url, init) => {
    if (url.pathname.endsWith("/upgrade-assets")) return Response.json([asset]);
    if (url.pathname.endsWith("/upgrade-capabilities")) return Response.json({automaticAcquisition: false, automaticReplacement: false});
    if (url.pathname.endsWith("/upgrade-runs") && init.method === "POST")
      return Response.json({detail: [{type: "extra_forbidden",loc:["body","scopeMode"]}]}, {status: 422});
    throw Error("Unexpected call " + url.pathname);
  });
  fireEvent.change(await screen.findByLabelText("作品"), {target: {value: "movie-901"}});
  fireEvent.change(screen.getByLabelText("目标分辨率"), {target: {value: "2160"}});
  fireEvent.click(screen.getByRole("button", {name: "预览洗版"}));
  expect(await screen.findByRole("alert")).toHaveTextContent("请求参数无效");
  expect(screen.getByLabelText("作品")).toHaveValue("movie-901");
  const sent = calls.filter(c => c.method !== "GET");
  expect(sent).toHaveLength(1);
  expect(JSON.parse(sent[0].body!)).toMatchObject({scopeMode: "all", policy: {tmdbId: 901}});
});

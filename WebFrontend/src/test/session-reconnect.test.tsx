import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AuthProvider, useAuth, UpdateSessionReconnect } from "../features/auth/AuthContext";

function View() {
  const state = useAuth();
  return state.loading ? null : state.reconnecting ? <UpdateSessionReconnect/> :
    <span>{state.authenticated ? "工作台" : "登录表单"}</span>;
}
function mock(initial: () => Response) {
  const query = new QueryClient();
  query.setQueryData(["previous"], "retain");
  const fn = vi.fn().mockImplementationOnce(async () => initial()).mockImplementation(async () =>
    Response.json({authenticated:true,csrfToken:"test-csrf"}));
  vi.stubGlobal("fetch", fn);
  render(<QueryClientProvider client={query}><AuthProvider><View/></AuthProvider></QueryClientProvider>);
  return {fn,query};
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); });

it("429 等待 Retry-After，手动刷新也不能提前发请求", async () => {
  vi.useFakeTimers();
  const {fn, query} = mock(() => new Response("", {status:429,headers:{"Retry-After":"3"}}));
  await act(async () => {});
  expect(screen.getByRole("heading")).toHaveTextContent("正在重新连接");
  expect(query.getQueryData(["previous"])).toBe("retain");
  await act(async () => { window.dispatchEvent(new Event("automedia:refresh-session")); await vi.advanceTimersByTimeAsync(2999); });
  expect(fn).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(screen.getByText("工作台")).toBeVisible();
});

it.each([408,425])("服务暂时返回 %i 时不清会话缓存也不要求密码", async (status) => {
  vi.useFakeTimers();
  const {query} = mock(() => new Response("", {status}));
  await act(async () => {});
  expect(screen.getByRole("heading")).toHaveTextContent("正在重新连接");
  expect(query.getQueryData(["previous"])).toBe("retain");
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  expect(screen.getByText("工作台")).toBeVisible();
});

it("403 提示服务器拒绝验证，不冒称密码已过期", async () => {
  const {query} = mock(() => new Response("", {status:403}));
  expect(await screen.findByRole("heading")).toHaveTextContent("无法验证登录状态");
  expect(screen.queryByText("登录表单")).toBeNull();
  expect(query.getQueryData(["previous"])).toBe("retain");
  await act(async () => { screen.getByRole("button", {name:"重新连接"}).click(); });
  expect(screen.getByText("工作台")).toBeVisible();
});

it("只在服务端明确报告未登录后清除旧数据", async () => {
  const {query} = mock(() => Response.json({authenticated:false,csrfToken:null}));
  expect(await screen.findByText("登录表单")).toBeVisible();
  expect(query.getQueryData(["previous"])).toBeUndefined();
});

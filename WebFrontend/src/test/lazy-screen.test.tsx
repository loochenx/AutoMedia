import { Component, type ReactNode, StrictMode, Suspense } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { lazyScreen } from "@/app/lazyScreen";

afterEach(cleanup);
const network = () => new TypeError("Failed to fetch dynamically imported module: https://fixture.invalid/assets/page.js");
const content = ({ name }: { name: string }) => <h1>{name}</h1>;
class TestBoundary extends Component<{children: ReactNode}, {failed: boolean}> {
  state = {failed:false};
  static getDerivedStateFromError() { return {failed:true}; }
  render() { return this.state.failed ? <p>业务错误</p> : this.props.children; }
}
it("只在点击后重读同一模块，保留外层草稿、位置、原页面参数；成功后后续访问不重复加载", async () => {
  history.replaceState({}, "", "/system/updates?q=7#notes");
  const load = vi.fn<() => Promise<typeof content>>().mockRejectedValueOnce(network()).mockResolvedValue(content);
  const Page = lazyScreen(load);
  const view = () => <StrictMode><input aria-label="草稿" /><Suspense fallback={<p>加载中</p>}><Page name="更新详情" /></Suspense></StrictMode>;
  render(view());
  const input = screen.getByRole("textbox");
  fireEvent.change(input, {target:{value:"未保存内容"}});
  const retry = await screen.findByRole("button", {name:"重试加载"});
  expect(load).toHaveBeenCalledTimes(1);
  fireEvent.click(retry);
  expect(await screen.findByRole("heading", {name:"更新详情"})).toBeInTheDocument();
  expect(input).toHaveValue("未保存内容");
  expect(location.pathname + location.search + location.hash).toBe("/system/updates?q=7#notes");
  cleanup();
  render(view());
  expect(await screen.findByText("更新详情")).toBeInTheDocument();
  expect(load).toHaveBeenCalledTimes(2);
});
it("持续失败只重试一次，再失败则停下，不自动刷新或跳页", async () => {
  const load = vi.fn<() => Promise<typeof content>>().mockRejectedValue(network());
  const Page = lazyScreen(load);
  render(<Suspense fallback="加载中"><Page name="不该显示" /></Suspense>);
  fireEvent.click(await screen.findByRole("button",{name:"重试加载"}));
  expect(await screen.findByRole("button",{name:"刷新当前页"})).toBeInTheDocument();
  expect(screen.getByText("刷新可能丢失未保存的内容。")).toBeInTheDocument();
  expect(screen.queryByRole("button",{name:"重试加载"})).toBeNull();
  expect(load).toHaveBeenCalledTimes(2);
});
it.each(["evaluation","render"] as const)("不把 %s 错误当作资源传输失败",async kind => {
  const log = vi.spyOn(console,"error").mockImplementation(()=>{});
  try {
    const load = vi.fn(async () => {
      if(kind === "evaluation") throw new SyntaxError("invalid module");
      return function FailedView(){throw network();};
    });
    const Page = lazyScreen(load);
    render(<TestBoundary><Suspense fallback="加载中"><Page /></Suspense></TestBoundary>);
    expect(await screen.findByText("业务错误")).toBeInTheDocument();
    expect(screen.queryByText("重试加载")).toBeNull();
    expect(load).toHaveBeenCalledTimes(1);
  } finally { log.mockRestore(); }
});

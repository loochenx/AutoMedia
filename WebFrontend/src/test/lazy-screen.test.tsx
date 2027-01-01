import { Component, type ReactNode, StrictMode, Suspense } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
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

function failedStylesheet(path:string, dispatch=true) {
  const error = new Error("Unable to preload CSS for "+path);
  const link = document.createElement("link");
  link.rel = "stylesheet"; link.href = path; document.head.appendChild(link);
  if (dispatch) window.dispatchEvent(Object.assign(new Event("vite:preloadError",{cancelable:true}),{payload:error}));
  link.remove();
  return error;
}
it("真实 Vite 样式依赖失败只提供手动刷新；同样式入口不能跳过损坏的 CSS，其他路由仍可用", async()=>{
  history.replaceState({}, "", "/library/demo/wash?flow=manual#target");
  const load = vi.fn<() => Promise<typeof content>>().mockImplementation(async()=>{throw failedStylesheet("/assets/washTest-a1B2c3D4.css");});
  const Page = lazyScreen(load, "washTest");
  render(<Suspense fallback="加载中"><Page name="洗版内容"/></Suspense>);
  expect(await screen.findByText("页面样式未能加载")).toBeInTheDocument();
  expect(screen.getByRole("button",{name:"刷新当前页"})).toBeInTheDocument();
  expect(screen.queryByRole("button",{name:"重试加载"})).toBeNull();
  expect(location.pathname+location.search+location.hash).toBe("/library/demo/wash?flow=manual#target");
  cleanup();
  const sameStyle = vi.fn(async()=>content);
  const Another = lazyScreen(sameStyle,"washTest");
  render(<Suspense fallback="加载中"><Another name="同样式内容"/></Suspense>);
  expect(await screen.findByText("页面样式未能加载")).toBeInTheDocument();
  expect(sameStyle).not.toHaveBeenCalled();
  cleanup();
  const OtherPage = lazyScreen(async()=>content);
  render(<Suspense fallback="加载中"><OtherPage name="其他页面"/></Suspense>);
  expect(await screen.findByText("其他页面")).toBeInTheDocument();
  expect(load).toHaveBeenCalledTimes(1);
});
it.each([
  ["https://external.invalid/assets/other-A1b2C3d4.css",true],["/assets/other.css",true],
  ["/assets/other-A1b2C3d4.css",false]
] as const)("不将未证实的 Vite 样式错误冒充网络错误 %#", async(path,dispatch)=>{
  const log=vi.spyOn(console,"error").mockImplementation(()=>{});
  try {
    const load = vi.fn<() => Promise<typeof content>>().mockImplementation(async()=>{throw failedStylesheet(path,dispatch);});
    const Page=lazyScreen(load);
    render(<TestBoundary><Suspense fallback="加载中"><Page name="未到达" /></Suspense></TestBoundary>);
    expect(await screen.findByText("业务错误")).toBeInTheDocument();
    expect(screen.queryByText("页面样式未能加载")).toBeNull();
    expect(load).toHaveBeenCalledTimes(1);
  } finally {log.mockRestore();}
});

it.each([true,false])("共享样式尚未加载时从 A 切换到 B；后者等待真实依赖结果（失败=%s）",async fail=>{
  const group=fail?"raceFailure":"raceSuccess";
  let finish:()=>void;
  const a=vi.fn(()=>new Promise<typeof content>((resolve,reject)=>{
    finish=()=>fail?reject(failedStylesheet("/assets/"+group+"-a1B2c3D4.css")):resolve(content);
  }));
  const b=vi.fn(async()=>content);
  const First=lazyScreen(a,group), Second=lazyScreen(b,group);
  const view=render(<Suspense fallback="正在加载"><First name="入口 A"/></Suspense>);
  await waitFor(()=>expect(a).toHaveBeenCalledTimes(1));
  await act(async()=>{view.rerender(<Suspense fallback="正在加载"><Second name="入口 B"/></Suspense>);});
  expect(screen.queryByText("入口 B")).toBeNull();
  expect(b).not.toHaveBeenCalled();
  await act(async()=>{finish!();});
  if(fail){
    expect(await screen.findByText("页面样式未能加载")).toBeInTheDocument();
    expect(b).not.toHaveBeenCalled();
    expect(screen.queryByText("入口 B")).toBeNull();
  }else{
    expect(await screen.findByText("入口 B")).toBeInTheDocument();
    expect(b).toHaveBeenCalledTimes(1);
  }
});

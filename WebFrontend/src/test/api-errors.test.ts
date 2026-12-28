import { afterEach, expect, it, vi } from "vitest";
import { api, configureApi, copyText, timedApi } from "../api";

afterEach(() => { configureApi({ csrf: null, onUnauthorized: vi.fn() }); vi.unstubAllGlobals(); vi.useRealTimers(); });

function stallUntilAborted(_path: RequestInfo | URL, init?: RequestInit) {
  return new Promise<Response>((_resolve, reject) => {
    init?.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
  });
}

it("请求超时显示可读提示，并取消未完成的请求", async () => {
  vi.useFakeTimers();
  const fetcher = vi.fn(stallUntilAborted);
  vi.stubGlobal("fetch", fetcher);
  const pending = timedApi("/api/v1/system/connections", {}, 1000);
  const rejected = expect(pending).rejects.toThrow("请求超时，请稍后重试");
  await vi.advanceTimersByTimeAsync(1000);
  await rejected;
  expect(fetcher.mock.calls[0][1]?.signal?.aborted).toBe(true);
});

it("离开页面取消请求时保留取消语义，不显示超时错误", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", vi.fn(stallUntilAborted));
  const controller = new AbortController();
  const pending = timedApi("/api/v1/system/connections", { signal: controller.signal }, 1000);
  const rejected = expect(pending).rejects.toMatchObject({ name: "AbortError" });
  controller.abort();
  await rejected;
  expect(vi.getTimerCount()).toBe(0);
});

it("旧会话延迟返回的 401 不会注销刚登录的新会话", async () => {
  let finish!: (value: Response) => void;
  const signedOut = vi.fn();
  configureApi({ csrf: "old-session", onUnauthorized: signedOut });
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(resolve => { finish = resolve; })));
  const pending = api("/api/v1/jobs");
  const rejected = expect(pending).rejects.toMatchObject({ status: 401 });
  configureApi({ csrf: "new-session" });
  finish(new Response(JSON.stringify({ detail: "请登录" }), { status: 401, headers: { "Content-Type": "application/json" } }));
  await rejected;
  expect(signedOut).not.toHaveBeenCalled();
});

it("当前会话失效仍会切换到登录页", async () => {
  const signedOut = vi.fn();
  configureApi({ csrf: "current", onUnauthorized: signedOut });
  vi.stubGlobal("fetch", vi.fn(async () => new Response("", { status: 401 })));
  await expect(api("/api/v1/jobs")).rejects.toMatchObject({ status: 401 });
  expect(signedOut).toHaveBeenCalledOnce();
});

it("字段校验错误显示可读提示，业务错误保留服务端说明", async () => {
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: [{ loc: ["body", "season"], msg: "Input should be greater than or equal to 0" }] }), {
      status: 422, headers: { "Content-Type": "application/json" },
    }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "分组已变化，请刷新" }), {
      status: 409, headers: { "Content-Type": "application/json" },
    })));
  await expect(api("/api/v1/temp-import/runs/test")).rejects.toThrow("请求参数无效，请检查填写内容");
  await expect(api("/api/v1/temp-import/runs/test")).rejects.toThrow("分组已变化，请刷新");
});

it("复制兼容接口返回 false 时报告失败并移除临时输入框", async () => {
  const previous = Object.getOwnPropertyDescriptor(document, "execCommand");
  Object.defineProperty(document, "execCommand", { configurable: true, value: vi.fn(() => false) });
  try {
    await expect(copyText("https://115.com/s/example")).rejects.toThrow("复制失败");
    expect(document.querySelector("textarea")).toBeNull();
  } finally {
    if (previous) Object.defineProperty(document, "execCommand", previous);
    else Reflect.deleteProperty(document, "execCommand");
  }
});

it("查看历史作业不登记作业，提交新作业只登记一次", async () => {
  const onJob = vi.fn();
  configureApi({ onJob });
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ jobId: "job" })));
  try {
    await api("/api/v1/telegram/sync/status");
    expect(onJob).not.toHaveBeenCalled();
    await api("/api/v1/telegram/sync", { method: "POST" });
    expect(onJob).toHaveBeenCalledOnce();
    configureApi({ onJob: null });
    await api("/api/v1/telegram/sync", { method: "POST" });
    expect(onJob).toHaveBeenCalledOnce();
  } finally {
    configureApi({ onJob: null });
  }
});

it("需要动作凭据的调用不会把不可信的任务编号送进全局任务追踪", async () => {
  const onJob=vi.fn();
  configureApi({onJob});
  try {
    vi.stubGlobal("fetch",vi.fn(async()=>new Response(JSON.stringify({jobId:"media:unrelated",state:"failed"}),
      {status:200,headers:{"Content-Type":"application/json"}})));
    await api("/api/v1/tasks/A/replace-source",{method:"POST"},()=>false);
    expect(onJob).not.toHaveBeenCalled();
  } finally { configureApi({onJob:null}); }
});

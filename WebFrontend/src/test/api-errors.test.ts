import { afterEach, expect, it, vi } from "vitest";
import { api, configureApi, copyText } from "../api";

afterEach(() => { configureApi({ csrf: null, onUnauthorized: vi.fn() }); vi.unstubAllGlobals(); });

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

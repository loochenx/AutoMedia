import { expect, it } from "vitest";
import { retryModuleUrl } from "@/app/recoveryAssets";

const origin=window.location.origin;
const route=origin+"/assets/SystemUpdatesPage-a1B2_cD4.js";
it("备用 URL 只改变同一个生成资产的 query，每次重新打开页面后可以获得新缓存键",()=>{
  const first=new URL(retryModuleUrl(route,"SystemUpdatesPage"));
  const second=new URL(retryModuleUrl(route,"SystemUpdatesPage"));
  expect(first.origin+first.pathname).toBe(route);
  expect(second.origin+second.pathname).toBe(route);
  expect(first.searchParams.get("am_retry")).toMatch(/^[a-f0-9]{32}$/);
  expect(second.searchParams.get("am_retry")).toMatch(/^[a-f0-9]{32}$/);
  expect(first.searchParams.get("am_retry")).not.toBe(second.searchParams.get("am_retry"));
  expect([...first.searchParams.keys()]).toEqual(["am_retry"]);
});
it.each([
 "https://outside.invalid/assets/SystemUpdatesPage-a1B2_cD4.js",
 origin+"/api/v1/system/updates",
 origin+"/assets/Another-a1B2_cD4.js",
 origin+"/assets/SystemUpdatesPage-extra-a1B2_cD4.js",
 route+"?redirect=other",
 route+"#payload",
 origin+"/assets/SystemUpdatesPage-.js",
 "/assets/SystemUpdatesPage-a1B2_cD4.js",
])("拒绝非绑定资产和已有 query/hash %#",url=>{
  expect(()=>retryModuleUrl(url,"SystemUpdatesPage")).toThrow();
});

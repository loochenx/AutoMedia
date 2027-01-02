import { expect, test, type Page } from "@playwright/test";
import {readFileSync} from "node:fs";
import { installMobileFixtures } from "./mobileFixtures";
import { type Snapshot } from "../src/features/system/config/persistent/model";

async function setup(page:Page) {
  await installMobileFixtures(page);
  const field = (value:string|number, secret=false) => ({value,state:"stored" as const,source:"legacy-env",configured:true,sensitive:secret,supported:true,editable:!secret,restartRequired:true});
  const snap:Snapshot={revision:7,effectiveRevision:7,restartRequiredKeys:[], portableKeys:["tempDir","targetDir","localMediaRoot","logBufferSize","playBaseURL"],
    fields:{pan115Cookie:field("must-not-render",true),pan115DriveId:field("must-not-render",true),pan115UserAgent:field("must-not-render",true),
      localMediaRoot:field("/media"),tempDir:field("/Temp"),targetDir:field("/Media"),logBufferSize:field(2000),playBaseURL:field("/proxy/private-fixture-only"),
      resourcePrewarmScope:{...field("subscriptions"),supported:false}}};
  const writes:unknown[]=[]; const selections:string[][]=[]; const applied:string[]=[];
  let conflict=false;
  await page.route("**/api/v1/settings",r=>{
    if(r.request().method()!=="PATCH") return r.fulfill({json:snap});
    const body=r.request().postDataJSON();writes.push(body);
    if (conflict || body.expectedRevision!==snap.revision) {conflict=false;return r.fulfill({status:409,json:{detail:"配置已更新，请刷新后重试"}});}
    for (const [key,v] of Object.entries(body.changes)) snap.fields[key]=v===null?{...snap.fields[key],state:"cleared",configured:false,value:undefined}:{...snap.fields[key],value:snap.fields[key].sensitive?undefined:v as string,source:"user"};
    snap.revision++;snap.restartRequiredKeys=Object.keys(body.changes);
    return r.fulfill({json:{status:"ok",revision:snap.revision,effectiveRevision:7,restartRequiredKeys:snap.restartRequiredKeys,updated:Object.keys(body.changes)}});
  });
  await page.route("**/api/v1/auth/account",r=>r.fulfill({json:{username:"fixture"}}));
  await page.route("**/api/v1/external-sources",r=>r.fulfill({json:[]}));
  await page.route("**/api/v1/player-subscriptions",r=>r.fulfill({json:{runtimeStatus:"unavailable",storedEnabled:false,storedAllowRemove:false,enabled:false,allowRemove:false,name:"Fixture",username:"fixture",tokenLifetimeDays:30}}));
  await page.route("**/api/v1/drives",r=>r.fulfill({json:[{id:"fixture-drive",name:"我的115网盘",loginApp:"web",capabilities:{account:"unknown"}}]}));
  await page.route("**/api/v1/drives/115/risk-status",r=>r.fulfill({json:[]}));
  await page.route("**/api/v1/settings/export",r=>r.fulfill({json:{format:"automedia.settings.v1",settings:{tempDir:"/Temp"}}}));
  await page.route("**/api/v1/settings/import/preview",r=>{
    const b=r.request().postDataJSON();
    const manifest=JSON.parse(b.manifestText);const keys:string[]=b.selectedKeys??Object.keys(manifest.settings);
    selections.push(keys);
    return r.fulfill({json:{previewId:"preview-"+selections.length,expectedRevision:snap.revision,expiresAt:new Date(Date.now()+600000).toISOString(),changedKeys:keys,
      changes:keys.map(key=>({key,before:key==="playBaseURL"?null:snap.fields[key].value,...(key==="playBaseURL"?{beforeRedacted:true}:{}),after:manifest.settings[key],supported:true,restartRequired:true}))}});
  });
  await page.route("**/api/v1/settings/import/apply",r=>{const b=r.request().postDataJSON();applied.push(b.previewId);snap.revision++;return r.fulfill({json:{status:"ok",revision:snap.revision,replayed:false}});});
  return {writes,applied,selections,conflict(){snap.revision++;conflict=true;}};
}

test("115 显示已有凭据与检查证据，只读且不调用外部检查", {tag:"@pr-smoke"},async({page})=>{
  const f=await setup(page);const externalChecks:string[]=[];
  page.on("request",r=>{if(r.method()!=="GET" && /\/drives\//.test(r.url()))externalChecks.push(r.url());});
  await page.goto("/system/config/115");
  await expect(page.getByRole("heading",{name:"115 网盘",exact:true})).toHaveCount(1);
  await expect(page.getByText("登录凭据：已配置")).toBeVisible();
  await expect(page.getByText("连接状态：尚无检查记录")).toBeVisible();
  await expect(page.getByText("我的115网盘")).toHaveCount(0);
  await expect(page.getByRole("button",{name:"检查能力"})).toHaveCount(0);
  await expect(page.getByRole("button",{name:/管理凭据|更换|清除|保存设置/})).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("must-not-render");
  await expect(page.getByText(/核对原部署的账号绑定/)).toBeVisible();
  expect(f.writes).toEqual([]);expect(externalChecks).toEqual([]);
});

test("旧版本不覆盖新值，刷新不丢草稿，放弃后可继续", async({page})=>{
  const f=await setup(page);
  await page.goto("/system/config/paths");
  const field=page.getByRole("textbox",{name:"NAS 本地根目录"});
  await field.fill("/library"); f.conflict();
  await page.getByRole("button",{name:"保存设置"}).click();
  await expect(page.getByText("配置已更新，请刷新后重试")).toBeVisible();
  await page.getByRole("button",{name:"重新读取配置"}).click();
  await expect(field).toHaveValue("/library");
  await expect(page.getByRole("button",{name:"保存设置"})).toBeDisabled();
  await page.getByRole("button",{name:"放弃修改"}).click();
  await expect(field).toHaveValue("/media");expect(f.writes).toHaveLength(1);
  await expect(page.getByText("这里只修改应用路径。端口和 NAS 目录挂载仍在 Docker 中设置。")).toBeVisible();
});

test("文件只导入选中的脱敏项；拒绝凭据文件，不发送其内容",async({page})=>{
  const f=await setup(page);await page.goto("/system/config/backup");
  const file=page.getByLabel("导入配置文件",{exact:true});
  const choose=(settings:Record<string,unknown>)=>file.setInputFiles({name:"settings.json",mimeType:"application/json",buffer:Buffer.from(JSON.stringify({format:"automedia.settings.v1",settings}))});
  await choose({pan115Cookie:"test-private-do-not-transmit"});
  await expect(page.getByText(/未提交。请使用脱敏导出文件/)).toBeVisible();
  expect(f.selections).toEqual([]);
  await choose({playBaseURL:"/proxy/play"});
  await expect(page.getByText("原值已隐藏 → /proxy/play")).toBeVisible();
  await expect(page.locator("body")).not.toContainText("private-fixture-only");
  await choose({tempDir:"/NewTemp",logBufferSize:3000});
  await expect(page.getByText("/Temp → /NewTemp")).toBeVisible();
  await page.getByRole("checkbox",{name:"日志缓冲条数"}).uncheck();
  await page.getByRole("button",{name:"预览所选 1 项"}).click();
  await expect(page.getByRole("heading",{name:"确认导入"})).toBeVisible();
  expect(f.applied).toEqual([]);
  await page.getByRole("button",{name:"确认导入 1 项"}).click();
  await expect(page.getByText("已导入，配置版本 v8")).toBeVisible();
  expect(f.applied).toEqual(["preview-3"]);expect(f.selections).toEqual([["playBaseURL"],["tempDir","logBufferSize"],["tempDir"]]);
  const dl=page.waitForEvent("download");await page.getByRole("button",{name:"导出 JSON"}).click();
  expect((await dl).suggestedFilename()).toBe("automedia-settings.json");
});

test("12 个原深链及导入页可达，没有页面级横向溢出",async({page})=>{
  await setup(page);
  for(const tab of ["115","telegram","bot","player","account","pansou","sources","channels","paths","network","resources","retention","backup"]){
    await page.goto("/system/config/"+tab);
    await expect(page.getByRole("heading",{name:"配置中心"})).toBeVisible();
    if(tab==="player")await expect(page.getByText(/播放器订阅未开放/)).toBeVisible();
    else await expect(page.locator(".config-panel h2").first()).toBeVisible();
    expect(await page.locator("html").evaluate(el=>el.scrollWidth<=el.clientWidth+1),tab).toBe(true);
    expect(new URL(page.url()).pathname).toBe("/system/config/"+tab);
  }
});

test("旧版迁移报告只在本机读取，不上传、不写入",async({page})=>{
  const report=JSON.parse(readFileSync(new URL("../src/test/fixtures/v68-config-report.json",import.meta.url),"utf8"));
  const f=await setup(page);await page.goto("/system/config/backup");
  const calls:string[]=[];page.on("request",r=>{if(r.method()!=="GET")calls.push(r.method());});
  await page.getByText("旧版配置迁移报告",{exact:true}).click();
  const file=page.getByLabel("旧版迁移报告文件",{exact:true});
  const choose=(obj:unknown)=>file.setInputFiles({name:"report.json",mimeType:"application/json",buffer:Buffer.from(JSON.stringify(obj))});
  await choose(report);await expect(page.getByText("可恢复为停用草稿：TG 频道 1、外部来源 1、运维计划 1")).toBeVisible();
  await expect(page.getByText("1 条计划保留了旧版时间，启用前需核对。")).toBeVisible();
  await expect(page.getByRole("region",{name:"旧版迁移报告摘要"})).not.toContainText(report.binding.planId);
  await choose({...report,secret:"fake-private-token"});await expect(page.getByRole("alert")).toContainText("脱敏报告");
  await expect(page.getByRole("region",{name:"旧版迁移报告摘要"})).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("fake-private-token");
  expect(calls).toEqual([]);expect(f.selections).toEqual([]);expect(f.writes).toEqual([]);expect(f.applied).toEqual([]);
});

test("检查连接只反映服务证据，不把 HTTP 200 或未验证凭据当作成功", async({page})=>{
  const f=await setup(page);
  const calls:string[]=[];
  let status="error",message="未收到有效的盘搜健康响应";
  for (const service of ["pansou","tmdb"]) {
    await page.route("**/api/v1/settings/test/"+service,route=>{
      expect(route.request().postDataJSON()).toEqual({});calls.push(service);
      return route.fulfill({json:{status,message}});
    });
  }
  await page.goto("/system/config/pansou");
  expect(calls).toEqual([]);
  const run=page.getByRole("button",{name:"检查当前连接"});
  await run.click();
  await expect(page.getByText(message,{exact:true})).toBeVisible();
  await expect(page.getByText("连接正常",{exact:true})).toHaveCount(0);
  status="ok";message="服务响应正常 · 2 个插件 · 1 个频道 · 凭据未验证";
  await run.click();
  await expect(page.getByText(message,{exact:true})).toBeVisible();
  await page.goto("/system/config/network");
  status="error";message="未配置 TMDB API Key";
  await page.getByRole("button",{name:"检查 TMDB 连接"}).click();
  await expect(page.getByText(message,{exact:true})).toBeVisible();
  expect(calls).toEqual(["pansou","pansou","tmdb"]);expect(f.writes).toEqual([]);
});

test("115 状态响应不完整时保留当前配置分区，只重新读取本地记录",async({page})=>{
  await setup(page);
  let ready=false;
  const writes:string[]=[];
  await page.route("**/api/v1/drives/115/risk-status",route=>route.fulfill({json:ready ? [] : {items:[]}}));
  page.on("request",req=>{if(req.method()!=="GET" && req.url().includes("/api/v1/")) writes.push(req.method());});
  await page.goto("/system/config/115?return=maintenance&operation=local.check");
  await expect(page.getByText("账号状态数据不完整")).toBeVisible();
  await expect(page.getByRole("heading",{name:"配置中心"})).toBeVisible();
  await expect(page.getByText(/尚无检查记录|凭据失效|检查正常/)).toHaveCount(0);
  ready=true;
  await page.getByRole("button",{name:"重新读取状态"}).click();
  await expect(page.getByText("连接状态：尚无检查记录")).toBeVisible();
  expect(new URL(page.url()).search).toBe("?return=maintenance&operation=local.check");
  expect(writes).toEqual([]);
});

test("配置凭据字段缺失和格式错误都不会显示未配置；只读配置后恢复已配置",async({page})=>{
  await setup(page);
  type Quality="missing"|"invalid"|"empty"|"null"|"legacy"|"known";
  let quality:Quality="missing";
  let firstResponse:Promise<void>|undefined;
  const writes:string[]=[], reads:Quality[]=[];
  await page.route("**/api/v1/settings",async route=>{
    if(route.request().method()!=="GET"){writes.push(route.request().method());return route.fulfill({status:405});}
    const response=quality;
    reads.push(response);
    // Capture the response at the request, not at fulfillment. Holding the
    // first GET lets the test observe the actual busy state before response.
    if(firstResponse){const pending=firstResponse;firstResponse=undefined;await pending;}
    if(response==="empty")return route.fulfill({json:{}});
    if(response==="null")return route.fulfill({json:null});
    if(response==="legacy")return route.fulfill({json:{tempDir:"/old"}});
    const fields=response==="missing"?{}:{pan115Cookie:{state:"stored",source:"legacy-env",sensitive:true,configured:response==="known"?true:"bad",supported:true,editable:false,restartRequired:false}};
    return route.fulfill({json:{revision:1,effectiveRevision:1,fields,restartRequiredKeys:[],portableKeys:[]}});
  });
  page.on("request",req=>{if(req.method()!=="GET" && req.url().includes("/api/v1/"))writes.push(req.method());});
  await page.goto("/system/config/115?return=maintenance&operation=local.check");
  await expect(page.getByText("登录凭据：未核实")).toBeVisible();
  await expect(page.getByText("登录凭据：未配置")).toHaveCount(0);
  const read=page.getByRole("button",{name:"重新读取配置"});
  const expected:Quality[]=["missing"];
  expect(reads).toEqual(expected);
  for(const next of ["invalid","empty","null","legacy"] as const){
    quality=next;
    let release!:()=>void;
    firstResponse=new Promise<void>(resolve=>{release=resolve;});
    try{
      await read.click();
      await expect.poll(()=>[...reads]).toEqual([...expected,next]);
      await expect(read).toBeDisabled();
      await expect(page.getByText("登录凭据：未核实")).toBeVisible();
    }finally{release();firstResponse=undefined;}
    // The production query retries one invalid response automatically. Do not
    // advance the fixture until both responses from this stage were requested
    // and the busy→idle transition proves the query is fully settled.
    expected.push(next,next);
    await expect.poll(()=>[...reads]).toEqual(expected);
    await expect(read).toBeEnabled();
    await expect(page.getByText("登录凭据：未核实")).toBeVisible();
    await expect(page.getByText("登录凭据：未配置")).toHaveCount(0);
    await expect(page.getByText("登录凭据：已配置")).toHaveCount(0);
    await expect(page.getByText("暂无网盘")).toHaveCount(0);
  }
  quality="known";
  await read.click();
  await expect(page.getByText("登录凭据：已配置")).toBeVisible();
  await expect(read).toHaveCount(0);
  expected.push("known");
  expect(reads).toEqual(expected);
  await expect(page.getByRole("heading",{name:"配置中心"})).toBeVisible();
  expect(new URL(page.url()).search).toBe("?return=maintenance&operation=local.check");
  expect(writes).toEqual([]);
});

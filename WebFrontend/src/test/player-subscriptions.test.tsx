import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { PlayerSubscriptionSettings } from "../features/system/config/PlayerSubscriptionSettings";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
function setup(secure = true, failSave = false, runtimeStatus="disabled") {
  let state = { name:"AutoMedia",username:"admin", enabled:false,allowRemove:false,autoFollow:false,runtimeStatus,storedEnabled:true,storedAllowRemove:true,tokenLifetimeDays:30,secureTransport:secure };
  let devices: {id:string;username:string;enabled:boolean;sessions:number}[] = [];
  const fetcher=vi.fn(async (input: RequestInfo|URL, init?:RequestInit)=>{
    const p=String(input);
    if(p.endsWith("/devices")){
      if(init?.method==="POST"){ const {username}=JSON.parse(String(init.body));devices=[{id:"d",username,enabled:true,sessions:1}];return Response.json({id:"d",username,password:"synthetic-only-password"}); }
      return Response.json(devices);
    }
    if(p.endsWith("/sessions")){devices=devices.map(d=>({...d,sessions:0}));return Response.json({status:"revoked"});}
    if(init?.method==="PUT"){
      if(failSave)return Response.json({detail:"保存失败"},{status:503});
      const values=JSON.parse(String(init.body));
      state={...state,...values,runtimeStatus:values.enabled?"enabled":"disabled",storedEnabled:false,storedAllowRemove:false};
    }
    return Response.json(state);
  });
  vi.stubGlobal("fetch",fetcher);
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><PlayerSubscriptionSettings/></QueryClientProvider>);
  return fetcher;
}
it("旧偏好不启用，管理员显式启用后可独立创建账号和撤销",async()=>{
  const fetch=setup();
  expect(await screen.findByText("旧版开关未生效，需要重新启用并创建独立账号。")).toBeVisible();
  fireEvent.click(screen.getByRole("button",{name:"启用订阅"}));
  expect(await screen.findByRole("button",{name:"停用订阅"})).toBeVisible();
  const calls=fetch.mock.calls.filter(([,init])=>init?.method==="PUT");
  expect(JSON.parse(String(calls[0][1]?.body))).toEqual({enabled:true,allowRemove:false,autoFollow:false});
  fireEvent.change(screen.getByLabelText("账号名"),{target:{value:"fixture-player"}});
  fireEvent.click(screen.getByRole("button",{name:"创建账号"}));
  expect(await screen.findByText("synthetic-only-password")).toBeVisible();
  fireEvent.click(screen.getByRole("button",{name:"关闭密码"}));
  expect(screen.queryByText("synthetic-only-password")).toBeNull();
  fireEvent.click(await screen.findByRole("button",{name:"断开全部登录"}));
  expect(screen.getByRole("alertdialog")).toBeVisible();
  fireEvent.click(screen.getByRole("button",{name:"确认"}));
  expect(await screen.findByText("播放器登录已断开")).toBeVisible();
});
it("不信任的入口不能启用和创建凭据",async()=>{
  const f=setup(false);
  expect(await screen.findByText("请通过受信任的 HTTPS 入口管理播放器账号。")).toBeVisible();
  expect(screen.getByRole("button",{name:"启用订阅"})).toBeDisabled();
  expect(f.mock.calls.every(([,init])=>!init?.method||init.method==="GET")).toBe(true);
});
it("保存失败仍保持未启用",async()=>{
  setup(true,true);
  fireEvent.click(await screen.findByRole("button",{name:"启用订阅"}));
  expect(await screen.findByText("保存失败")).toBeVisible();
  expect(screen.getByRole("button",{name:"启用订阅"})).toBeEnabled();
});
it("未知版本不能操作",async()=>{
  setup(true,false,"unknown");
  expect(await screen.findByText(/未能确认播放器订阅状态/)).toBeVisible();
  expect(screen.queryByRole("button")).toBeNull();
});

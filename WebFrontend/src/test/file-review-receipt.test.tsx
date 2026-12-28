import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TransferFilePicker } from "../features/subscriptions/components/TransferFilePicker";
import { parseFileReceipt, type FileReviewKind } from "../features/jobs/fileReviewReceipt";

afterEach(()=>{cleanup();vi.unstubAllGlobals();});
const json=(data:unknown,status=200)=>new Response(JSON.stringify(data),{status,headers:{"content-type":"application/json"}});
type ActionFixture = {op:string; label:string; kind:FileReviewKind; job:string; review:Record<string,unknown>};
const cases:ActionFixture[]=[
  {op:"confirm-file",label:"确认用于本集",kind:"confirmed",job:"media:A",review:{status:"ready",confirmableFileIds:["one"]}},
  {op:"adopt-existing",label:"核验并使用已有文件",kind:"adopted",job:"media:A",review:{status:"adopt_existing",suggestedFileId:"one"}},
  {op:"replace-source",label:"换源补集",kind:"replaced",job:"media:B",review:{status:"blocked",reasonCode:"no_matching_file",canReplaceSource:true,confirmableFileIds:[]}},
];
vi.mock("../features/auth/AuthContext",()=>({useFileReviewSession:()=>"a".repeat(64)}));

it.each(cases)("已受理的 $op 不会因读取失败误报；两次点击只提交一次",async row=>{
  localStorage.clear();
  let settle!:()=>void;
  const defer=new Promise<void>(resolve=>{settle=resolve});
  const onConfirmed=vi.fn();
  const onDone=vi.fn().mockRejectedValue(new Error("刷新失败"));
  const writes:string[]=[];
  vi.stubGlobal("fetch",vi.fn(async (input:RequestInfo|URL, init?:RequestInit)=>{
    if(init?.method==="POST"){
      writes.push(String(input));await defer;return json({jobId:row.job,state:row.kind==="adopted"?"adopted":row.kind==="confirmed"?"pending_organize":"pending_search"},202);
    }
    return json({files:[{fileId:"one",name:"sample",size:9}],recovery:{
      taskVersion:"t1",transferVersion:"v1",...row.review}});
  }));
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><TransferFilePicker taskId="A" coordinate={{subscriptionId:"sub",season:1,episode:3}} single
    onDone={onDone} onSelectTask={()=>undefined} onConfirmed={onConfirmed}/></MemoryRouter></QueryClientProvider>);
  const button=await screen.findByRole("button",{name:row.label});
  fireEvent.click(button);fireEvent.click(button);
  expect(writes).toEqual(["/api/v1/tasks/A/"+row.op]);settle();
  await waitFor(()=>expect(onConfirmed).toHaveBeenCalledWith({kind:row.kind,jobId:row.job,source:"media:A",scope:"a".repeat(64),subscriptionId:"sub",season:1,episode:3},undefined));
  await waitFor(()=>expect(onDone).toHaveBeenCalledTimes(1));
  expect(screen.queryByText("刷新失败")).toBeNull();
  fireEvent.click(button);expect(writes).toHaveLength(1);
});
it("仅接受身份和操作相符的结果；旧协议的实际新任务编号也可打开",()=>{
  for (const payload of [null,"<html>登录</html>",{}, {state:"pending_search",jobId:"media:A"},
    {state:"pending_search",id:"B",jobId:"media:C"}, {state:"cancelled",id:"B"}, {state:"pending_search"}])
    expect(parseFileReceipt("media:A","replaced",payload)).toBeNull();
  expect(parseFileReceipt("media:A","replaced",{id:"B",state:"pending_search"})).toEqual({kind:"replaced",jobId:"media:B"});
});

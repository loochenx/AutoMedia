import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TransferFilePicker } from "../features/subscriptions/components/TransferFilePicker";
import { receiptFor, type FileReviewKind } from "../features/jobs/fileReviewReceipt";

afterEach(()=>{cleanup();vi.unstubAllGlobals();});
const json=(data:unknown,status=200)=>new Response(JSON.stringify(data),{status,headers:{"content-type":"application/json"}});
type ActionFixture = {op:string; label:string; kind:FileReviewKind; job:string; review:Record<string,unknown>};
const cases:ActionFixture[]=[
  {op:"confirm-file",label:"确认用于本集",kind:"confirmed",job:"media:A",review:{status:"ready",confirmableFileIds:["one"]}},
  {op:"adopt-existing",label:"核验并使用已有文件",kind:"adopted",job:"media:A",review:{status:"adopt_existing",suggestedFileId:"one"}},
  {op:"replace-source",label:"换源补集",kind:"replaced",job:"media:B",review:{status:"blocked",reasonCode:"no_matching_file",canReplaceSource:true,confirmableFileIds:[]}},
];
it.each(cases)("已受理的 $op 不会因读取失败误报；两次点击只提交一次",async row=>{
  let settle!:()=>void;
  const defer=new Promise<void>(resolve=>{settle=resolve});
  const onConfirmed=vi.fn();
  const onDone=vi.fn().mockRejectedValue(new Error("刷新失败"));
  const writes:string[]=[];
  vi.stubGlobal("fetch",vi.fn(async (input:RequestInfo|URL, init?:RequestInit)=>{
    if(init?.method==="POST"){
      writes.push(String(input));await defer;return json({jobId:row.job,state:row.kind==="adopted"?"adopted":"pending_search"},202);
    }
    return json({files:[{fileId:"one",name:"sample",size:9}],recovery:{
      taskVersion:"t1",transferVersion:"v1",...row.review}});
  }));
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><TransferFilePicker taskId="A" single
    onDone={onDone} onSelectTask={()=>undefined} onConfirmed={onConfirmed}/></MemoryRouter></QueryClientProvider>);
  const button=await screen.findByRole("button",{name:row.label});
  fireEvent.click(button);fireEvent.click(button);
  expect(writes).toEqual(["/api/v1/tasks/A/"+row.op]);settle();
  await waitFor(()=>expect(onConfirmed).toHaveBeenCalledWith({kind:row.kind,jobId:row.job},undefined));
  await waitFor(()=>expect(onDone).toHaveBeenCalledTimes(1));
  expect(screen.queryByText("刷新失败")).toBeNull();
  fireEvent.click(button);expect(writes).toHaveLength(1);
});
it("换源缺少新任务 ID 不把 A 当成果，不能构造站外链接",()=>{
  for(const id of [undefined,"media:A","https://untrusted.invalid","media:../file"])
    expect(receiptFor("media:A","replaced",id).jobId).toBeUndefined();
  expect(receiptFor("media:A","confirmed",undefined).jobId).toBe("media:A");
});

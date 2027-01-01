import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { StrmOrphanDialog } from "../features/system/components/StrmOrphanDialog";

afterEach(()=>{cleanup();vi.unstubAllGlobals();});
const root="/api/v1/system/strm/orphans";
describe("单文件本地隔离",()=>{
  it("分别确认移入与还原；不调用旧删除接口，刷新后读取回执",async()=>{
    const calls:{url:string;body:unknown}[]=[];
    let state="preview";
    const base={id:"opaque",path:"/m/example.strm",digest:"digest",expiresAt:100};
    vi.stubGlobal("fetch",vi.fn(async(input:RequestInfo|URL,init?:RequestInit)=>{
      const url=String(input), body=typeof init?.body==="string"?JSON.parse(init.body):null;
      calls.push({url,body});
      let value:unknown;
      if(url===root){value={state:"complete",items:state==="held"?[]:[{path:base.path,rootId:"r",scanId:"s",itemId:"candidate",canPreview:true}]};}
      else if(url===root+"/quarantine"){value={items:state==="preview"?[]:[{...base,state}]};}
      else if(url.endsWith("/restore-preview")){value={...base,ticket:"once"};}
      else if(url.endsWith("/preview")){value={...base,state:"preview"};}
      else if(url.endsWith("/confirm")){state="held";value={...base,state};}
      else if(url.endsWith("/restore")){state="restored";value={...base,state};}
      return new Response(JSON.stringify(value),{headers:{"Content-Type":"application/json"}});
    }));
    const qc=new QueryClient({defaultOptions:{queries:{retry:false}}});
    render(<QueryClientProvider client={qc}><StrmOrphanDialog onClose={()=>{}}/></QueryClientProvider>);
    fireEvent.click(await screen.findByRole("button",{name:"预览隔离"}));
    await screen.findByRole("button",{name:"确认移入隔离区"});
    expect(calls.filter(c=>c.url.endsWith("/confirm"))).toHaveLength(0);
    fireEvent.click(screen.getByRole("button",{name:"取消"}));
    fireEvent.click(screen.getByRole("button",{name:"预览隔离"}));
    fireEvent.click(await screen.findByRole("button",{name:"确认移入隔离区"}));
    fireEvent.click(await screen.findByRole("button",{name:"恢复原位"}));
    fireEvent.click(await screen.findByRole("button",{name:"确认恢复原位"}));
    await waitFor(()=>expect(screen.getByText("已恢复："+base.path)).toBeInTheDocument());
    expect(calls).toContainEqual({url:root+"/quarantine/opaque/confirm",body:{confirm:true,digest:"digest"}});
    expect(calls).toContainEqual({url:root+"/quarantine/opaque/restore",body:{confirm:true,digest:"digest",ticket:"once"}});
    expect(calls.some(c=>c.url.endsWith("/delete"))).toBe(false);
  });
});

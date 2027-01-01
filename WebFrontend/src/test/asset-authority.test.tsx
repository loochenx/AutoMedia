import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach,expect,it,vi } from "vitest";
import { AssetAuthorityRow } from "../features/upgrades/components/AssetAuthorityRow";
import type { Asset } from "../features/upgrades/model/upgradeModel";

const asset: Asset={id:"a",versionId:"a",bindingVersion:1,canBind:true,ownership:"unknown",hasReceipt:true,path:"/local/a.strm",identity:{kind:"tv",tmdb_id:42,season:1}};
const client=()=>new QueryClient({defaultOptions:{queries:{retry:false},mutations:{retry:false}}});
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

it("预演后才允许确认单文件资格，授权和撤回均校验真实回执",async()=>{
  const calls:string[]=[];
  vi.stubGlobal("fetch",async(input:RequestInfo|URL,init:RequestInit)=>{
    const path=String(input);
    calls.push(path);
    const body=JSON.parse(String(init.body));
    if(path.endsWith("/binding-preview")){
      expect(body).toEqual({versionId:"a",version:1,scope:"restore_only"});
      return Response.json({previewId:"p",assetId:"a",version:1,scope:"restore_only",expiresAt:"2027-01-01T10:00:00Z",evidenceSource:"delivery_receipt",title:"Fixture",season:1,episode:2,path:"/local/a.strm",remotePath:"/cloud/a.mkv"});
    }
    if(path.endsWith("/bind")){
      expect(body).toMatchObject({versionId:"a",version:1,scope:"restore_only",confirm:true,previewId:"p"});
      return Response.json({id:body.operationId,assetId:"a",version:2,state:"granted"});
    }
    if(path.endsWith("/revoke")){
      expect(body).toMatchObject({versionId:"a",version:2,scope:"restore_only",confirm:true});
      expect(body.previewId).toBeUndefined();
      return Response.json({id:body.operationId,assetId:"a",version:3,state:"revoked"});
    }
    throw Error("unexpected endpoint");
  });
  const qc=client();
  const page=render(<QueryClientProvider client={qc}><AssetAuthorityRow asset={asset} disabled={false}/></QueryClientProvider>);
  expect(screen.queryByRole("button",{name:"确认授权"})).toBeNull();
  fireEvent.click(screen.getByRole("button",{name:"核验并授权"}));
  await screen.findByText("/cloud/a.mkv");
  expect(calls).toHaveLength(1);
  fireEvent.click(screen.getByRole("button",{name:"确认授权"}));
  await screen.findByText("已登记恢复资格");
  expect(calls).toHaveLength(2);
  page.rerender(<QueryClientProvider client={qc}><AssetAuthorityRow asset={{...asset,bindingVersion:2,grantState:"granted",canBind:false,canRevoke:true}} disabled={false}/></QueryClientProvider>);
  fireEvent.click(screen.getByRole("button",{name:"撤销授权"}));
  expect(calls).toHaveLength(2);
  fireEvent.click(screen.getByRole("button",{name:"确认撤销"}));
  await screen.findByText("授权已撤销");
  expect(calls).toHaveLength(3);
});

it("回执未知时查询同一操作，不重复发送授权",async()=>{
  let op=""; let submits=0;
  vi.stubGlobal("fetch",async(input:RequestInfo|URL,init:RequestInit)=>{
    const url=String(input);
    if(url.endsWith("/binding-preview"))
      return Response.json({previewId:"p",assetId:"a",version:1,scope:"restore_only",expiresAt:"2027-01-01T10:00:00Z",evidenceSource:"delivery_receipt",title:"Fixture",season:1,episode:2,path:"/local/a.strm",remotePath:"/cloud/a.mkv"});
    if(url.endsWith("/bind")){submits++;op=JSON.parse(String(init.body)).operationId;throw Error("连接中断");}
    if(url.endsWith("/binding-operations/"+op))return Response.json({id:op,assetId:"a",version:2,state:"granted"});
    throw Error("unexpected endpoint");
  });
  render(<QueryClientProvider client={client()}><AssetAuthorityRow asset={asset} disabled={false}/></QueryClientProvider>);
  fireEvent.click(screen.getByRole("button",{name:"核验并授权"}));
  fireEvent.click(await screen.findByRole("button",{name:"确认授权"}));
  await screen.findByText("连接中断");
  expect(screen.queryByText("已登记恢复资格")).toBeNull();
  fireEvent.click(screen.getByRole("button",{name:"查询本次回执"}));
  await screen.findByText("已登记恢复资格");
  expect(submits).toBe(1);
});

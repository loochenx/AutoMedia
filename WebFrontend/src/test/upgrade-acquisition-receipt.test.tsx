import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { useUpgradeAcquisitionReceipt } from "../features/upgrades/model/upgradeAcquisitionReceipt";

const ticket="11111111-1111-4111-8111-111111111111";
const alternate="22222222-2222-4222-8222-222222222222";
function Fixture({run}:{run:string}){
  const receipt=useUpgradeAcquisitionReceipt(run);
  return <>
    <span data-testid="address">{useLocation().search}</span>
    <button disabled={receipt.blocked} onClick={()=>receipt.submit(ticket,2,"item-1")}>授权单集</button>
    <button disabled={receipt.blocked} onClick={()=>receipt.submit(alternate,2)}>授权其他批次</button>
    {receipt.feedback}
  </>;
}
function open(run:string,search:string) {
  return render(<QueryClientProvider client={new QueryClient()}>
    <MemoryRouter initialEntries={["/library/upgrades"+search]}><Fixture run={run}/></MemoryRouter>
  </QueryClientProvider>);
}
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

it("无回执先锁定同计划其它获取，换计划不读取原授权，原链接刷新仍只核对原授权",async()=>{
  const posts:Array<{operationId:string}>=[];
  const verification=new Array<URL>();
  let found=false;
  vi.stubGlobal("fetch",async(url:string,init:RequestInit)=>{
    const u=new URL(url,"http://local");
    if(init.method==="POST"){
      posts.push(JSON.parse(String(init.body)));throw new TypeError("断线");
    }
    verification.push(u);
    return found ? Response.json({id:"receipt-1",state:"authorized"}) : Response.json({}, {status:404});
  });
  const first=open("plan-1","?run=plan-1");
  fireEvent.click(screen.getByRole("button",{name:"授权单集"}));
  await screen.findByText(/找不到回执不代表未提交/);
  expect(screen.getByRole("button",{name:"授权其他批次"})).toBeDisabled();
  expect(verification[0].pathname).toContain("/plan-1/acquisition-operations/"+posts[0].operationId);
  expect(verification[0].searchParams.get("itemId")).toBe("item-1");
  expect(verification[0].searchParams.get("version")).toBe("2");
  expect(verification[0].searchParams.get("previewId")).toBe(ticket);
  const url=screen.getByTestId("address").textContent!;
  first.unmount();
  const other=open("plan-2",url);
  expect(screen.queryByRole("region",{name:"获取授权回执"})).not.toBeInTheDocument();
  expect(screen.getByRole("button",{name:"授权其他批次"})).toBeEnabled();
  expect(verification).toHaveLength(1);
  other.unmount();
  found=true;
  open("plan-1",url);
  await screen.findByText("本次获取已授权，原版保留。");
  expect(verification.map(u=>u.toString())).toEqual(Array(2).fill(verification[0].toString()));
  expect(posts).toHaveLength(1);
});

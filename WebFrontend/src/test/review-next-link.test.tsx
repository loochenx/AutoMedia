import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, expect,it,vi } from "vitest";
import { ReviewNextLink } from "../features/jobs/components/ReviewNextLink";

function Route(){
  const location=useLocation();
  return <><span data-testid="address">{location.pathname + location.search}</span><ReviewNextLink/></>;
}

afterEach(cleanup);
it("下一项只走已加载的站内事项，保留待办上下文，不跳外站",()=>{
  render(<MemoryRouter initialEntries={[{pathname:"/jobs/media%3Afirst", state:{
    jobSearch:"view=reviews", reviewTrail:["//not-a-review.invalid","//[","/library/upgrades?run=plan&item=two","/jobs/media%3Athird"],
  }}]}><Route/></MemoryRouter>);
  const next=screen.getByRole("link",{name:"下一项"});
  expect(next).toHaveAttribute("href","/library/upgrades?run=plan&item=two");
  fireEvent.click(next);
  expect(screen.getByTestId("address")).toHaveTextContent("run=plan&item=two");
  fireEvent.click(screen.getByRole("link",{name:"下一项"}));
  expect(screen.getByTestId("address")).toHaveTextContent("/jobs/media%3Athird");
  expect(screen.queryByRole("link",{name:"下一项"})).toBeNull();
});

it("跨页只查当前游标后的待办，已经完成的旧条目不进入下一项",async()=>{
  const calls:string[]=[];
  const fetch=vi.fn(async(input:RequestInfo|URL,init?:RequestInit)=>{
    expect(init?.method||"GET").toBe("GET");
    calls.push(String(input));
    return new Response(JSON.stringify({items:[{id:"job:new",kind:"job",title:"新待办",reason:null,
      ownerId:"new",itemId:null,cursor:"last",updatedAt:"today"}],total:1,nextCursor:null,asOf:"now"}),{status:200,headers:{"Content-Type":"application/json"}});
  });
  vi.stubGlobal("fetch",fetch);
  try{
    render(<MemoryRouter initialEntries={[{pathname:"/jobs/previous",state:{
      jobSearch:"state=attention",decision:{scope:"all",cursor:"boundary",hasMore:true},
    }}]}><Route/></MemoryRouter>);
    fireEvent.click(screen.getByRole("button",{name:"下一项"}));
    await waitFor(()=>expect(screen.getByTestId("address")).toHaveTextContent("/jobs/job%3Anew"));
    expect(calls).toEqual(["/api/v1/reviews/inbox?scope=all&limit=1&cursor=boundary"]);
    expect(screen.queryByRole("button",{name:"下一项"})).toBeNull();
    expect(screen.getByRole("link",{name:"返回待办"})).toHaveAttribute("href","/jobs?state=attention&after=boundary");
  }finally{vi.unstubAllGlobals();}
});

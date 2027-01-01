import { fireEvent, render, screen, cleanup } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { MemoryRouter } from "react-router-dom";
import { afterEach,expect,it,vi } from "vitest";
import { VersionCandidateAction } from "../features/upgrades/components/VersionCandidateAction";
import type { Asset } from "../features/upgrades/model/upgradeModel";
const current:Asset={id:"cur",path:"/library/a.strm",ownership:"unknown",identity:{kind:"tv",tmdb_id:42,season:1},grantState:"granted",grantScope:"restore_only",bindingVersion:2,canRegisterVersion:true};
const plan={id:"p",digest:"a".repeat(64),currentAssetId:"cur",candidateAssetId:"candidate_p",remoteId:"123",remotePath:"/cloud/a.mkv",size:100,season:1,episode:1,grantVersion:2,cloudMoved:false,state:"preview"};
afterEach(()=>{cleanup();vi.unstubAllGlobals()});
it("核对一个明确fid，登记前展示真实位置，确认后才能进入回收选项",async()=>{
 const paths:string[]=[];
 vi.stubGlobal("fetch",async(input:RequestInfo|URL,init:RequestInit)=>{
  const url=String(input);paths.push(url);
  if(url.endsWith("/preview")){expect(JSON.parse(String(init.body))).toEqual({fileId:"123",grantVersion:2});return Response.json(plan);}
  if(url.endsWith("/register")){expect(JSON.parse(String(init.body))).toEqual({operationId:"p",digest:plan.digest,confirm:true});return Response.json({...plan,state:"registered"});}
  throw Error("unexpected endpoint");
 });
 render(<MemoryRouter><VersionCandidateAction asset={current} disabled={false}/></MemoryRouter>);
 fireEvent.click(screen.getByRole("button",{name:"登记保留版本"}));
 fireEvent.change(screen.getByRole("textbox"),{target:{value:"123"}});
 fireEvent.click(screen.getByRole("button",{name:"核对文件"}));
 await screen.findByText("/cloud/a.mkv");
 expect(paths).toHaveLength(1);
 expect(screen.queryByRole("link",{name:"查看保留版本"})).toBeNull();
 fireEvent.click(screen.getByRole("button",{name:"确认登记"}));
 await screen.findByRole("link",{name:"查看保留版本"});
 expect(paths).toHaveLength(2);
});

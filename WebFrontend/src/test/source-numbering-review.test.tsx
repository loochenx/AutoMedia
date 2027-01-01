import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { SourceNumberingReview } from "../features/episodes/components/SourceNumberingReview";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("previews a finite range, sends only its token, and reports the matched task count", async () => {
  const writes: unknown[] = [];
  let saved = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "PUT") {
      writes.push([String(input), JSON.parse(String(init.body))]);
      saved = true;
      return Response.json({ confirmed: 3, rematched: 1, transferAuthorized: false });
    }
    return Response.json({ reviews: [], proposals: [{
      token: "opaque", releaseLabel: "Example", resourceId: "origin-resource", statementId: "statement",
      sourceSeason: 2, pairs: [12, 13, 14].map(n => ({
        sourceEpisode: n, targetSeason: 1, targetEpisode: n + 53, alreadyConfirmed: saved,
        releaseDate: "2026-07-11", airDate: "2026-07-10",
      })),
    }] });
  }));
  const client = new QueryClient({defaultOptions: {queries: { retry: false }}});
  render(<QueryClientProvider client={client}><MemoryRouter>
    <SourceNumberingReview tmdbId={21} readOnly={false} />
  </MemoryRouter></QueryClientProvider>);
  fireEvent.click(screen.getByText("来源编号核对"));
  const button = await screen.findByRole("button", {name:"确认这 3 集的编号"});
  expect(writes).toHaveLength(0);
  fireEvent.click(button);
  const dialog = await screen.findByRole("dialog", {name:"确认这段来源编号"});
  fireEvent.click(within(dialog).getByRole("button",{name:"确认编号"}));
  expect(await screen.findByText("已确认 3 集编号，更新 1 个缺集任务。未提交转存。")).toBeInTheDocument();
  expect(writes).toEqual([[ "/api/v1/resources/origin-resource/source-numbering-review", {statementId:"statement",token:"opaque"}]]);
});

it("只展示当前集所属的提案；确认显式带任务快照且不提交转存", async () => {
  const writes:unknown[]=[];
  const fetcher=vi.fn(async(input:RequestInfo|URL,init?:RequestInit)=>{
    if(init?.method==="PUT"){
      writes.push([String(input),JSON.parse(String(init.body))]);
      return Response.json({confirmed:1,rematched:1,transferAuthorized:false});
    }
    return Response.json({reviews:[],proposals:[7,20].map(n=>({token:"r"+n,resourceId:"id"+n,statementId:"s"+n,
      releaseLabel:"提案"+n,sourceSeason:2,pairs:[{sourceEpisode:n,targetSeason:1,targetEpisode:n,airDate:"2026-12-14",releaseDate:"2026-12-15"}]}))});
  });
  vi.stubGlobal("fetch",fetcher);
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><MemoryRouter>
    <SourceNumberingReview tmdbId={21} readOnly={false} focus={{season:1,episode:7,taskId:"t",updatedAt:"revision"}}/>
  </MemoryRouter></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("button",{name:"确认这 1 集的编号"}));
  expect(screen.queryByText(/提案20/)).not.toBeInTheDocument();
  expect(writes).toEqual([]);
  fireEvent.click(within(screen.getByRole("dialog")).getByRole("button",{name:"确认编号"}));
  await screen.findByText("已确认 1 集编号，更新 1 个缺集任务。未提交转存。");
  expect(writes).toEqual([["/api/v1/resources/id7/source-numbering-review",
    {statementId:"s7",token:"r7",decision:{taskId:"t",updatedAt:"revision"}}]]);
});

it("人工归类按单条资源核对，不声称日期一致或已经转存", async () => {
  const calls:string[]=[];
  vi.stubGlobal("fetch",vi.fn(async(input:RequestInfo|URL,init?:RequestInit)=>{
    if(init?.method==="PUT"){calls.push(String(input));return Response.json({confirmed:1,rematched:0,transferAuthorized:false});}
    return Response.json({reviews:[],proposals:[{token:"evidence1",resourceId:"r",statementId:"r",evidenceKind:"manual_resource_binding",releaseLabel:"示例.S02E09",sourceSeason:2,pairs:[{sourceEpisode:9,targetSeason:1,targetEpisode:3,alreadyConfirmed:false,episodeId:"ep",airDate:"",releaseDate:"",statementIds:["r"]}]}]});
  }));
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><MemoryRouter>
    <SourceNumberingReview tmdbId={11} readOnly={false}/>
  </MemoryRouter></QueryClientProvider>);
  fireEvent.click(screen.getByText("来源编号核对"));
  expect(await screen.findByText(/资源标题与人工归类的集数不同/)).toBeVisible();
  expect(screen.queryByText(/发布日期与主条目排期/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button",{name:"确认这 1 集的编号"}));
  fireEvent.click(within(screen.getByRole("dialog")).getByRole("button",{name:"确认编号"}));
  expect(await screen.findByText("已记录这条资源的编号，未发起转存。")).toBeInTheDocument();
  expect(calls).toEqual(["/api/v1/resources/r/source-numbering-review"]);
});

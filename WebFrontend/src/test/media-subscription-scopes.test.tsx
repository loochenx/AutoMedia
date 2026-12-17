import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { MediaDetailPage } from "../pages/MediaDetailPage";
import { TmdbDetailPage } from "../pages/TmdbDetailPage";

const scope = (subscriptionId: string, season: number | null, startEpisode = 1) =>
  ({subscriptionId, title:"同名剧", season, startEpisode});
const whole = scope("all-seasons", null), second = scope("only-S2", 2, 4), paused = scope("paused-S3", 3);
const episode = (season: number, ep: number, status = "not_in_library") =>
  ({season, episode:ep, title:`标题 ${season}-${ep}`, aired:status !== "not_aired", status});
function show(media: object, entry = "/library/l123") {
  const fetch = vi.fn(async (input: RequestInfo | URL) => new Response(JSON.stringify(String(input).includes("/library/") ?
    {id:"l123",tmdbId:901,title:"同名剧",kind:"tv",...media} : {id:901,mediaType:"tv",title:"同名剧",seasons:[{season:2,name:"第 2 季",episodeCount:4}]}),
    {headers:{"Content-Type":"application/json"}}));
  vi.stubGlobal("fetch",fetch);
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><MemoryRouter initialEntries={[entry]}><Routes>
    <Route path="/library/:mediaId" element={<MediaDetailPage />} />
    <Route path="/subscriptions/tmdb/:mediaType/:tmdbId" element={<TmdbDetailPage />} />
  </Routes></MemoryRouter></QueryClientProvider>);
  return fetch;
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("整剧和季订阅重叠时仍可在恰当范围核对；已交付和未播不输出本集操作", async () => {
  show({subscriptionTracked:true,gapScopes:[whole,second],subscriptionScopes:[whole,second,paused],
    episodes:[episode(1,1),episode(2,3),episode(2,4),episode(2,5,"completed"),episode(2,6,"not_aired")]});
  await screen.findByRole("heading",{name:"同名剧"});
  const card = (name: string) => screen.getByText(name).closest(".episode")!;
  expect(card("标题 2-3").querySelector("a")?.getAttribute("href")).toBe("/subscriptions/gaps?subscriptionId=all-seasons&season=2&episode=3");
  const row = card("标题 2-4");
  expect(row.querySelector("summary")).toHaveTextContent("核对本集：选择范围");
  for(const id of ["all-seasons","only-S2"])
    expect(row.querySelector(`a[href$="subscriptionId=${id}&season=2&episode=4"]`)).not.toBeNull();
  expect(card("标题 2-5").querySelector("a")).toBeNull();
  expect(card("标题 2-6").querySelector("a")).toBeNull();
  const secondSeason = card("标题 2-4").closest(".episode-season")!;
  expect(secondSeason.querySelector('a[href="/subscriptions/gaps?subscriptionId=only-S2&season=2"]')).not.toBeNull();
  expect(document.querySelector('a[href^="/subscriptions/paused-S3"]')).not.toBeNull();
  expect(document.querySelector('a[href*="subscriptionId=paused-S3"]')).toBeNull();
});

it("媒体库追更只进入选季，不会单击就创建整剧，能回到同一作品", async () => {
  const fetch = show({subscriptionTracked:false, episodes:[]}, "/library/l123?kind=tv&status=partial&receipt=job%3Aunrelated");
  fireEvent.click(await screen.findByRole("link",{name:"追更订阅"}));
  expect(await screen.findByLabelText("订阅季")).toHaveValue("2");
  expect(screen.getByRole("link",{name:"返回媒体详情"})).toHaveAttribute("href","/library/l123?kind=tv&status=partial");
  expect(fetch.mock.calls.some(([url])=>String(url).endsWith("/subscribe"))).toBe(false);
});

it("只有同名关联提示而没有可信 ID 时，不猜订阅也不再创建", async () => {
  show({subscriptionTracked:true, episodes:[episode(1,1)]});
  await screen.findByRole("heading",{name:"同名剧"});
  expect(screen.queryByRole("link",{name:"查看订阅"})).toBeNull();
  expect(screen.queryByRole("link",{name:"追更订阅"})).toBeNull();
  expect(within(screen.getByText("标题 1-1").closest(".episode") as HTMLElement).queryByRole("link")).toBeNull();
});

import { expect,it } from "vitest";
import type { Decision } from "../features/jobs/decisionInbox";
import { numberingCards,type NumberingPreview } from "../features/jobs/numberingDecisionGroups";

const row=(n:number,extra:Partial<Decision>={}):Decision=>({id:"media:t"+n,kind:"media",reason:"episode_mapping",
  subscriptionId:"one",ownerId:"t"+n,itemId:null,cursor:"cursor"+n,updatedAt:"1",numberingTmdbId:42,numberingEpisodeId:"e"+n,
  season:1,episode:n,title:"测试 · S01E"+n,...extra});
const preview:NumberingPreview={releaseLabel:"A",reviews:[],proposals:[{token:"proof",sourceSeason:2,resourceId:"r",statementId:"s",
  releaseLabel:"A",pairs:[60,61,62].map(n=>({sourceEpisode:n-55,targetSeason:1,targetEpisode:n,episodeId:"e"+n,
  releaseDate:"2026-01-01",airDate:"2026-01-01",alreadyConfirmed:false,statementIds:["s"+n],title:null}))}]};
const evidence=new Map([[42,preview]]);
it("only groups a complete, consecutive, unambiguous proved segment with stable original cursors",()=>{
  const rows=[row(62),row(61),row(60)];
  const cards=numberingCards(rows,evidence);
  expect(cards).toHaveLength(1);expect(cards[0].members).toEqual(rows);expect(cards[0].proposal?.token).toBe("proof");
});
it("does not infer a batch from a title, season, similar dates, partial page, stale pair or competing proof",()=>{
  for(const rows of [[row(60),row(62)],[row(60),row(61),row(62,{subscriptionId:"other"})],
    [row(60),row(61),row(62,{numberingEpisodeId:"elsewhere"})],[row(60),row(61,{reason:"source_choice"}),row(62)],
    [row(60),row(62),row(62)],[row(60),row(61),row(62,{numberingTmdbId:99})]]){
    expect(numberingCards(rows,evidence).length).toBe(rows.length);
  }
  const three=[row(60),row(61),row(62)];
  expect(numberingCards(three,new Map())).toHaveLength(3);
  expect(numberingCards(three,new Map([[42,{...preview,proposals:[...preview.proposals,{...preview.proposals[0],token:"other"}]}]]))).toHaveLength(3);
});

it("copied decision links preserve only supported gap list filters, never a write or redirect",async()=>{
  const {decisionOrigin,decisionHref}=await import("../features/jobs/decisionInbox");
  const path="/subscriptions/gaps?subscriptionId=one&season=1&episode=3&filter=attention&offset=30";
  expect(decisionOrigin(path+"&action=check-transfer&task=other&returnTo=untrusted")).toBe(path);
  expect(new URL(decisionHref("media:t3",undefined,undefined,path),"http://local").searchParams.get("returnTo")).toBe(path);
  expect(decisionOrigin("//[")).toBeNull();
  expect(decisionOrigin("https://external.invalid")).toBeNull();
});

it("preserves recognized resource filters and the subscription keyword, but discards commands and unrecognized values", async () => {
  const {decisionOrigin}=await import("../features/jobs/decisionInbox");
  const resources="/resources?query=sample&cloudType=115&transferType=share&provider=telegram&linkState=ok";
  expect(decisionOrigin(resources+"&action=verify&accessCode=private")).toBe(resources);
  expect(decisionOrigin("/resources?cloudType=example.invalid&provider=unknown")).toBe("/resources");
  expect(decisionOrigin("/subscriptions?q=example&action=delete")).toBe("/subscriptions?q=example");
  expect(decisionOrigin("/jobs?q=example")).toBe("/jobs");
});

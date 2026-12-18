import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

const tabs = ["115","player","pansou","sources","telegram","channels","bot","paths","network","resources","retention"];
const paths = [
  "/library","/library/assets","/library/upgrades?work=tv-42","/library/import","/library/import/history/history-1","/library/media-1",
  "/subscriptions","/subscriptions?status=archived","/subscriptions/gaps","/subscriptions/add","/subscriptions/tmdb/tv/271016?discover=1&q=九门","/subscriptions/sub-1",
  "/resources","/resources?view=files","/resources?view=recycle","/resources?view=transfers","/resources/res-1",
  "/jobs?state=running","/jobs?state=attention","/jobs?state=waiting","/jobs?state=done","/jobs/decisions/media:layout-case","/jobs/job:mobile-1",
  "/manage","/manage?view=logs","/maintenance","/manage/updates",
  ...tabs.map(t=>"/config?tab="+t),
];
for(const width of [320,390,1440]) test("measure "+width,async({page})=>{
  test.setTimeout(100_000);
  const fixture=await installMobileFixtures(page);
  fixture.showcase=true;
  await page.route("**/api/v1/subscriptions/gaps?*",r=>r.fulfill({json:{items:[],counts:{all:0,waiting:0,unavailable:0,review:0,processing:0},total:0,inventoryBlocked:0,outcomes:[]}}));
  await page.route("**/api/v1/reviews/inbox?*",r=>r.fulfill({json:{items:[{id:"media:layout-case",ownerId:"layout-case",kind:"media",title:"版式验收 S01E01",reason:"source_choice",subscriptionId:"sub-1",season:1,episode:1,updatedAt:"layout-ed1",cursor:"layout"}],total:1,nextCursor:null}}));
  await page.route("**/api/v1/tasks/layout-case/candidates",r=>r.fulfill({json:[{id:"layout-source",title:"已确认的资源候选",transferType:"magnet",linkCheckApplicable:false}]}));
  await page.route("**/api/v1/storage/resources?*",r=>r.fulfill({json:{items:[{id:"layout-file",path:"/library/例子.mkv",state:"delivered",ownership:"system",references_count:1}],total:1}}));
  await page.route("**/api/v1/upgrade-assets",r=>r.fulfill({json:[{id:"layout-media",path:"剧集/布局测试剧/S01E04.strm",ownership:"system",identity:{kind:"tv",tmdb_id:42,season:1}}]}));
  await page.route("**/api/v1/system/updates",r=>r.fulfill({json:{available:true,connected:true,automatic:false,suiteAutomatic:false,run:null,components:[{id:"pansou",name:"PanSou",currentVersion:"v1.0.0",latestVersion:"v1.0.0",canUpdate:true,updateAvailable:false}]}}));
  let unsafe="";
  await page.route("**/*",r=>{
    const request=r.request(), url=new URL(request.url());
    if(url.origin!=="http://127.0.0.1:4262" || request.method()!=="GET"){unsafe=request.method()+" "+url.pathname;return r.abort();}
    return r.fallback();
  });
  await page.setViewportSize({width,height:844});
  const results=[];
  for(const path of paths){
    await page.goto(path);await page.waitForLoadState("networkidle");
    const metrics=await page.evaluate(()=>{
      const main=document.querySelector("main")!;
      const head=main.querySelector(".page-header");
      if(!head)return {missing:main.innerText.slice(0,180)};
      const rect=(e:Element)=>e.getBoundingClientRect();
      const visible=(e:Element)=>{const closed=e.closest("details:not([open])");return rect(e).width>0&&rect(e).height>0&&(!closed||e===closed||closed.querySelector(":scope > summary")?.contains(e));};
      const round=(n:number)=>Math.round(n*10)/10;
      const cb=rect(head);const tb=rect(document.querySelector(".app-topbar")!);
      const cs=getComputedStyle(main);const mb=rect(main);
      const actions=Array.from(main.querySelectorAll("button,.button-link")).filter(visible)
        .filter(el=>!el.matches(".poster-card,.resource-row,.job-card-main,.job-title")&&!el.closest(".segmented,.module-tabs,.tabs,dialog"))
        .map(el=>({label:el.textContent?.trim().slice(0,22)||el.getAttribute("aria-label"),
            w:round(rect(el).width),h:round(rect(el).height),roles:el.className})).slice(0,16);
      const panels=Array.from(main.querySelectorAll(".panel:not(.settings-form)")).filter(visible);
      const nested=panels.map(el=>{let depth=0;for(let p=el.parentElement;p&&p!==main;p=p.parentElement){if(p.matches(".panel:not(.settings-form),.form-section"))depth++}return depth;});
      const frames = Array.from(main.querySelectorAll(".panel,.form-section,.secondary-details,.job-card,.list-row,.detail-hero,.origin-card,.upgrade-ticket")).filter(e=>{
        if(!visible(e))return false;
        const s=getComputedStyle(e);
        return ["borderTopWidth","borderBottomWidth","borderLeftWidth","borderRightWidth"].every(side=>s[side as keyof CSSStyleDeclaration]!=="0px");
      });
      const frameDepth=frames.map(e=>frames.filter(p=>p===e||p.contains(e)).length);
      // Gutters of the outer content rail, and the first rendered block after header.
      const after=head.nextElementSibling;
      return {title:head.querySelector("h1")?.textContent,headLeft:round(cb.left-mb.left),headRight:round(mb.right-cb.right),
        topbarRight:getComputedStyle(document.querySelector(".app-topbar")!).paddingRight,
        rail:[cs.paddingLeft,cs.paddingRight],titleTop:round(cb.top-tb.bottom),
        headingMargin:getComputedStyle(head).marginBottom,
        next:after&&visible(after)?round(rect(after).top-cb.bottom):null,
        blockGaps:panels.slice(1,6).map((e,i)=>e.parentElement===panels[i].parentElement?round(rect(e).top-rect(panels[i]).bottom):null),
        panelPads:panels.slice(0,7).map(e=>getComputedStyle(e).paddingInlineStart),nested:Math.max(0,...nested),frameDepth:Math.max(0,...frameDepth),controls:actions,
        failure:main.querySelector("[role=alert]")?.textContent?.slice(0,85),overflow:document.documentElement.scrollWidth>innerWidth,
      };
    });
    results.push({path,...metrics});
  }
  console.log("LAYOUT="+JSON.stringify({width,results}));
  expect(results.filter(r=>"missing" in r)).toEqual([]);
  expect(unsafe).toBe("");
});

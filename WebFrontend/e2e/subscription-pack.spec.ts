import { expect, test } from "@playwright/test";

const detail = {
  id: "sub-1", title: "补集测试剧", kind: "tv", season: 1, enabled: true,
  episodes: [{ season: 1, episode: 4, status: "waiting_resource", taskId: "task-4" }],
};
const pack = {
  state: "succeeded",
  preview: {
    url: "https://115.com/s/example", wantedCount: 1, matchedCount: 1,
    rows: [{
      taskId: "task-4", season: 1, episode: 4, status: "matched", selected: false,
      fileId: "file-4", fileName: "S01E04.mp4",
      options: [{ fileId: "file-4", name: "S01E04.mp4", path: "S01E04.mp4", size: 4 }],
    }],
  },
};

test("手动补集受理扫描和转存后直接进入下一步", async ({ page }) => {
  const writes: string[] = [];
  await page.route("**/api/v1/**", route => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/api/v1/auth/session") return route.fulfill({ json: { authenticated: true, csrfToken: "test" } });
    if (pathname.endsWith("/pack/scan") && route.request().method() === "POST") {
      writes.push("scan");
      return route.fulfill({ status: 202, json: { jobId: "job:scan-1" } });
    }
    if (pathname.endsWith("/pack/scan")) return route.fulfill({ json: { scan: null } });
    if (pathname.includes("/pack/scan/")) return route.fulfill({ json: pack });
    if (pathname.endsWith("/pack/commit")) {
      writes.push("commit");
      expect(route.request().postDataJSON().selections).toEqual([{ taskId: "task-4", fileId: "file-4", fileName: "S01E04.mp4" }]);
      return route.fulfill({ json: { episodeCount: 1 } });
    }
    if (pathname === "/api/v1/subscriptions/sub-1") return route.fulfill({ json: detail });
    if (pathname === "/api/v1/jobs/track") return route.fulfill({ json: { items: [], missingIds: [] } });
    return route.fulfill({ json: {} });
  });

  await page.goto("/subscriptions/sub-1?action=pack");
  await page.getByRole("textbox", { name: "分享链接" }).fill("https://115.com/s/example");
  await page.getByRole("button", { name: "开始扫描" }).click();
  await expect(page).toHaveURL(/scan=job%3Ascan-1/);
  await page.getByRole("checkbox", { name: "选中 S01E04" }).check();
  await page.getByRole("button", { name: "转存选中的 1 集" }).click();
  await expect(page).toHaveURL(/\/subscriptions\/sub-1$/);
  await expect(page.getByRole("dialog", { name: "有尚未保存的修改" })).toHaveCount(0);
  expect(writes).toEqual(["scan", "commit"]);
});

test("批量补集保留同一订阅的两个扫描，错配离线链接须手动选中", async ({ page }) => {
  const matching = {
    subscriptionId: "sub-1", title: detail.title, kind: "tv", titleAgrees: true,
    fills: [{ taskId: "task-4", season: 1, episode: 4 }],
  };
  const shares = ["https://115.com/s/first", "https://115.com/s/second"];
  const jobs = ["job:first", "job:second"];
  const submissions: unknown[] = [];
  await page.route("**/api/v1/**", route => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/api/v1/auth/session") return route.fulfill({ json: { authenticated: true, csrfToken: "test" } });
    if (pathname === "/api/v1/resources") return route.fulfill({ json: { items: [], total: 0, nextCursor: null } });
    if (pathname === "/api/v1/subscriptions") return route.fulfill({ json: [{ ...detail, missingCount: 1 }] });
    if (pathname.endsWith("/message/preview")) return route.fulfill({
      json: { linkCount: 4, subscriptionCount: 1, rows: [
        ...shares.map(url => ({ url, transferType: "share", matches: [matching] })),
        { url: "https://115.com/s/skip", transferType: "share", matches: [matching] },
        { url: "ed2k://|file|fixture.avi|123|0123456789abcdef0123456789abcdef|/", transferType: "ed2k", matches: [{ ...matching, titleAgrees: false }] },
      ] },
    });
    if (pathname.endsWith("/message/commit")) {
      submissions.push(route.request().postDataJSON().selections);
      return route.fulfill({ json: { attachedTaskCount: 0, scanJobs: jobs.map(jobId => ({ subscriptionId: "sub-1", title: detail.title, jobId })) } });
    }
    if (pathname.includes("/pack/scan/")) return route.fulfill({ json: pack });
    return route.fulfill({ json: {} });
  });

  await page.goto("/resources?action=message");
  await page.getByLabel("消息原文").fill(shares.join("\n"));
  await page.getByRole("checkbox", { name: /比对 补集测试剧/ }).check();
  await page.getByRole("button", { name: "看看能补什么" }).click();
  const mismatch = page.getByRole("checkbox", { name: /用 电驴/ });
  await expect(mismatch).not.toBeChecked();
  await mismatch.check();
  await page.getByRole("checkbox", { name: /用 115 分享 skip/ }).uncheck();
  await expect(page.getByRole("button", { name: "选择操作", exact: true })).toBeDisabled();
  await page.getByRole("radio", { name: "扫描分享" }).check();
  await page.getByRole("button", { name: "扫描 2 个分享", exact: true }).click();
  await expect(page.getByText("已受理", { exact: true })).toHaveCount(2);
  await expect(page.getByRole("button", { name: /离线下载/ })).toBeEnabled();
  await page.getByRole("button", { name: "查看本批进度" }).click();
  await expect(page.getByRole("button", { name: "补集测试剧 · 扫描 2" })).toBeVisible();
  await page.getByRole("button", { name: "补集测试剧 · 扫描 2" }).click();
  await expect(page).toHaveURL(/scan=job%3Asecond/);
  await page.reload();
  await expect(page.getByRole("button", { name: "补集测试剧 · 扫描 2" })).toHaveAttribute("aria-pressed", "true");
  expect(submissions).toEqual([shares.map(url => ({ url, subscriptionId: "sub-1", taskIds: [], action: "scan_share" }))]);
});

test("40 集中已入库 10 集、待核对 1 集，断线只查 29 集的原授权",async({page})=>{
  const candidates=Array.from({length:30},(_,index)=>{
    const ep=index+11;
    const name="S01E"+String(ep).padStart(2,"0")+".mp4";
    return {
      taskId:"task-"+ep, season:1,episode:ep,status:ep===40?"season_unknown":"matched",
      selected:ep!==40,fileId:ep===40?null:"file-"+ep,fileName:ep===40?null:name,
      options:ep===40 ? [] : [{fileId:"file-"+ep,name,path:name,size:ep}],
    };
  });
  const submissions:Array<{operationId:string;selections:{taskId:string}[]}>=[];
  await page.route("**/api/v1/**",route=>{
    const {pathname}=new URL(route.request().url());
    if(pathname==="/api/v1/auth/session") return route.fulfill({json:{authenticated:true,csrfToken:"test"}});
    if(pathname==="/api/v1/subscriptions/sub-1") return route.fulfill({json:detail});
    if(pathname.includes("/pack/scan/")) return route.fulfill({json:{state:"succeeded",preview:{
      url:"https://115.com/s/example",wantedCount:30,matchedCount:29,seasonUnknownCount:1,rows:candidates,
    }}});
    if(pathname.endsWith("/pack/commit")){
      submissions.push(route.request().postDataJSON());
      return route.abort("connectionreset");
    }
    if(pathname.endsWith("/pack/operations/"+submissions[0]?.operationId)) return route.fulfill({json:{
      transferId:"receipt-transfer",targetDir:"/example",episodeCount:29,fileCount:29,
    }});
    return route.fulfill({json:{}});
  });
  await page.goto("/subscriptions/sub-1?action=pack&scan=job%3Aforty");
  await expect(page.getByRole("checkbox",{name:"选中 S01E10"})).toHaveCount(0);
  await expect(page.getByRole("checkbox",{name:"选中 S01E40"})).toBeDisabled();
  await page.getByRole("button",{name:"转存选中的 29 集"}).click();
  await expect(page.getByRole("link",{name:"查看获取批次"})).toBeVisible();
  await page.getByRole("button",{name:"关闭",exact:true}).click();
  await expect(page.getByRole("button",{name:"核对上次补集"})).toBeVisible();
  await page.reload();
  await page.getByRole("button",{name:"核对上次补集"}).click();
  await expect(page.getByRole("button",{name:"开始扫描"})).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("link",{name:"查看获取批次"})).toHaveAttribute("href","/resources?view=transfers&batch=receipt-transfer");
  await page.getByRole("button",{name:"完成",exact:true}).click();
  await page.reload();
  await expect(page.getByRole("link",{name:"查看本次获取批次"})).toHaveAttribute("href","/resources?view=transfers&batch=receipt-transfer");
  expect(submissions).toHaveLength(1);
  expect(submissions[0].selections.map(item=>item.taskId)).toEqual(Array.from({length:29},(_,i)=>"task-"+(i+11)));
});

test("同一订阅跨扫描切换并刷新，断线的授权只属于原扫描", async ({page}) => {
  const commits: string[] = [];
  const reads: string[] = [];
  await page.route("**/api/v1/**",route=>{
    const {pathname}=new URL(route.request().url());
    if(pathname==="/api/v1/auth/session") return route.fulfill({json:{authenticated:true,csrfToken:"test"}});
    if(pathname==="/api/v1/resources") return route.fulfill({json:{items:[],total:0,nextCursor:null}});
    if(pathname==="/api/v1/subscriptions") return route.fulfill({json:[detail]});
    if(pathname.includes("/pack/scan/")) return route.fulfill({json:pack});
    if(pathname.endsWith("/pack/commit")){
      commits.push(route.request().postDataJSON().operationId);
      return route.abort("connectionreset");
    }
    if(pathname.includes("/pack/operations/")){
      reads.push(pathname);
      return route.fulfill({json:{transferId:"batch-first",episodeCount:1}});
    }
    return route.fulfill({json:{}});
  });
  await page.goto("/resources?action=message&batchScan=sub-1%2Cfirst&batchScan=sub-1%2Csecond&scan=first");
  await page.getByRole("checkbox",{name:"选中 S01E04"}).check();
  await page.getByRole("button",{name:"转存选中的 1 集"}).click();
  await expect(page.getByRole("link",{name:"查看获取批次"})).toHaveAttribute("href","/resources?view=transfers&batch=batch-first");
  await page.getByRole("button",{name:"补集测试剧 · 扫描 2"}).click();
  await expect(page.getByRole("checkbox",{name:"选中 S01E04"})).not.toBeChecked();
  await expect(page.getByRole("link",{name:"查看获取批次"})).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("button",{name:"补集测试剧 · 扫描 2"})).toHaveAttribute("aria-pressed","true");
  await page.getByRole("button",{name:"补集测试剧 · 扫描 1"}).click();
  await expect(page.getByRole("link",{name:"查看获取批次"})).toHaveAttribute("href","/resources?view=transfers&batch=batch-first");
  expect(commits).toHaveLength(1);
  expect(new Set(reads)).toEqual(new Set(["/api/v1/subscriptions/sub-1/pack/operations/"+commits[0]]));
});

for (const fromHistory of [false, true]) {
  test(`磁力${fromHistory ? "复用历史清单" : "补充种子"}后仍需主动授权，回执超时只读核对`, async ({page}) => {
    const url = "magnet:?xt=urn:btih:" + "a".repeat(40) + "&dn=Pioneer.One.S01E06.Xvid-VODO";
    const mainPath = "Pioneer.One.S01E06.Xvid-VODO/Pioneer.One.S01E06.Xvid-VODO.avi";
    const manifest = Buffer.from("synthetic manifest");
    const fingerprint = "b".repeat(64);
    let commits = 0, reads = 0, previews = 0;
    await page.route("**/api/v1/**", route => {
      const path = new URL(route.request().url()).pathname;
      if (path.endsWith("/auth/session")) return route.fulfill({json: {authenticated: true, csrfToken: "test"}});
      if (path.endsWith("/resources")) return route.fulfill({json: {items: [], total: 0, nextCursor: null}});
      if (path.endsWith("/subscriptions")) return route.fulfill({json: [{...detail, title: "Pioneer One", missingCount: 1}]});
      if (path.endsWith("/message/preview")) {
        previews++;
        const body = route.request().postDataJSON();
        expect(body.text).toBe(url);
        expect(body.subscriptionIds).toEqual(["sub-1"]);
        const attached = Boolean(body.torrentMetadata);
        if (fromHistory) expect(attached).toBe(false);
        if (attached) expect(body.torrentMetadata).toBe(manifest.toString("base64"));
        return route.fulfill({json: {linkCount: 1, subscriptionCount: 1, rows: [{
          url, transferType: "magnet", issue: (attached || fromHistory) ? null : "torrent_metadata_required",
          torrentScope: (attached || fromHistory) ? {evidenceSource: fromHistory ? "registered_history" : null, infoHash: "a".repeat(40), fingerprint, mainPath,
            mainSize: 346630728, fileCount: 4, totalBytes: 354800100} : null,
          matches: (attached || fromHistory) ? [{subscriptionId: "sub-1", title: "Pioneer One", titleAgrees: true, kind: "tv",
            fills: [{taskId: "e6", season: 1, episode: 6}]}] : [],
        }] }});
      }
      if (path.endsWith("/message/commit")) {
        commits++;
        const body = route.request().postDataJSON();
        expect(body.text).toBe(url);
        expect(body.torrentMetadata).toBe(fromHistory ? undefined : manifest.toString("base64"));
        expect(body.selections).toEqual([{url, subscriptionId: "sub-1", action: "offline_download",
          taskIds: ["e6"], torrentFingerprint: fingerprint}]);
        return route.fulfill({status: 503, json: {detail: "回执超时"}});
      }
      if (path.includes("/message/operations/")) {
        reads++;
        return route.fulfill({status: 404, json: {detail: "原提交仍待核对"}});
      }
      return route.fulfill({json: {}});
    });
    await page.goto("/resources?action=message");
    await page.getByLabel("消息原文").fill(url);
    await page.getByRole("checkbox", {name: /比对 Pioneer One/}).check();
    await page.getByRole("button", {name: "看看能补什么"}).click();
    if (fromHistory) {
      await expect(page.getByText("补充种子文件（可选）")).toHaveCount(0);
    } else {
      await page.getByText("补充种子文件（可选）").click();
      await page.getByLabel(/选择配套的 .torrent 文件/).setInputFiles({
        name: "episode.torrent", mimeType: "application/x-bittorrent", buffer: manifest,
      });
    }
    await expect(page.getByText(/已核对正片：Pioneer.One.S01E06/)).toBeVisible();
    await expect(page.getByText(/115 将下载整个种子：4 个文件/)).toBeVisible();
    const choice = page.getByRole("checkbox", {name: /补 Pioneer One/});
    await expect(choice).not.toBeChecked();
    await choice.check();
    expect(commits).toBe(0);
    expect(previews).toBe(fromHistory ? 1 : 2);
    await page.getByRole("button", {name: "离线下载 · 1 项"}).click();
    await expect(page.getByText(/请勿重复提交/)).toBeVisible();
    await page.getByRole("button", {name: "再次核对回执"}).click();
    await expect.poll(()=>reads).toBeGreaterThanOrEqual(2);
    expect(commits).toBe(1);
  });
}

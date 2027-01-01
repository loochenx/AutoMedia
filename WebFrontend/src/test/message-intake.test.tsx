import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ResourcesPage } from "../features/resources/pages/ResourcesPage";
import { linkTail } from "../features/resources/components/messageIntake";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const subscriptions = [
  { id: "sub-tv", title: "凡人修仙传", kind: "tv", season: 1, missingCount: 3 },
  { id: "sub-movie", title: "流浪地球2", kind: "movie", season: null, missingCount: 1 },
  { id: "sub-done", title: "斗破苍穹", kind: "tv", season: 1, missingCount: 0 },
];

const previewBody = {
  linkCount: 2,
  subscriptionCount: 1,
  rows: [
    {
      url: "https://115.com/s/swzpack",
      transferType: "share",
      transferLabel: "转存",
      hasAccessCode: true,
      structuredTitle: "凡人修仙传 第一季",
      season: 1,
      titleAgrees: true,
      state: "matched",
      matches: [{
        subscriptionId: "sub-tv",
        title: "凡人修仙传",
        kind: "tv",
        season: 1,
        titleAgrees: true,
        fills: [
          { taskId: "task-12", season: 1, episode: 12, title: null },
          { taskId: "task-14", season: 1, episode: 14, title: null },
          { taskId: "task-15", season: 1, episode: 15, title: null },
        ],
      }],
    },
    {
      url: "ed2k://|file|fixture.S01E15.avi|123456|0123456789abcdef0123456789abcdef|/",
      transferType: "ed2k",
      transferLabel: "115 离线下载",
      hasAccessCode: false,
      structuredTitle: "别的作品",
      season: 1,
      titleAgrees: false,
      state: "matched",
      matches: [{
        subscriptionId: "sub-tv",
        title: "凡人修仙传",
        kind: "tv",
        season: 1,
        titleAgrees: false,
        fills: [{ taskId: "task-15", season: 1, episode: 15, title: null }],
      }],
    },
  ],
};

// 一条整包分享同时对上一部剧和一部电影——摊平成两行就看不出它们是同一条链接。
const twoWayPreview = {
  linkCount: 1,
  subscriptionCount: 2,
  rows: [{
    url: "https://115.com/s/swzboth?password=1234",
    transferType: "share",
    transferLabel: "转存",
    hasAccessCode: true,
    structuredTitle: "合集",
    season: 1,
    titleAgrees: false,
    state: "matched",
    matches: [
      {
        subscriptionId: "sub-tv",
        title: "凡人修仙传",
        kind: "tv",
        season: 1,
        titleAgrees: false,
        fills: [
          { taskId: "task-12", season: 1, episode: 12, title: null },
          { taskId: "task-14", season: 1, episode: 14, title: null },
        ],
      },
      {
        subscriptionId: "sub-movie",
        title: "流浪地球2",
        kind: "movie",
        season: 1,
        titleAgrees: true,
        fills: [{ taskId: "task-99", season: 1, episode: 1, title: null }],
      },
    ],
  }],
};

const packScan = {
  state: "succeeded",
  detail: null,
  error: null,
  preview: {
    url: "https://115.com/s/swzpack?password=1234",
    wantedCount: 3,
    matchedCount: 1,
    seasonUnknownCount: 0,
    rows: [{
      taskId: "task-12",
      season: 1,
      episode: 12,
      title: null,
      status: "matched",
      fileId: "file-12",
      fileName: "S01E12.mkv",
      path: "凡人修仙传/S01E12.mkv",
      size: 1024,
      note: null,
      selected: true,
      options: [{
        fileId: "file-12",
        name: "S01E12.mkv",
        size: 1024,
        path: "凡人修仙传/S01E12.mkv",
      }],
    }],
  },
};

function Address() {
  const location = useLocation();
  return <span data-testid="address">{location.pathname}{location.search}</span>;
}

function renderPage(entry = "/resources?action=message") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/resources" element={<><ResourcesPage /><Address /></>} />
          <Route path="/subscriptions/:subscriptionId" element={<Address />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

type FetchHandlers = {
  preview?: unknown;
  previewWithManifest?: unknown;
  commit?: unknown;
  commitStatus?: number;
  packScan?: unknown;
  resume?: Record<string, unknown>;
};
type StubCall = { url: string; body: unknown };

function stubFetch(handlers: FetchHandlers = {}, calls: StubCall[] = []) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, body: init?.body ? JSON.parse(String(init.body)) : null });
    if (url.includes("/message/preview")) {
      return response((init?.body && JSON.parse(String(init.body)).torrentMetadata && handlers.previewWithManifest)
        || handlers.preview || previewBody);
    }
    if (url.includes("/message/commit")) {
      return response(handlers.commit ?? { scanJobs: [], attachedTaskCount: 1 }, handlers.commitStatus);
    }
    // 带作业号的是那次扫描的答案，不带的是「这部还剩什么可挑」——前者更具体，
    // 得先认。
    const detail = /\/subscriptions\/([^/]+)\/pack\/scan\/(.+)$/.exec(url);
    if (detail) return response(handlers.packScan ?? packScan);
    const resume = /\/subscriptions\/([^/]+)\/pack\/scan$/.exec(url);
    if (resume) {
      const resumeMap: Record<string, unknown> = handlers.resume || {};
      return response({ scan: resumeMap[resume[1]] ?? null });
    }
    if (url.includes("/api/v1/subscriptions")) return response(subscriptions);
    if (url.includes("/resources/stats")) return response({ resourceCount: 0 });
    if (url.includes("/telegram/stats")) return response({ channelCount: 0 });
    return response({ items: [], total: 0, nextCursor: null });
  }));
  return calls;
}

async function openCompose() {
  return screen.findByLabelText("消息原文");
}

async function toPreview(text = "一段消息") {
  const textarea = await openCompose();
  fireEvent.change(textarea, { target: { value: text } });
  fireEvent.click(await screen.findByLabelText("比对 凡人修仙传 第 1 季"));
  fireEvent.click(screen.getByRole("button", { name: "看看能补什么" }));
}

describe("批量补集", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  const magnet = "magnet:?xt=urn:btih:"+"a".repeat(40)+"&dn=Fixture.S01E06";
  const manifestRow = {url: magnet, transferType: "magnet", matches: [], issue: "torrent_metadata_required"};
  const unresolved = {linkCount: 1, subscriptionCount: 1, rows: [manifestRow]};
  const scope = {infoHash: "a".repeat(40), fingerprint: "b".repeat(64),
    mainPath: "Fixture.S01E06/Feature.S01E06.avi", mainSize: 1024, fileCount: 4, totalBytes: 2048};
  const match = {...previewBody.rows[1].matches[0], titleAgrees: true,
    fills: [{taskId: "task-6", season: 1, episode: 6}]};
  const verified = { ...unresolved, rows: [{...manifestRow, issue: null, matches: [match], torrentScope: scope}]};
  async function upload(file = new File(["fixture"], "episode.torrent")) {
    const summary = await screen.findByText("补充种子文件（可选）");
    if (!summary.closest("details")?.open) fireEvent.click(summary);
    fireEvent.change(await screen.findByLabelText(/选择配套的 .torrent 文件/), {target: {files: [file]}});
  }

  const registered = {...verified, rows: [{...verified.rows[0], state: "matched"}],
    archiveProof: {sourceHost: "archive.example.org"}};
  it("登记归档免传文件，显示来源和整包范围；选择后只提交一次", async () => {
    const calls = stubFetch({preview: registered});
    renderPage();
    await toPreview(magnet);
    expect(await screen.findByText("清单来源：archive.example.org")).toBeVisible();
    expect(screen.getByText(/115 将下载整个种子：4 个文件/)).toBeVisible();
    expect(screen.queryByLabelText(/选择配套的 .torrent 文件/)).toBeNull();
    const choice = screen.getByRole("checkbox", {name: /用 磁力/});
    expect(choice).not.toBeChecked();
    fireEvent.click(choice);
    expect(calls.filter(c=>c.url.endsWith("/message/commit"))).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", {name: "离线下载 · 1 项"}));
    await waitFor(()=>expect(calls.filter(c=>c.url.endsWith("/message/commit")).map(c=>c.body)).toEqual([{
      text: magnet, operationId: expect.any(String),
      registeredArchive: true, selections: [{url: magnet, subscriptionId: "sub-tv", taskIds: ["task-6"],
        action: "offline_download", torrentFingerprint: scope.fingerprint}],
    }]));
    expect(calls.filter(c=>c.url.endsWith("/message/preview")).map(c=>c.body)).toEqual([{text:magnet, subscriptionIds:["sub-tv"]}]);
    expect(calls.some(c=>c.url.includes("archive.example.org"))).toBe(false);
  });

  it("返回修改后不得沿用归档授权，重新预览旧服务的候选不被采信", async () => {
    const handlers: FetchHandlers = {preview: registered};
    const calls = stubFetch(handlers);
    renderPage(); await toPreview(magnet);
    await screen.findByText("清单来源：archive.example.org");
    fireEvent.click(screen.getByRole("button", {name:"返回修改"}));
    const other = magnet.replace("Fixture", "Another");
    handlers.preview = {...verified, rows:[{...verified.rows[0], url:other}]};
    fireEvent.change(await openCompose(), {target: {value: other}});
    fireEvent.click(screen.getByRole("button", {name:"看看能补什么"}));
    expect(await screen.findByText(/暂无可核实的文件清单/)).toBeVisible();
    expect(screen.queryByText(/清单来源/)).toBeNull();
    expect(screen.queryByRole("checkbox", {name:/用 磁力/})).toBeNull();
    expect(calls.filter(c=>c.url.endsWith("/message/commit"))).toHaveLength(0);
  });

  it.each([
    ["跨订阅", {...registered, rows:[{...registered.rows[0], matches:[{...match, subscriptionId:"unselected"}]}]}],
    ["多个目标", {...registered, rows:[{...registered.rows[0], matches:[{...match, fills:[...match.fills, ...match.fills]}]}]}],
    ["不得换成其他证明来源", {...registered, archiveProof:{sourceHost:"invalid/host"}, rows:[{...registered.rows[0],
      torrentScope: {...scope,evidenceSource:"registered_history"}}]}],
    ["错误的磁力哈希", {...registered, rows:[{...registered.rows[0],torrentScope:{...scope,infoHash:"c".repeat(40)}}]}],
    ["错误的来源", {...registered, archiveProof:{...registered.archiveProof, sourceHost:"archive.example.org/path"}}],
  ])("归档候选不精确或无法验证（%s）不显示可授权的剧集", async (_, data) => {
    const calls = stubFetch({preview: data});
    renderPage(); await toPreview(magnet);
    expect(await screen.findByText(/暂无可核实的文件清单/)).toBeVisible();
    expect(screen.queryByText(/清单来源/)).toBeNull();
    expect(screen.queryByRole("checkbox", {name:/用 磁力/})).toBeNull();
    expect(calls.filter(c=>c.url.endsWith("/message/commit"))).toHaveLength(0);
  });

  it.each([409, 503])("归档提交结果不明（%s）时只查询回执，不重复 POST", async (commitStatus) => {
    const calls = stubFetch({preview:registered, commit:{detail:"unavailable"}, commitStatus});
    renderPage(); await toPreview(magnet);
    fireEvent.click(await screen.findByRole("checkbox", {name:/用 磁力/}));
    fireEvent.click(screen.getByRole("button", {name:"离线下载 · 1 项"}));
    fireEvent.click(await screen.findByRole("button", {name:"再次核对回执"}));
    await waitFor(()=>expect(calls.filter(c=>c.url.includes("/message/operations/")).length).toBeGreaterThan(1));
    expect(calls.filter(c=>c.url.endsWith("/message/commit"))).toHaveLength(1);
    expect(screen.queryByRole("button",{name:"离线下载 · 1 项"})).toBeNull();
    expect(screen.getByTestId("address")).not.toHaveTextContent(registered.archiveProof.sourceHost);
  });

  it("登记归档失效已确认未提交，保留原文和订阅并允许重新预览", async () => {
    const handlers: FetchHandlers = {preview:registered, commit:{detail:"归档核对已失效，本次未提交。请重新预览。"}, commitStatus:410};
    const calls = stubFetch(handlers);
    renderPage(); await toPreview(magnet);
    fireEvent.click(await screen.findByRole("checkbox", {name:/用 磁力/}));
    fireEvent.click(screen.getByRole("button", {name:"离线下载 · 1 项"}));
    expect(await openCompose()).toHaveValue(magnet);
    expect(await screen.findByLabelText("比对 凡人修仙传 第 1 季")).toBeChecked();
    expect(await screen.findByText("归档核对已失效，本次未提交。请重新预览。")).toBeVisible();
    expect(screen.queryByText("清单来源：archive.example.org")).not.toBeInTheDocument();
    expect(screen.queryByRole("button",{name:"再次核对回执"})).not.toBeInTheDocument();
    await waitFor(()=>expect(screen.getByTestId("address")).not.toHaveTextContent("intakeOp"));
    const previewButton = screen.getByRole("button", {name:"看看能补什么"});
    await waitFor(()=>expect(previewButton).toBeEnabled());
    handlers.preview = unresolved;
    fireEvent.click(previewButton);
    const optional = await screen.findByText("补充种子文件（可选）");
    expect(optional).toBeVisible();
    expect(screen.getByLabelText(/选择配套的 .torrent 文件/)).not.toBeVisible();
    fireEvent.click(optional);
    expect(screen.getByLabelText(/选择配套的 .torrent 文件/)).toBeVisible();
    expect(calls.filter(c=>c.url.endsWith("/message/preview")).map(c=>c.body)).toEqual(
      Array(2).fill({text:magnet, subscriptionIds:["sub-tv"]}));
    expect(calls.filter(c=>c.url.includes("/message/operations/"))).toHaveLength(0);
    expect(calls.filter(c=>c.url.endsWith("/message/commit"))).toHaveLength(1);
  });

  it("目录磁力凭清单核对正片；单独选择、确认后才提交整包", async () => {
    const calls = stubFetch({preview: unresolved, previewWithManifest: verified});
    renderPage();
    await toPreview(magnet);
    await upload();
    expect(await screen.findByText(/已核对正片：Fixture.S01E06/)).toBeVisible();
    expect(screen.getByText(/115 将下载整个种子：4 个文件，共 2.0 KB/)).toBeVisible();
    const checkbox = screen.getByRole("checkbox", {name: /用 磁力/});
    expect(checkbox).not.toBeChecked();
    expect(calls.filter(call=>call.url.endsWith("/message/preview")).map(call=>call.body)).toEqual([
      {text: magnet, subscriptionIds: ["sub-tv"]},
      {text: magnet, subscriptionIds: ["sub-tv"], torrentMetadata: btoa("fixture")},
    ]);
    fireEvent.click(checkbox);
    expect(calls.filter(call=>call.url.endsWith("/message/commit"))).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", {name: "离线下载 · 1 项"}));
    await waitFor(()=>expect(calls.filter(call=>call.url.endsWith("/message/commit")).map(call=>call.body)).toEqual([{
      text: magnet, torrentMetadata: btoa("fixture"), operationId: expect.any(String),
      selections: [{url: magnet, subscriptionId: "sub-tv", action: "offline_download", taskIds: ["task-6"],
        torrentFingerprint: scope.fingerprint}],
    }]));
  });

  it.each(["registered_history", "source_payload"])("已有可信清单 %s：不需上传、不预选，点击确认只发范围指纹", async evidenceSource => {
    const calls = stubFetch({preview: {...unresolved, rows: [{...verified.rows[0],
      torrentScope: {...scope, evidenceSource}}]}});
    renderPage();
    await toPreview(magnet);
    const box = await screen.findByRole("checkbox", {name: /用 磁力/});
    expect(box).not.toBeChecked();
    expect(screen.getByText(/115 将下载整个种子：4 个文件/)).toBeVisible();
    expect(screen.queryByLabelText(/选择配套的 .torrent 文件/)).toBeNull();
    fireEvent.click(box);
    expect(calls.filter(call => call.url.endsWith("/message/commit"))).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", {name: "离线下载 · 1 项"}));
    await waitFor(() => expect(calls.filter(call => call.url.endsWith("/message/commit")).map(call=>call.body)).toEqual([{
      operationId: expect.any(String), text: magnet,
      selections: [{url: magnet, subscriptionId: "sub-tv", action: "offline_download",
        taskIds: ["task-6"], torrentFingerprint: scope.fingerprint}],
    }]));
  });

  it("无法证实清单时不是缺集不匹配；补充种子不再是必做项", async () => {
    stubFetch({preview: {...verified, rows: [{...verified.rows[0], torrentScope: {...scope,
      infoHash: "c".repeat(40), evidenceSource: "registered_history"}}]}});
    renderPage();
    await toPreview(magnet);
    expect(await screen.findByText(/暂无可核实的文件清单/)).toBeVisible();
    expect(screen.getByText("补充种子文件（可选）")).toBeVisible();
    expect(screen.queryByRole("checkbox", {name: /用 磁力/})).toBeNull();
    expect(screen.queryByText(/缺集不匹配/)).toBeNull();
  });

  it("清单已核对但没有所选缺集时，不显示候选、其他作品文件名或上传", async () => {
    const calls = stubFetch({preview: {...unresolved, rows: [{...manifestRow, issue: "torrent_no_matching_gap",
      issueText: "不得展示别的作品文件.mp4", torrentScope: null}]}});
    renderPage();
    await toPreview(magnet);
    expect(await screen.findByText("已核对文件清单，正片与所选订阅的当前缺集不匹配。")).toBeVisible();
    expect(screen.queryByText(/别的作品文件/)).toBeNull();
    expect(screen.queryByText(/已核对正片/)).toBeNull();
    expect(screen.queryByRole("checkbox", {name: /用 磁力/})).toBeNull();
    expect(screen.queryByText("补充种子文件（可选）")).toBeNull();
    expect(calls.filter(call => call.url.endsWith("/message/commit"))).toHaveLength(0);
  });

  it("初次预览时旧服务仅凭 .avi 显示名匹配剧集，不可直接授权", async () => {
    const oldRow = {...manifestRow, url: magnet+".avi", issue: undefined, matches: [match]};
    stubFetch({preview: {...unresolved, rows: [oldRow]}});
    renderPage();
    await toPreview(oldRow.url);
    expect(await screen.findByText("服务未核实剧集文件清单，不能登记下载。")).toBeVisible();
    expect(screen.queryByRole("checkbox", {name: /用 磁力/})).toBeNull();
    expect(screen.queryByLabelText(/选择配套的 .torrent 文件/)).toBeNull();
  });

  it("剧集和电影同时比对：保留普通电影候选，同时提供剧集清单核对", async () => {
    const movie = {...match, kind: "movie", subscriptionId: "sub-movie", title: "电影候选", titleAgrees: false};
    const calls = stubFetch({preview: {...unresolved, rows: [{...manifestRow, matches: [movie]}]},
      previewWithManifest: verified});
    renderPage();
    await toPreview(magnet);
    expect(await screen.findByRole("checkbox", {name: /补 电影候选/})).not.toBeChecked();
    await upload();
    expect(await screen.findByRole("checkbox", {name: /补 凡人修仙传/})).not.toBeChecked();
    expect(screen.queryByRole("checkbox", {name: /补 电影候选/})).toBeNull();
    expect(calls.filter(call=>call.url.endsWith("/message/commit"))).toHaveLength(0);
  });

  it("旧服务返回标题匹配但没有核实范围时拒绝提交；允许更换文件", async () => {
    const calls = stubFetch({preview: unresolved, previewWithManifest: {
      ...unresolved, rows: [{...manifestRow, issue: null, matches: [match]}],
    }});
    renderPage();
    await toPreview(magnet);
    await upload();
    expect(await screen.findByText("未能核实这个种子的文件清单，不会启动下载。")).toBeVisible();
    expect(screen.queryByRole("checkbox", {name: /用 磁力/})).toBeNull();
    expect(screen.getByLabelText(/选择配套的 .torrent 文件/)).toBeEnabled();
    expect(calls.filter(call=>call.url.endsWith("/message/commit"))).toHaveLength(0);
  });

  it("拒绝超限文件；多个链接时指引逐条核对，不提供上传", async () => {
    const handlers = {preview: unresolved};
    const calls = stubFetch(handlers);
    renderPage();
    await toPreview(magnet);
    await upload(new File([new Uint8Array(256*1024+1)], "too-large.torrent"));
    expect(await screen.findByText(/请选择不超过 256 KiB/)).toBeVisible();
    expect(calls.filter(call=>call.url.endsWith("/message/preview"))).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", {name: "返回修改"}));
    handlers.preview = {...unresolved, linkCount: 2, rows: [manifestRow, {...manifestRow, url: magnet+"2"}]};
    fireEvent.click(screen.getByRole("button", {name: "看看能补什么"}));
    expect((await screen.findAllByText(/请单独粘贴这条磁力链接/)).length).toBe(2);
    expect(screen.queryByLabelText(/选择配套的 .torrent 文件/)).toBeNull();
  });

  it("改原文后清除上一次核对凭据，普通离线链接不携带 .torrent", async () => {
    const handlers: FetchHandlers = {preview: unresolved, previewWithManifest: verified};
    const calls = stubFetch(handlers);
    renderPage();
    await toPreview(magnet);
    await upload();
    await screen.findByText(/已核对正片/);
    fireEvent.click(screen.getByRole("button", {name: "返回修改"}));
    const other = "ed2k://|file|other.S01E06.avi|123|0123456789abcdef0123456789abcdef|/";
    handlers.preview = {...verified, rows: [{url: other, matches: [match], transferType: "ed2k"}]};
    fireEvent.change(await openCompose(), {target: {value: other}});
    fireEvent.click(screen.getByRole("button", {name: "看看能补什么"}));
    fireEvent.click(await screen.findByRole("button", {name: "离线下载 · 1 项"}));
    await waitFor(()=>expect(calls.filter(call=>call.url.endsWith("/message/commit")).map(call=>call.body)).toEqual([{
      text: other, operationId: expect.any(String),
      selections: [{url: other, subscriptionId: "sub-tv", action: "offline_download", taskIds: ["task-6"]}],
    }]));
  });

  it("没选订阅就不能往下走", async () => {
    stubFetch();
    renderPage();
    const textarea = await openCompose();
    expect(textarea).toHaveAccessibleDescription("支持 115 分享、电驴和磁力链接。");
    expect(screen.getByText("至少选一部。")).toBeVisible();
    fireEvent.change(textarea, { target: { value: "凡人修仙传 https://115.com/s/x" } });

    const next = screen.getByRole("button", { name: "看看能补什么" });
    expect(next).toBeDisabled();
    fireEvent.click(await screen.findByLabelText("比对 凡人修仙传 第 1 季"));
    expect(next).toBeEnabled();
  });

  it("默认只列有缺口的订阅，搜索能够到其余的", async () => {
    stubFetch();
    renderPage();
    await openCompose();

    expect(await screen.findByLabelText("比对 凡人修仙传 第 1 季")).toBeInTheDocument();
    // 不缺集的那部不在默认这份名单上——贴消息是为了补东西。
    expect(screen.queryByLabelText("比对 斗破苍穹 第 1 季")).toBeNull();
    fireEvent.change(screen.getByLabelText("比对哪几部"), { target: { value: "斗破" } });
    expect(await screen.findByLabelText("比对 斗破苍穹 第 1 季")).toBeInTheDocument();
  });

  it("预览把两条链接和它们能补的地方摆出来", async () => {
    const calls = stubFetch();
    renderPage();
    await toPreview();

    expect(await screen.findByText("115 分享")).toBeInTheDocument();
    expect(screen.getByText("电驴")).toBeInTheDocument();
    // 分享读目录之前说不清哪个文件是哪一集，所以这里不点集。
    expect(screen.getByText("先扫描目录，再从还缺的 3 集里挑")).toBeInTheDocument();
    // 离线链接自己的文件名写着是第几集，直接点名。
    expect(screen.getByText("S01E15")).toBeInTheDocument();
    expect(screen.getByText("带访问码")).toBeInTheDocument();
    // 地址原文不再整行铺开，认得出是哪一条靠尾巴那一段。
    expect(screen.getByText("swzpack")).toBeInTheDocument();
    expect(screen.queryByText("https://115.com/s/swzpack")).toBeNull();

    const preview = calls.find((call) => call.url.includes("/message/preview")) as StubCall;
    expect(preview.body).toEqual({ text: "一段消息", subscriptionIds: ["sub-tv"] });
  });

  it("资源库早就收录过的那条链接，扫描之前先说一声", async () => {
    // 深包的目录扫描每秒只发一个请求，烧的是 115 账号的限速预算。系统早就
    // 知道的东西，值得在花掉这笔预算之前提一句。
    const known = JSON.parse(JSON.stringify(previewBody));
    known.rows[0].knownResource = {
      resourceId: "res-1",
      title: "凡人修仙传 第一季",
      firstSeenAt: "2026-07-14T08:30:00+00:00",
      permanentState: null,
    };
    stubFetch({ preview: known });
    renderPage();
    await toPreview();

    expect(await screen.findByText("资源库已有（2026-07-14 收录）")).toBeInTheDocument();
    // 没收录过的那条不跟着标——两条都标等于一条都没标。
    expect(screen.getAllByText(/资源库已有/)).toHaveLength(1);
  });

  it("一条链接的两个去处摆在同一张卡里", async () => {
    stubFetch({ preview: twoWayPreview });
    renderPage();
    await toPreview();

    const tail = await screen.findByText("swzboth");
    const card = tail.closest(".link-card");
    expect(card).not.toBeNull();
    // 两个勾选框，一张卡——「这两行是同一条链接」是这一屏最要说清楚的事。
    expect(card!.querySelectorAll("input[type=checkbox]")).toHaveLength(2);
    expect(screen.getAllByText(/^(凡人修仙传|流浪地球2)$/)).toHaveLength(2);
    // 链接自己声称的作品挂在卡头上，不跟某一部并排。
    expect(card!.textContent).toContain("消息里写的是《合集》");
  });

  it("页脚按后果分类报账，不混着数", async () => {
    stubFetch({ preview: twoWayPreview });
    renderPage();
    await toPreview();

    fireEvent.click(await screen.findByLabelText("用 115 分享 swzboth 补 凡人修仙传"));
    expect(await screen.findByRole("radio", { name: "扫描分享" })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "转存文件" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "选择操作" })).toBeDisabled();
    fireEvent.click(screen.getByLabelText("用 115 分享 swzboth 补 流浪地球2"));
    expect(screen.getByText("只扫描 1 个分享，不转存文件")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("用 115 分享 swzboth 补 凡人修仙传"));
    expect(screen.getByText("未选中链接")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "选择操作" })).toBeDisabled();
  });

  it("标题对不上的资源默认不勾选，人工确认后仍可选", async () => {
    stubFetch();
    renderPage();
    await toPreview();

    expect(await screen.findByText("片名不符，请核对")).toBeInTheDocument();
    const share = screen.getByLabelText(/^用 115 分享 .+ 补 凡人修仙传$/);
    const offline = screen.getByLabelText(/^用 电驴 .+ 补 凡人修仙传$/);
    expect(share).toBeChecked();
    expect(offline).not.toBeChecked();
    fireEvent.click(offline);
    expect(offline).toBeChecked();
  });

  it("对不上缺口的链接列出来，但没有可勾的东西", async () => {
    stubFetch({
      preview: {
        linkCount: 1,
        subscriptionCount: 1,
        rows: [{
          url: "https://115.com/s/other",
          transferType: "share",
          transferLabel: "转存",
          hasAccessCode: false,
          structuredTitle: "别的作品",
          season: null,
          titleAgrees: false,
          state: "unmatched",
          matches: [],
        }],
      },
    });
    renderPage();
    await toPreview();

    expect(await screen.findByText("对不上你选的任何一部的缺口，这一条不会动。")).toBeInTheDocument();
    // 一个什么都管不着的勾选框比没有勾选框更难解释。
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.getByRole("button", { name: "选择操作" })).toBeDisabled();
  });

  it("确认时把原文一起送回去，分享不带任务号，离线链接带", async () => {
    const calls = stubFetch();
    renderPage();
    await toPreview();
    fireEvent.click(await screen.findByLabelText(/^用 电驴 .+ 补 凡人修仙传$/));
    fireEvent.click(await screen.findByRole("radio", { name: "扫描分享" }));
    fireEvent.click(screen.getByRole("button", { name: "扫描 1 个分享" }));
    await screen.findByText("已受理");
    fireEvent.click(screen.getByRole("button", { name: "离线下载 · 1 项" }));
    await waitFor(() => {
      expect(calls.filter(call=>call.url.includes("/message/commit")).map(call=>call.body)).toEqual([
        { text: "一段消息", operationId: expect.any(String), selections: [
          { url: "https://115.com/s/swzpack", subscriptionId: "sub-tv", taskIds: [], action: "scan_share" },
        ] },
        { text: "一段消息", operationId: expect.any(String), selections: [{
          url: "ed2k://|file|fixture.S01E15.avi|123456|0123456789abcdef0123456789abcdef|/",
          subscriptionId: "sub-tv", taskIds: ["task-15"], action: "offline_download",
        }] },
      ]);
    });
  });

  it("分享扫起来之后就地挑集，不跳去订阅页", async () => {
    stubFetch({
      commit: {
        scanJobs: [{ subscriptionId: "sub-tv", title: "凡人修仙传", jobId: "job-1" }],
        attachedTaskCount: 0,
      },
      resume: {
        "sub-tv": { jobId: "job-1", state: "succeeded", remainingCount: 3, url: "https://115.com/s/swzpack" },
      },
    });
    renderPage();
    await toPreview();
    fireEvent.click(await screen.findByRole("button", { name: "扫描 1 个分享" }));

    // 核对表就在这一页里长出来，地址还停在资源检索上。
    expect(await screen.findByLabelText("选中 S01E12")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByTestId("address")).toHaveTextContent(
        /\/resources\?action=message.*batchScan=sub-tv%2Cjob-1&scan=job-1/,
      );
    });
  });

  it("恢复多个操作的回执，部分待核对时不重发", async () => {
    const calls: StubCall[] = [];
    const op = "467d2e0b-98a3-4a58-8905-bda03e7e93d2";
    const unknown = "f9d7487a-ee2c-42c9-a5b5-9fbad134aa86";
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url=String(input);
      calls.push({url,body:init?.body || null});
      if(url.endsWith("/message/operations/"+op)) {
        return response({scanJobs:[],attachedTaskCount:1,attachedTasks:[{taskId:"kept-task",subscriptionId:"sub-tv"}]});
      }
      if(url.endsWith("/message/operations/"+unknown)) return response({detail:"暂未确认"},404);
      return response({items:[],total:0,nextCursor:null});
    }));
    renderPage("/resources?action=message&intakeOp="+op+"&intakeOp="+unknown);
    expect(await screen.findByRole("link",{name:"查看获取任务 1"})).toHaveAttribute("href","/jobs/media%3Akept-task");
    expect(await screen.findByText("1 次提交暂未查到回执。请勿重复提交。")).toBeInTheDocument();
    expect(calls.filter(call=>call.url.includes("/message/"))).toEqual([
      {url:"/api/v1/message/operations/"+op,body:null},
      {url:"/api/v1/message/operations/"+unknown,body:null},
    ]);
  });

  it("同一作品的两个扫描各自恢复授权，切换、刷新均不会转存或串用回执", async () => {
    const calls: { url: string; method: string }[] = [];
    const a = "f1f9b884-ecbb-47b8-b9df-b639356a505a";
    const b = "cfec1369-545a-47bd-9c5f-bd137a6506f4";
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      calls.push({url, method:init?.method || "GET"});
      if (url.endsWith("/pack/operations/"+a)) return response({transferId:"batch-a",episodeCount:1});
      if (url.endsWith("/pack/operations/"+b)) return response({detail:"未查到"},404);
      if (url.endsWith("/subscriptions")) return response(subscriptions);
      return response({items:[],total:0,nextCursor:null});
    }));
    const params = new URLSearchParams("action=message&batchScan=sub-tv%2Cjob-1&batchScan=sub-tv%2Cjob-2&scan=job-1");
    params.append("packOp", a); // migrated old link for the active tab
    params.append("packOp", JSON.stringify(["sub-tv","job-2",b]));
    renderPage("/resources?"+params);
    expect(await screen.findByRole("link",{name:"查看获取批次"})).toHaveAttribute("href","/resources/transfers/batch-a");
    fireEvent.click(screen.getByRole("button",{name:"凡人修仙传 · 扫描 2"}));
    expect(await screen.findByRole("button",{name:"核对原授权"})).toBeInTheDocument();
    expect(screen.queryByRole("link",{name:"查看获取批次"})).not.toBeInTheDocument();
    const refreshed = screen.getByTestId("address").textContent!;
    cleanup();
    renderPage(refreshed);
    expect(await screen.findByRole("button",{name:"核对原授权"})).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button",{name:"凡人修仙传 · 扫描 1"}));
    expect(await screen.findByRole("link",{name:"查看获取批次"})).toHaveAttribute("href","/resources/transfers/batch-a");
    expect(calls.filter(call=>call.url.includes("/pack/")).map(call=>call.url.split("/").pop())).toEqual([a,b,b,a]);
    expect(calls.every(call=>call.method==="GET")).toBe(true);
  });

  it("老 works 地址即使原扫描已无法续选，也保留原授权结果", async () => {
    const id = "03ce0437-8ec7-40d7-b774-74fc94854214";
    const writes: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if ((init?.method || "GET") !== "GET") writes.push(url);
      if (url.endsWith("/pack/operations/"+id)) return response({transferId:"old",episodeCount:4});
      if (url.endsWith("/pack/scan")) return response({scan:null});
      if (url.endsWith("/subscriptions")) return response(subscriptions);
      return response({items:[],total:0,nextCursor:null});
    }));
    renderPage("/resources?action=message&works=sub-tv,sub-movie&sub=sub-tv&scan=old-job&packOp="+id);
    expect(await screen.findByRole("link",{name:"查看获取批次"})).toHaveAttribute("href","/resources/transfers/old");
    expect(screen.getByTestId("address")).toHaveTextContent("scan=old-job");
    expect(writes).toEqual([]);
  });

  it("同一作品的两个扫描独立恢复，切换请求对应作业", async () => {
    const calls = stubFetch();
    renderPage("/resources?action=message&batchScan=sub-tv%2Cjob-1&batchScan=sub-tv%2Cjob-2&scan=job-1");
    expect(await screen.findByLabelText("选中 S01E12")).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "凡人修仙传 · 扫描 2" }));
    await waitFor(() => expect(calls.some(item => item.url.endsWith("/pack/scan/job-2"))).toBe(true));
    expect(screen.getByTestId("address")).toHaveTextContent("scan=job-2");
    expect(calls.some(item => item.url.endsWith("/pack/scan"))).toBe(false);
  });

  it("电驴文件名解码失败时展示原串", () => {
    expect(linkTail("ed2k://|file|电影%编码.mkv|1|hash|/")).toBe("电影%编码.mkv");
  });

  it("带 works 直接进来就在挑集，切换条列出这一批", async () => {
    stubFetch({
      resume: {
        "sub-tv": { jobId: "job-1", state: "succeeded", remainingCount: 3, url: "https://115.com/s/a" },
        "sub-movie": { jobId: "job-2", state: "running", remainingCount: 0, url: "https://115.com/s/b" },
      },
    });
    renderPage("/resources?action=message&works=sub-tv,sub-movie&sub=sub-tv&scan=job-1");

    expect(await screen.findByLabelText("选中 S01E12")).toBeInTheDocument();
    // 几个扫描不会同时读完，切换条得说清楚谁到了哪一步。
    expect(screen.getByRole("button", { name: /凡人修仙传 · 还剩 3 集/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /流浪地球2 · 扫描中/ })).toBeInTheDocument();
  });
});

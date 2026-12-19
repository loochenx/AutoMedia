import { describe, expect, it } from "vitest";
import { autoScope, filterMagnetPreview } from "../features/resources/model/messageTorrent";
import type { MessageLinkRow as Row } from "../types";

const hash = "aa".repeat(20);
const url = "magnet:?xt=urn:btih:"+hash+"&dn=Show.S01E03";
const proof = {evidenceSource:"registered_history" as const, infoHash:hash, fingerprint:"bb".repeat(32),
  mainPath:"show/show.s01e03.mp4", mainSize:90, fileCount:3, totalBytes:100};
const match = {subscriptionId:"sub", title:"Show", kind:"tv", titleAgrees:true, season:1,
  fills:[{season:1,episode:3,taskId:"t"}]};
const row = {url,transferType:"magnet",transferLabel:"磁力",hasAccessCode:false,titleAgrees:true,
  state:"matched",matches:[match],torrentScope:proof};
const picked = new Set(["sub"]);

describe("磁力清单自动复用的客户端边界", () => {
  it("接受大小写、32 位 base32 BTIH 和精确的大小提示", () => {
    const base32 = "magnet:?XT=URN:BTIH:"+"vk".repeat(16)+"&xl=100";
    expect(autoScope({...row,url:base32}, "补集\n"+base32, picked)).toBe(true);
  });
  it.each([
    {evidenceSource:"attachment"}, {evidenceSource:""}, {infoHash:"ab".repeat(20)}, {fingerprint:"aa"},
    {mainPath:"长".repeat(86)}, {mainPath:"x/".repeat(25)+"file.mp4"}, {mainPath:"/abs.mp4"}, {mainPath:"../main.mp4"}, {fileCount:129}, {fileCount:1},
    {totalBytes:2**50+1}, {mainSize:101}, {mainSize:0}, {mainSize:98.5},
  ])("丢弃无法验证的范围 %o", changed => {
    // HTTP fixtures can be malformed even when the generated contract is strict.
    const torrentScope = {...proof,...changed} as Row["torrentScope"];
    expect(autoScope({...row,torrentScope},url,picked)).toBe(false);
  });
  it.each(["&xt=urn:btih:"+hash,"&xs=example","&xl=99","&xl=100&xl=100","#fragment"])("不接受变更范围 %s", suffix => {
    expect(autoScope({...row,url:url+suffix},url+suffix,picked)).toBe(false);
  });
  it("拒绝不同原文、额外原文链接、未勾订阅、模糊或多集目标", () => {
    expect(autoScope(row, url+"&dn=changed", picked)).toBe(false);
    expect(autoScope(row, url+" "+url, picked)).toBe(false);
    expect(autoScope(row, url, new Set())).toBe(false);
    expect(autoScope({...row,matches:[{...match,titleAgrees:false}]},url,picked)).toBe(false);
    expect(autoScope({...row,matches:[{...match,fills:[...match.fills,...match.fills]}]},url,picked)).toBe(false);
    expect(autoScope({...row,matches:[match,match]},url,picked)).toBe(false);
  });
  it("已核对不匹配时不显示文件路径；异常范围或候选仍然不能确认", () => {
    const missing = {...row,issue:"torrent_no_matching_gap",matches:[]};
    const filtered = (value: Row) => filterMagnetPreview({linkCount:1,subscriptionCount:1,rows:[value]},url,picked).rows[0];
    expect(filtered(missing)).toMatchObject({issue:"torrent_no_matching_gap",torrentScope:null,matches:[]});
    expect(filtered({...missing,torrentScope:null})).toMatchObject({issue:"torrent_no_matching_gap",torrentScope:null,matches:[]});
    expect(filtered({...missing,torrentScope:undefined}).issue).toBe("torrent_no_matching_gap");
    expect(filtered({...missing,torrentScope:null,url:url+"&dn=other"}).issue).toBe("torrent_metadata_required");
    for (const candidate of [match, {...match,kind:"movie"}]) {
      expect(filtered({...missing,torrentScope:null,matches:[candidate]}))
        .toMatchObject({issue:"torrent_metadata_required",torrentScope:null,matches:[]});
    }
    expect(filtered({...missing,torrentScope:{} as Row["torrentScope"]}).issue).toBe("torrent_metadata_required");
  });
});

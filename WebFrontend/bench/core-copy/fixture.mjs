// Shared fixture for the two versions. Read-only except an in-memory parser
// preview; nothing leaves the browser's local test route.
export const baselineSha="edc0cea39fb46b435b7f1388ba6669ec89c7d233";
export const candidateSha="60ff00c8268db5551b9de85858d67214634d6288";
const reason="原转存清单不完整", importReason="元数据整理失败：样本服务暂时不可用";
const published="2026-12-15T10:00:00Z";
const plan={id:"copy-plan",version:1,writesEnabled:false,state:"preview",rule_id:null,
  items:[{id:"copy-item",path:"样本当前版.strm",candidate:"样本候选.mkv",file_id:"copy-file",
    version_id:"copy-version",reason:"upgrade",state:"review",stale:0}]};
const group={groupId:"copy-group",folder:"样本人工入库",query:"样本人工入库",status:"failed",reason:importReason,
  fileCount:1,revision:1,jobId:"copy-apply",candidates:[],
  files:[{fileId:"copy-source",source:{name:"样本文件.mkv",path:"/MediaTemp/人工入库/样本文件.mkv",size:100},status:"moved",
    sameEpisode:[],recycle:[],result:{actualPath:"/Media/样本文件.mkv",strmDone:true}}]};
const file={id:"copy-file",path:"/media/样本云文件.mkv",original_path:"/incoming/样本云原件.mkv",state:"delivered",
  ownership:"system",transfer_id:"copy-batch",references_count:1,size:1024000};
const decision={id:"media:copy-episode",domainTaskId:"copy-episode",title:"将夜 S01E02",kind:"media_pipeline",
  module:"media",stage:"waiting_resource",state:"waiting_user",function:"search",canSelectCandidate:true,
  error:{message:reason},events:[],children:[],relatedTasks:[]};
export const exampleLink="https://115.com/s/example-copy#input";
const preview={linkCount:1,subscriptionCount:1,rows:[{url:exampleLink,transferType:"share",transferLabel:"转存",
  hasAccessCode:false,structuredTitle:"将夜",season:1,titleAgrees:true,state:"matched",
  matches:[{subscriptionId:"sub-1",title:"将夜",kind:"tv",season:1,titleAgrees:true,
    fills:[{taskId:"copy-episode",season:1,episode:2,title:null}]}]}]};
const inbox={items:[{id:"episode:copy-episode",kind:"episode",title:"将夜 S01E02",ownerId:decision.id,
  itemId:"copy-episode",season:1,episode:2,reason:"candidate_selection",state:"pending",updatedAt:published}],nextCursor:null,total:1,scope:"all",asOf:published};
export const cases=[
  {key:"A-detail",label:"A 媒体详情（已入库，有作品简介）",url:"/library/media-1",ready:"繁花"},
  {key:"A-add",label:"A 新增订阅（未输入，片名搜索已就绪）",url:"/subscriptions/add",readySelector:"input[type=search]"},
  {key:"A-gap",label:"A 缺集（缺第 2 集，原请求待核）",url:"/subscriptions/gaps",ready:reason},
  {key:"B-paste",label:"B 粘贴链接（已有订阅，未解析）",url:"/resources?action=message",ready:"将夜",dialog:true},
  {key:"B-preview",label:"B 链接预览（一条分享、一部订阅、未授权）",url:"/resources?action=message",ready:"读出 1 条链接",dialog:true,preview:true},
  {key:"C-resource",label:"C 资源详情（解析覆盖，尚未关联作品）",url:"/resources/res-1",ready:"九门（2026）"},
  {key:"C-bind",label:"C 展开归类（核对同一未关联的资源）",url:"/resources/res-1",open:["媒体归类","修改归类"],ready:"未关联媒体",aux:"确认归类"},
  {key:"D-import",label:"D 人工入库（文件已移动，后处理失败）",url:"/library/import",baseOpen:"查看",ready:"STRM 已生成",aux:importReason},
  {key:"E-plan",label:"E 洗版比较（有候选、仅预览）",url:"/library/upgrades?run=copy-plan",ready:"样本候选.mkv"},
  {key:"E-prep",label:"E 手动洗版（可选现有作品，尚未预览）",url:"/library/upgrades?view=upgrade-assets",readySelector:"select option[value=movie-13]"},
  {key:"F-file",label:"F 云端文件（一条已交付记录）",url:"/resources?view=files",baseUrl:"/library/upgrades",baseOpen:"云端文件",ready:"样本云文件.mkv"},
  {key:"G-detail",label:"G 任务详情（同一条原转存待核事实）",url:"/jobs/media%3Acopy-episode",ready:reason},
  {key:"G-inbox",label:"G 统一待办（一条待选源）",url:"/jobs?state=attention",newOnly:true,ready:"将夜 S01E02"},
];
export function fixedReply(url,method) {
  const base="/api/v1/";
  if(url.pathname===base+"message/preview"&&method==="POST")return preview;
  if (!url.pathname.startsWith(base)||method!=="GET")return undefined;
  const key=decodeURIComponent(url.pathname.slice(base.length));
  const data={
    "subscriptions/gaps":{total:1,searchable:0,inventoryBlocked:0,counts:{all:1,review:1,processing:0,waiting:0,unavailable:0},
      items:[{subscriptionId:"sub-1",title:"将夜",season:1,episode:2,taskId:"copy-episode",group:"review",
        reason,requiresDecision:true,canSearch:false,searches:[]}],outcomes:[]},
    "resources/res-1/episode-resolution":{status:"unresolved",matches:[],proposals:[],episodes:[]},
    "upgrade-assets":[{id:"copy-asset",path:"样本当前版.strm",ownership:"system",identity:{kind:"movie",tmdb_id:13}}],
    "upgrade-runs":[{id:plan.id,version:plan.version,state:plan.state,items:1}],
    "upgrade-runs/page":{items:[],total:0,offset:0,nextCursor:null},
    "upgrade-runs/copy-plan":plan,"upgrade-rules":[],"upgrade-capabilities":{automaticReplacement:false},
    "cloud-files":[file],"storage/resources":{items:[file],total:1},
    "cloud-files/copy-file":{history:[]},
    "temp-import/runs/latest":{runId:"copy-run",state:"succeeded",counts:{failed:1}},
    "temp-import/runs/copy-run":{runId:"copy-run",state:"succeeded",counts:{failed:1}},
    "temp-import/runs/copy-run/groups":{items:[group],total:1,offset:0},
    "temp-import/runs/copy-run/groups/copy-group":group,
    "jobs/media:copy-episode":decision,"jobs":{items:[decision],total:1,nextCursor:null},
    "reviews/inbox":inbox,"reviews/page":{items:[],total:0,nextCursor:null,asOf:published},
    "jobs/summary":{functions:{search:{waitingUser:1}},queues:[],decisionInbox:true},
    "operations":{items:[]},
  };
  return Object.hasOwn(data,key) ? data[key] : undefined;
}

// Deliberately produce an inventory before classification; render APIs, path
// segments, policy copy, status, and neutral guidance cannot be inferred from a CSS class.
export function inspect(root,realBrowser=false) {
  if(!root) throw Error("no content root");
  return [...root.querySelectorAll("p,small,[class*='hint'],[role='note'],.alert-caption")].filter(node=>{
    if(node.closest("nav,dialog:not([open]),details:not([open]),[hidden],[aria-hidden=true],.sr-only,.visually-hidden,[role=alert],[role=status]")) return false;
    if(realBrowser && (!node.getClientRects().length||getComputedStyle(node).visibility!=="visible")) return false;
    return ![...node.querySelectorAll("p,small,[class*='hint'],[role='note'],.alert-caption")].length;
  }).map(node=>{
    const clone=node.cloneNode(true);
    clone.querySelectorAll("button,a,input,select,label,summary,svg,[aria-hidden=true]").forEach(el=>el.remove());
    return clone.textContent.replace(/\s+/gu," ").trim();
  }).filter(Boolean);
}

const exclusions={
  "A-detail":[[/^在城市灯火与四季更迭之间/u,"作品简介"]],
  "A-gap":[[/^原转存清单不完整$/u,"失败原因"]],
  "B-preview":[[/^读出 \d+ 条链接/u,"本次解析结果"]],
  "C-bind":[[/^未关联媒体$/u,"当前状态"],[/^请核对季号与覆盖集数。$/u,"防止错误归类"]],
  "D-import":[[/^(目录 \d|失败 ·|元数据整理失败|\/MediaTemp\/|已入库：)/u,"目录、回执、原因或进度"]],
  "E-plan":[[/^当前仅可核对候选，替换已暂停。$/u,"当前授权范围"],[/^(样本候选|\d+ 项)/u,"候选文件及条数"]],
  "E-prep":[[/^手动预览只比较已获取文件/u,"当前预览范围"]],
  "F-file":[[/^([\d.]+ MB|已入库 · 系统管理)$/u,"文件大小或归属；两版呈现不同元数据"]],
  "G-inbox":[[/^已显示 \d+ 项/u,"新版条数，没有旧版同态"]],
};
export function measure(key,raw){
  const lines=raw.map(text=>{
    const excluded=exclusions[key]?.find(([pattern])=>pattern.test(text))?.[1];
    return {text,excluded:excluded||null,chars:excluded?0:(text.match(/[\p{L}\p{N}]/gu)||[]).length};
  });
  return {lines,chars:lines.reduce((n,x)=>n+x.chars,0)};
}

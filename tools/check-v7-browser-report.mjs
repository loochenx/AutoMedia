// Fail closed if a matrix entry disappears, a smoke spec is silently skipped,
// or the union of the release shards no longer matches unfiltered discovery.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { basename } from "node:path";
import { pathToFileURL } from "node:url";

const smokeCases = [
  [["go-process"],"remember.spec.ts","勾选记住登录，更换 Go 进程并重开浏览器仍保留登录"],
  [["desktop","mobile"],"telegram-login-rotation.spec.ts","账号凭据可修正，二维码轮换后自动换图，2FA 不改写密码"],
  [["desktop","mobile"],"workflow-review.spec.ts","缺集行说明处理进度，任务返回保留原筛选和分页"],
  [["desktop","mobile"],"decision-inbox.spec.ts","通知与任务共用待办计数；下一项可以到未加载页，且仅执行读取"],
];
const smoke = smokeCases.flatMap(([projects,file,title])=>projects.map(p=>JSON.stringify([p,file,title])));

// Device-only cases: unsupported native mouse/clipboard gestures or an exact
// viewport already exercised by the desktop test. A newly skipped regression
// must not silently inherit permission just because Playwright annotated it.
const compatibleSkips = [
  [["webkit-mobile"],"resource-feedback-return","真实剪贴板分别复制页首与来源完整地址，并只在各自位置给出成功回馈"],
  [["webkit-mobile"],"search-history","粘贴新词只新增一次，返回后保留订阅墙窗口、顺序与原行"],
  ...[1680,390].map(w=>[["tablet","mobile","webkit-mobile"],"system-decision-surface",`系统页面不渲染重复内容，风险与阻塞指引仍可操作（${w}px）`]),
  ...["中键打开新标签不改变原海报墙","快捷键打开新标签不改变原海报墙","浏览器原生右键命中可复制的链接，不截获菜单"].map(title=>[["mobile","webkit-mobile"],"poster-links",title]),
  [["desktop","tablet"],"media-workbench","手机媒体筛选一次应用两项；Esc 恢复焦点，中文只提交组词结果"],
  [["desktop","tablet"],"mobile-first","手机筛选先编辑再应用，重置取消不改变当前列表"],
];
const allowedSkips = new Set(compatibleSkips.flatMap(([projects,file,title])=>
  projects.map(project=>JSON.stringify([project,file+".spec.ts",title]))));

function rows(report) {
  const out = new Map();
  function collect(suite) {
    for (const s of suite.specs ?? []) for (const t of s.tests) {
      const key = JSON.stringify([t.projectName,s.file,s.line,s.title]);
      assert(!out.has(key), "Duplicate test: "+key);
      out.set(key,{ project:t.projectName,file:basename(s.file),title:s.title,tags:s.tags,run:t });
    }
    for (const sub of suite.suites ?? []) collect(sub);
  }
  assert.equal(report.errors?.length ?? 0,0,"Playwright runner errors");
  collect(report);
  assert(out.size,"Empty browser inventory");
  return out;
}
export function verify(mode, inventory, reports, revision) {
  assert(["smoke","full"].includes(mode),"Unknown browser gate mode");
  const n = mode === "smoke" ? 1 : 4;
  assert.equal(reports.length,n,"Incomplete shard reports");
  if (revision) {
    assert(/^[a-f0-9]{40}$/.test(revision),"Invalid candidate commit");
    for (const report of [inventory,...reports]) assert.equal(report.config?.metadata?.testedRevision,revision,"Wrong or unrecorded candidate commit");
  }
  const expected = rows(inventory), observed = new Set(), passedSmoke = new Set();
  const seenProjects = new Set();
  let skipped = 0;
  for (const report of reports) for (const [key,t] of rows(report)) {
    assert(expected.has(key),"Unexpected test: "+key);
    assert(!observed.has(key),"Overlapping shards: "+key);
    observed.add(key);
    const ok = t.run.status === "expected" && t.run.expectedStatus === "passed" && t.run.results.at(-1)?.status === "passed";
    if (ok) {
      seenProjects.add(t.project);
      if (t.tags.includes("pr-smoke")) passedSmoke.add(JSON.stringify([t.project,t.file,t.title]));
    } else {
      assert(mode === "full" && !t.tags.includes("pr-smoke") && t.run.status === "skipped" &&
        allowedSkips.has(JSON.stringify([t.project,t.file,t.title])) && t.run.expectedStatus === "skipped" && t.run.annotations.some(a=>a.type === "skip"),
        "Browser case did not pass or explicitly skip: "+key);
      skipped++;
    }
  }
  assert.equal(observed.size,expected.size,"Missing browser cases compared to discovery");
  for (const id of smoke) assert(passedSmoke.has(id),"Required smoke missing: "+id);
  if (mode === "full") for (const p of ["desktop","tablet","mobile","webkit-mobile","layout-chromium","layout-webkit","go-process"]) {
    assert(seenProjects.has(p),"Missing browser project: "+p);
  }
  return {cases:observed.size,passed:observed.size-skipped,skipped,shards:n};
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [mode,inventory,...results] = process.argv.slice(2);
  const read = name => JSON.parse(readFileSync(name,"utf8"));
  const v = verify(mode,read(inventory),results.map(read),process.env.GITHUB_SHA);
  console.log("Browser gate ("+mode+"): "+v.passed+" passed; "+v.skipped+" explicitly skipped; "+v.cases+" discovered, "+v.shards+" shard(s).");
}

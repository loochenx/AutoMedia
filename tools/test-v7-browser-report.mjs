import assert from "node:assert/strict";
import test from "node:test";
import { verify } from "./check-v7-browser-report.mjs";

const minimum = [
  ["go-process","../ci-browser/remember.spec.ts"],
  ...["desktop","mobile"].flatMap(p => ["decision-inbox","workflow-review","telegram-login-rotation"].map(f=>[p,f+".spec.ts"])),
];
const layouts = ["tablet","webkit-mobile","layout-chromium","layout-webkit"].map(p=>[p,"example.spec.ts"]);
const titles = {
  "../ci-browser/remember.spec.ts":"勾选记住登录，更换 Go 进程并重开浏览器仍保留登录",
  "decision-inbox.spec.ts":"通知与任务共用待办计数；下一项可以到未加载页，且仅执行读取",
  "workflow-review.spec.ts":"缺集行说明处理进度，任务返回保留原筛选和分页",
  "telegram-login-rotation.spec.ts":"账号凭据可修正，二维码轮换后自动换图，2FA 不改写密码",
};
const spec = ([projectName,file]) => ({
  file,line:1,title:titles[file] ?? file,tags:file==="example.spec.ts"?[]:["pr-smoke"],tests:[{
    projectName,status:"expected",expectedStatus:"passed",results:[{status:"passed"}],annotations:[],
  }],
});
const report = specs => ({suites:[{specs}],errors:[]});
test("mandatory cases must run and pass on the required PR projects",()=>{
  const all=minimum.map(spec), list=report(all);
  assert.equal(verify("smoke",list,[list]).passed,7);
  const wrong = report([{...all[0],title:"unrelated case in the same file"},...all.slice(1)]);
  assert.throws(()=>verify("smoke",wrong,[wrong]),/Required smoke missing/);
  const wrongPath = report([{...all[0],file:"../other/remember.spec.ts"},...all.slice(1)]);
  assert.throws(()=>verify("smoke",wrongPath,[wrongPath]),/Required smoke missing/);
  const sha = "a".repeat(40);
  assert.throws(()=>verify("smoke",list,[list],sha),/Wrong or unrecorded/);
  const current = {...list,config:{metadata:{testedRevision:sha}}};
  assert.equal(verify("smoke",current,[current],sha).passed,7);
  assert.throws(()=>verify("smoke",list,[report(all.slice(1))]),/Missing browser/);
  assert.throws(()=>verify("smoke",report(all.slice(1)),[report(all.slice(1))]),/Required smoke/);
  all[0].tests[0]={...all[0].tests[0],status:"skipped",expectedStatus:"skipped",results:[],annotations:[{type:"skip"}]};
  assert.throws(()=>verify("smoke",list,[list]),/did not pass/);
});
test("release requires complete disjoint shards, every project, and no hidden failures",()=>{
  const all=[...minimum,...layouts].map(spec), list=report(all);
  const shards=[report(all.slice(0,3)),report(all.slice(3,6)),report(all.slice(6,9)),report(all.slice(9))];
  assert.equal(verify("full",list,shards).passed,11);
  assert.throws(()=>verify("full",list,shards.slice(1)),/Incomplete shard/);
  assert.throws(()=>verify("full",list,[...shards.slice(0,3),shards[0]]),/Overlapping shards/);
  const scoped=spec(["desktop","mobile-first.spec.ts"]);
  scoped.title="手机筛选先编辑再应用，重置取消不改变当前列表";
  Object.assign(scoped.tests[0],{status:"skipped",expectedStatus:"skipped",results:[{status:"skipped"}],annotations:[{type:"skip"}]});
  scoped.tags=[];
  all.push(scoped); shards[3].suites[0].specs.push(scoped);
  assert.equal(verify("full",list,shards).skipped,1);
  scoped.title="arbitrary regression"; // No blanket permission for tagged/skipped cases.
  assert.throws(()=>verify("full",list,shards),/did not pass/);
  scoped.title="手机筛选先编辑再应用，重置取消不改变当前列表";
  all.at(-2).tests[0].status="unexpected";
  assert.throws(()=>verify("full",list,shards),/did not pass/);
});

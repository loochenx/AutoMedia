import assert from "node:assert/strict";
import test from "node:test";
import { verify } from "./check-v7-browser-report.mjs";

const minimum = [
  ["go-process","remember.spec.ts"],
  ...["desktop","mobile"].flatMap(p => ["decision-inbox","workflow-review","telegram-login-rotation"].map(f=>[p,f+".spec.ts"])),
];
const layouts = ["tablet","webkit-mobile","layout-chromium","layout-webkit"].map(p=>[p,"example.spec.ts"]);
const spec = ([projectName,file]) => ({
  file,line:1,title:file,tags:file==="example.spec.ts"?[]:["pr-smoke"],tests:[{
    projectName,status:"expected",expectedStatus:"passed",results:[{status:"passed"}],annotations:[],
  }],
});
const report = specs => ({suites:[{specs}],errors:[]});
test("mandatory cases must run and pass on the required PR projects",()=>{
  const all=minimum.map(spec), list=report(all);
  assert.equal(verify("smoke",list,[list]).passed,7);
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
  all.at(-2).tests[0].status="unexpected";
  assert.throws(()=>verify("full",list,shards),/did not pass/);
});

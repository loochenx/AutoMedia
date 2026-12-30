// Red fixtures exercise cases that otherwise silently pass go test -run.
import assert from "node:assert/strict";
import { test } from "node:test";
import { verify } from "./check-v7-real-browser.mjs";

const a="TestCatalogProjectionDoesNotManufactureInboxDecisions", b="TestV6ReviewsInboxFiltersArchivedAndSupersededFailedTransfers";
const emit=(Action,Test,Output)=>({Package:"automedia/internal/api",Action,Test,Output});
const marker=(name,key)=>emit("output",name,"        AM_REAL_BROWSER_SCENARIO "+key+"\n");
const positive=[
  emit("run",a),...["catalog:1440","catalog:390","catalog:320"].map(key=>marker(a,key)),emit("pass",a),
  emit("run",b),...["inbox:1440","inbox:390","pagination:1440","pagination:390"].map(key=>marker(b,key)),emit("pass",b),emit("pass"),
];

test("real browser gate requires both named successful tests and each scenario exactly once",()=>{
  assert.deepEqual(verify(positive),{tests:2,scenarios:7});
  assert.throws(()=>verify([emit("pass")]),/Missing/);
  assert.throws(()=>verify(positive.filter(e=>e.Test!==a)),/Missing/);
  assert.throws(()=>verify(positive.map(e=>e.Test===a?{...e,Test:a+"Renamed"}:e)),/Unexpected/);
  assert.throws(()=>verify(positive.map(e=>e.Test===a&&e.Action==="pass"?{...e,Action:"skip"}:e)),/failed or skipped/);
  assert.throws(()=>verify(positive.filter(e=>!e.Output?.includes("pagination:1440"))),/Missing browser scenario/);
  assert.throws(()=>verify(positive.flatMap(e=>e.Output?.includes("catalog:320")?[e,e]:[e])),/Duplicate scenario/);
  assert.throws(()=>verify(positive.map(e=>e.Output?.includes("catalog:320")?{...e,Test:b}:e)),/outside running test|Unexpected scenario/);
  assert.throws(()=>verify(positive.filter(e=>e.Test).concat(emit("fail"))),/failed or skipped/);
  assert.throws(()=>verify(positive.concat(emit("pass"))),/exactly one passing Go package/);
});

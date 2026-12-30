// A successful go test exit alone does not prove -run matched anything or
// that the opt-in Chromium branches ran. Require exact test/pass events and
// one completed marker for every required scenario/viewport.
import assert from "node:assert/strict";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";

const suite = "automedia/internal/api";
const expected = new Map([
  ["TestCatalogProjectionDoesNotManufactureInboxDecisions", ["catalog:1440", "catalog:390", "catalog:320"]],
  ["TestV6ReviewsInboxFiltersArchivedAndSupersededFailedTransfers", ["inbox:1440", "inbox:390", "pagination:1440", "pagination:390"]],
]);

export function verify(events) {
  const tests = new Map([...expected.keys()].map(name => [name, {run:0, pass:0, marks:new Set()}]));
  let pkgPass=0, scenarios=0;
  for (const e of events) {
    assert.equal(e.Package,suite,"Unexpected Go test package");
    assert(!["fail","skip"].includes(e.Action),"Go regression failed or skipped: "+(e.Test ?? suite));
    if (!e.Test) {
      if (e.Action==="pass") pkgPass++;
      assert(!e.Output?.includes("AM_REAL_BROWSER_SCENARIO"),"Unattributed browser marker");
      continue;
    }
    const row=tests.get(e.Test);
    assert(row,"Unexpected Go test: "+e.Test);
    if (e.Action==="run") row.run++;
    if (e.Action==="pass") row.pass++;
    const output=e.Output ?? "";
    if (output.includes("AM_REAL_BROWSER_SCENARIO")) {
      assert.equal(e.Action,"output","Invalid browser event");
      // Go associates each stdout line of t.Log with its test. A marker may
      // have the runner's filename/line prefix, but no arbitrary suffix.
      const match=output.match(/^(?:\s*|\s*\S+\.go:\d+:\s*)AM_REAL_BROWSER_SCENARIO ([a-z]+:\d+)\s*$/);
      assert(match,"Malformed scenario marker");
      const key=match[1];
      assert(row.run===1 && row.pass===0,"Scenario outside running test");
      assert(expected.get(e.Test).includes(key),"Unexpected scenario: "+key);
      assert(!row.marks.has(key),"Duplicate scenario: "+key);
      row.marks.add(key);
      scenarios++;
    }
  }
  assert.equal(pkgPass,1,"Expected exactly one passing Go package");
  for (const [name,want] of expected) {
    const row=tests.get(name);
    assert(row.run===1 && row.pass===1,"Missing or duplicate passing Go regression: "+name);
    assert.deepEqual([...row.marks].sort(),[...want].sort(),"Missing browser scenario in "+name);
  }
  return {tests:tests.size,scenarios};
}
if (process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href) {
  const events=[];
  for await (const line of createInterface({input:process.stdin})) {
    const e=JSON.parse(line);
    events.push(e);
    if (e.Output) process.stdout.write(e.Output);
  }
  const out=verify(events);
  console.log("Real-browser gate: "+out.tests+" Go tests, "+out.scenarios+" completed browser scenarios.");
}

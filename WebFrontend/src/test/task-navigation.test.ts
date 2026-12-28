import { describe, expect, it } from "vitest";
import { taskRedirectState, taskSectionRedirect } from "../features/jobs/taskNavigation";

describe("task section aliases (successful capability discovery)", () => {
  it.each([
    ["/jobs", "", "/jobs/inbox"],
    ["/jobs", "?state=attention", "/jobs/inbox"],
    ["/jobs", "?scope=resources&after=page%2F2", "/jobs/inbox?scope=resources&after=page%2F2"],
    ["/jobs", "?view=reviews&after=abc", "/jobs/inbox?after=abc&scope=resources"],
    ["/jobs", "?state=attention&function=delivery&attention=original_file", "/jobs/inbox?function=delivery&attention=original_file"],
    ["/jobs", "?function=transfer", "/jobs/inbox?function=transfer"],
    ["/jobs/queue", "?state=attention&scope=resources", "/jobs/inbox?scope=resources"],
    ["/jobs", "?state=running&function=search", "/jobs/queue?state=running&function=search"],
    ["/jobs", "?state=waiting", "/jobs/queue?state=waiting"],
    ["/jobs", "?state=watch&function=transfer", "/jobs/queue?state=watch&function=transfer"],
    ["/jobs", "?state=done", "/jobs/queue?state=done&history=all"],
    ["/jobs", "?state=done&history=failed&function=system", "/jobs/queue?state=done&history=failed&function=system"],
    ["/jobs", "?history=all&function=delivery", "/jobs/queue?history=all&function=delivery&state=done"],
    ["/jobs/inbox", "?state=done&history=failed", "/jobs/queue?state=done&history=failed"],
  ])("%s%s keeps its meaning at %s, in one replace", (path, query, expected) => {
    const target = taskSectionRedirect(path, query);
    expect(target).toBe(expected);
    const url = new URL(target!, "http://localhost");
    expect(taskSectionRedirect(url.pathname, url.search)).toBeNull();
  });
  it("never rewrites a row anchor from another URL", () => {
    const from="/jobs?state=done", to="/jobs/queue?state=done&history=all";
    const state = {rowAnchor:{id:"job:x",url:from,pages:2,top:12}, posterReturnKey:"key", reviewFocus:"job:x"};
    expect(taskRedirectState(state, from, to)).toEqual({...state,rowAnchor:{...state.rowAnchor,url:to}});
    expect(taskRedirectState(state, "/jobs?state=watch", to)).toBe(state);
    expect(taskRedirectState(null,from,to)).toBeNull();
  });
});

import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import ts from "typescript";
import { describe, expect, it } from "vitest";

const src = join(process.cwd(), "src");
function sources(folder: string): string[] {
  return readdirSync(folder, { withFileTypes: true }).flatMap(entry => {
    const p = join(folder, entry.name);
    if (entry.isDirectory()) return sources(p);
    return /\.tsx$/.test(p) && !p.includes(".test.") ? [p] : [];
  });
}
describe("shadcn application boundary", () => {
  it("业务页面、壳层和共享流程不绕过交互基础件，原生语义列表与链接保留", () => {
    const raw = new Set(["button", "input", "select", "textarea", "dialog", "table", "label"]);
    const unmatched: string[] = [];
    for (const path of ["app", "features", "shared"].flatMap(dir => sources(join(src, dir)))) {
      const file = ts.createSourceFile(path, readFileSync(path, "utf8"), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
      function visit(node: ts.Node) {
        if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
          const tag = node.tagName.getText(file);
          if (raw.has(tag)) unmatched.push(relative(src, path) + ":" + (file.getLineAndCharacterOfPosition(node.getStart(file)).line + 1) + " " + tag);
        }
        ts.forEachChild(node, visit);
      }
      visit(file);
    }
    expect(unmatched).toEqual([]);
  });
});

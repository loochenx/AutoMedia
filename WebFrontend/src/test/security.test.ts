import { describe, expect, it } from "vitest";
import { safeExternalUrl } from "../api";

describe("safeExternalUrl", () => {
  it("只允许 http 和 https 链接", () => {
    expect(safeExternalUrl("https://example.com/path")).toBe(
      "https://example.com/path",
    );
    expect(safeExternalUrl("http://example.com")).toBe("http://example.com/");
    expect(safeExternalUrl("javascript:alert(1)")).toBeNull();
    expect(safeExternalUrl("data:text/html,<script>alert(1)</script>")).toBeNull();
  });
});

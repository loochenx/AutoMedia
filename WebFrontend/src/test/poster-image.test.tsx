import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { PosterImage } from "../shared/components/PosterImage";

describe("PosterImage", () => {
  afterEach(cleanup);

  it("加载海报并使用安全的图片属性", () => {
    render(<PosterImage src="https://image.tmdb.org/t/p/w342/poster.jpg" title="将夜" />);

    const poster = screen.getByRole("img", { name: "将夜海报" });
    const image = poster.querySelector("img");
    expect(image).toHaveAttribute("src", "https://image.tmdb.org/t/p/w342/poster.jpg");
    expect(image).toHaveAttribute("loading", "lazy");
    expect(image).toHaveAttribute("decoding", "async");
    expect(image).toHaveAttribute("referrerpolicy", "no-referrer");
  });

  it("海报缺失或加载失败时显示占位", () => {
    const { rerender } = render(<PosterImage src={null} title="将夜" variant="card" />);
    expect(screen.getByText("暂无海报")).toBeInTheDocument();

    rerender(<PosterImage src="https://image.tmdb.org/t/p/w342/missing.jpg" title="将夜" variant="card" />);
    fireEvent.error(screen.getByRole("img", { name: "将夜海报" }).querySelector("img")!);
    expect(screen.getByText("暂无海报")).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "将夜海报" }).querySelector("img")).toBeNull();
  });

  it("地址变化后重新尝试加载", () => {
    const { rerender } = render(<PosterImage src="https://image.tmdb.org/t/p/w342/old.jpg" title="将夜" />);
    fireEvent.error(screen.getByRole("img", { name: "将夜海报" }).querySelector("img")!);

    rerender(<PosterImage src="/api/v1/library/poster/server/item" title="将夜" />);
    expect(screen.getByRole("img", { name: "将夜海报" }).querySelector("img")).toHaveAttribute(
      "src",
      "/api/v1/library/poster/server/item",
    );
  });
});

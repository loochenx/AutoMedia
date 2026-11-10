import type { ReactNode } from "react";
import { PosterImage } from "./PosterImage";

export function MediaOverview({
  label,
  title,
  poster,
  children,
}: {
  label: string;
  title?: string | null;
  poster?: string | null;
  children: ReactNode;
}) {
  return (
    <section className="media-overview" aria-label={label}>
      <div className="media-overview-poster">
        <PosterImage src={poster} title={title ?? undefined} variant="card" />
      </div>
      <div className="media-overview-copy">{children}</div>
    </section>
  );
}

import type { ReactNode } from "react";
import { Link } from "react-router-dom";

type Props = {
  id: string;
  to: string;
  wall: { remember: (id: string) => void; returnKey: string };
  unavailable?: boolean;
  children: ReactNode;
};

/** Keep the native link (including the context menu) as the tile's only focus target. */
export function PosterLink({ id, to, wall, unavailable, children }: Props) {
  const tile = { className: "poster-card", "data-slot": "poster-link", "data-poster-id": id };
  // Cached subscription snapshots are read-only: even copy/open in a new tab must not
  // offer an unverified destination. Never simulate a disabled link with an active href.
  if (unavailable) return <div {...tile} aria-disabled="true">{children}</div>;
  return (
    <Link {...tile} to={to} state={{ posterReturnKey: wall.returnKey }}
      onClick={event => {
        if (!event.defaultPrevented && event.button === 0 &&
            !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) wall.remember(id);
      }}
    >{children}</Link>
  );
}

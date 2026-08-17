import { ImageOff } from "lucide-react";
import { useEffect, useState } from "react";

export function PosterImage({
  src,
  title,
  variant = "compact",
}: {
  src?: string | null;
  title?: string;
  variant?: "compact" | "card";
}) {
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setFailed(false);
  }, [src]);

  const label = title ? `${title}海报` : "媒体海报";
  const canRender = Boolean(src) && !failed;

  return (
    <div className={`poster-image poster-image-${variant}`} role="img" aria-label={label}>
      {canRender ? (
        <img
          src={src!}
          alt=""
          loading="lazy"
          decoding="async"
          referrerPolicy={src!.startsWith("https://image.tmdb.org/") ? "no-referrer" : undefined}
          onError={() => setFailed(true)}
        />
      ) : (
        <span className="poster-placeholder" aria-hidden="true">
          <ImageOff size={variant === "card" ? 24 : 17} />
          {variant === "card" && <span>暂无海报</span>}
        </span>
      )}
    </div>
  );
}

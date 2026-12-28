import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

export function Card({ className, ...props }: ComponentProps<"article">) {
  return <article data-slot="card" className={cn("rounded-lg border border-solid border-border bg-card text-card-foreground", className)} {...props} />;
}

// Named dashboard/settings regions must remain sections, not nested articles.
// The original panel class owns density and background in contextual CSS.
export function CardSection({ className, ...props }: ComponentProps<"section">) {
  return <section data-slot="card" className={cn("panel rounded-lg border border-solid border-border bg-card text-card-foreground", className)} {...props} />;
}

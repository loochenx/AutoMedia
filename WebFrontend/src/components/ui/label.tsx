import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

// Keep implicit label/control associations and the native picker. Individual
// layouts can be inline, stacked, or checkbox/switch rows.
export function Label({ className, ...props }: ComponentProps<"label">) {
  return <label data-slot="label" className={cn("text-foreground", className)} {...props} />;
}

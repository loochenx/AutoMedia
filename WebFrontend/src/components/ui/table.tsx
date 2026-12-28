import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

// Keep the table in its native accessibility tree, without an extra scrolling
// region: the three-column outcomes table must reflow at 320px.
export function Table({ className, ...props }: ComponentProps<"table">) {
  return <table data-slot="table" className={cn("w-full border-collapse text-sm", className)} {...props} />;
}

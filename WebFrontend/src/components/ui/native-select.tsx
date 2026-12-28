import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

// Preserve select's immediate parent, native picker, label, ref and selected
// options. The caret is supplied by base.css rather than a wrapper + icon.
export function NativeSelect({ className, ...props }: ComponentProps<"select">) {
  return <select data-slot="native-select" className={cn("w-full min-w-0 rounded-md border-input bg-(--well) text-foreground focus-visible:border-ring disabled:opacity-50", className)} {...props} />;
}

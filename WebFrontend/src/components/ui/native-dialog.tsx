import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

// Retain the browser top layer, modal focus trap and close/cancel protocol.
// Business-level draft guards/return focus belong to shared/ui/Dialog.
export function NativeDialog({ className, ...props }: ComponentProps<"dialog">) {
  return <dialog data-slot="dialog-content" className={cn("max-w-full border-border bg-card text-card-foreground", className)} {...props} />;
}

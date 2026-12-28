import type { ComponentProps } from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const alertVariants = cva("rounded-md border border-solid px-3 py-2 text-sm", {
  variants: { tone: {
    success: "border-(--success-line) bg-(--success-bg) text-(--success-fg)",
    warning: "border-(--warning-line) bg-(--warning-bg) text-(--warning-fg)",
    error: "border-(--danger-line) bg-(--danger-bg) text-(--danger-fg)",
  } },
});

export function Alert({ className, tone, ...props }: ComponentProps<"div"> & VariantProps<typeof alertVariants>) {
  return <div data-slot="alert" role="alert" className={cn(alertVariants({ tone }), className)} {...props} />;
}

// Shell-wide warnings stay complementary landmarks. Do not convert inline
// field validation or factual live text into attention-grabbing alert boxes.
export function AlertBanner({ className, ...props }: ComponentProps<"aside">) {
  return <aside data-slot="alert" role="alert" className={cn("global-alert", className)} {...props} />;
}

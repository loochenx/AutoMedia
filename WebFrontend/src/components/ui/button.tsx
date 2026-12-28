import type { ComponentProps } from "react";
import { Slot } from "@radix-ui/react-slot";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

// Local adaptation of the shadcn/ui new-york Button: same variants/Slot API;
// minimum (not fixed) height allows text zoom and multiline Chinese labels.
export const buttonVariants = cva(
  "inline-flex min-w-0 max-w-full items-center justify-center gap-2 rounded-md border border-solid font-medium text-sm leading-snug no-underline disabled:cursor-not-allowed disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring [&_svg]:shrink-0",
  {
    variants: {
      variant: {
        default: "border-transparent bg-primary text-primary-foreground hover:bg-(--primary-hover) active:bg-(--primary-deep) disabled:border-input disabled:bg-muted disabled:text-muted-foreground disabled:opacity-100",
        secondary: "border-transparent bg-secondary text-secondary-foreground hover:bg-(--surface-3)",
        outline: "border-input bg-secondary text-foreground hover:border-(--line-strong) hover:bg-(--surface-3)",
        accent: "border-input bg-(--accent-2) text-(--accent-fg) hover:border-(--accent)",
        ghost: "border-transparent bg-transparent text-muted-foreground hover:bg-secondary hover:text-foreground",
        destructive: "border-(--danger-line) bg-(--danger-bg) text-(--danger-fg) hover:bg-(--danger-bg-2)",
        link: "border-transparent bg-transparent text-(--accent-fg-2) underline-offset-4 hover:underline",
      },
      size: { default: "min-h-9 px-3 py-1.5", sm: "min-h-8 px-2.5 py-1", lg: "min-h-11 px-4 py-2", icon: "min-h-9 min-w-9 p-2" },
    },
    defaultVariants: { variant: "default", size: "default" },
  },
);

export function Button({ asChild = false, className, variant, size, ...props }: ComponentProps<"button"> & VariantProps<typeof buttonVariants> & { asChild?: boolean }) {
  const Comp = asChild ? Slot : "button";
  return <Comp data-slot="button" data-variant={variant ?? "default"} data-size={size ?? "default"} className={cn(buttonVariants({ variant, size }), className)} {...props} />;
}

// A poster is a spatial-navigation tile, not a padded toolbar button. Keep a
// single native focus target for focus restoration and the wall's arrow keys.
export function PosterButton({ className, type = "button", ...props }: ComponentProps<"button">) {
  return <button type={type} data-slot="poster-action" className={cn("poster-card", className)} {...props} />;
}

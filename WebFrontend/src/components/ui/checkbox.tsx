import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

export function NativeCheckbox({ className, type = "checkbox", ...props }: ComponentProps<"input">) {
  return <input data-slot="checkbox" type={type} className={cn("accent-(--accent) focus-visible:outline-ring disabled:cursor-not-allowed", className)} {...props} />;
}

export function NativeRadio({ className, ...props }: Omit<ComponentProps<"input">, "type">) {
  return <input data-slot="radio" type="radio" className={cn("accent-(--accent) focus-visible:outline-ring disabled:cursor-not-allowed", className)} {...props} />;
}

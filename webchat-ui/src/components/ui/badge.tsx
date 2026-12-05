import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-semibold leading-5 whitespace-nowrap",
  {
    variants: {
      variant: {
        default: "border-border bg-subtle text-muted-foreground",
        accent: "border-accent-border bg-accent-tint text-accent-text",
        ok: "border-ok-border bg-ok-tint text-ok",
        warn: "border-warn-border bg-warn-tint text-warn",
        danger: "border-error-border bg-error-tint text-error-text",
        info: "border-info-border bg-info-tint text-info",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  },
);

export interface BadgeProps
  extends React.HTMLAttributes<HTMLSpanElement>,
    VariantProps<typeof badgeVariants> {}

export function Badge({ className, variant, ...props }: BadgeProps) {
  return <span className={cn(badgeVariants({ variant, className }))} {...props} />;
}

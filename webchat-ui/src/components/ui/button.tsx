import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const buttonVariants = cva(
  "inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-lg text-sm font-semibold transition-[color,background-color,border-color,box-shadow,transform] duration-150 motion-safe:active:scale-[0.985] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:pointer-events-none disabled:opacity-50",
  {
    variants: {
      variant: {
        default:
          "bg-primary text-primary-foreground hover:bg-primary-hover active:opacity-90",
        secondary:
          "border border-border-strong bg-subtle text-foreground hover:bg-hover active:bg-active",
        outline:
          "border border-border bg-transparent text-muted-foreground hover:border-border-strong hover:bg-hover hover:text-foreground active:bg-active",
        ghost:
          "bg-transparent text-muted-foreground hover:bg-hover hover:text-foreground active:bg-active",
        destructive:
          "bg-destructive text-destructive-foreground hover:brightness-95 active:brightness-90",
        "destructive-outline":
          "border border-error-border bg-error-tint text-error-text hover:border-error-text active:brightness-95",
      },
      size: {
        xs: "min-h-7 px-2 text-xs rounded-md",
        sm: "min-h-8 px-2.5 text-xs rounded-lg",
        default: "min-h-10 px-3.5 text-sm",
        lg: "min-h-11 px-5 text-sm",
        icon: "size-9 p-0 shrink-0",
        "icon-touch": "size-11 p-0 shrink-0",
      },
    },
    defaultVariants: {
      variant: "default",
      size: "default",
    },
  },
);

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement>,
    VariantProps<typeof buttonVariants> {}

export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, type = "button", ...props }, ref) => (
    <button
      ref={ref}
      type={type}
      className={cn(buttonVariants({ variant, size, className }))}
      {...props}
    />
  ),
);
Button.displayName = "Button";

export { buttonVariants };

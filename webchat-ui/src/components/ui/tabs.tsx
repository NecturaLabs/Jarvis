import * as React from "react";
import * as TabsPrimitive from "@radix-ui/react-tabs";
import { cn } from "@/lib/utils";

export const Tabs = TabsPrimitive.Root;

export const TabsList = React.forwardRef<
  React.ComponentRef<typeof TabsPrimitive.List>,
  React.ComponentPropsWithoutRef<typeof TabsPrimitive.List>
>(({ className, ...props }, ref) => (
  <TabsPrimitive.List
    ref={ref}
    className={cn(
      "inline-flex items-center gap-0.5 rounded-xl border border-border bg-subtle p-0.5",
      className,
    )}
    {...props}
  />
));
TabsList.displayName = "TabsList";

export const TabsTrigger = React.forwardRef<
  React.ComponentRef<typeof TabsPrimitive.Trigger>,
  React.ComponentPropsWithoutRef<typeof TabsPrimitive.Trigger>
>(({ className, "aria-controls": controls, ...props }, ref) => (
  // The page shows its views without Radix's TabsContent, so the panel Radix would name is never
  // on the page: a tab names the panel it controls only when the caller passes one.
  <TabsPrimitive.Trigger
    ref={ref}
    className={cn(
      "inline-flex min-h-8 items-center justify-center gap-1.5 rounded-[0.55rem] px-3 py-1 text-xs font-semibold text-muted-foreground transition-colors duration-150 hover:text-foreground active:opacity-85 focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-ring data-[state=active]:bg-elevated data-[state=active]:text-foreground data-[state=active]:shadow-xs data-[state=active]:ring-1 data-[state=active]:ring-inset data-[state=active]:ring-border",
      className,
    )}
    {...props}
    aria-controls={controls}
  />
));
TabsTrigger.displayName = "TabsTrigger";

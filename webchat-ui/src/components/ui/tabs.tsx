import * as React from "react";
import * as TabsPrimitive from "@radix-ui/react-tabs";
import { cn } from "@/lib/utils";

export const Tabs = TabsPrimitive.Root;

export const TabsList = React.forwardRef<
  React.ComponentRef<typeof TabsPrimitive.List>,
  React.ComponentPropsWithoutRef<typeof TabsPrimitive.List>
>(({ className, children, ...props }, ref) => {
  const innerRef = React.useRef<HTMLDivElement | null>(null);
  const [thumb, setThumb] = React.useState<{ left: number; width: number; ready: boolean }>({
    left: 0,
    width: 0,
    ready: false,
  });
  const [animated, setAnimated] = React.useState(false);

  const setRefs = React.useCallback(
    (node: HTMLDivElement | null) => {
      innerRef.current = node;
      if (typeof ref === "function") ref(node);
      else if (ref) ref.current = node;
    },
    [ref],
  );

  const measure = React.useCallback(() => {
    const list = innerRef.current;
    if (!list) return;
    const active = list.querySelector<HTMLElement>('[role="tab"][data-state="active"]');
    if (!active) {
      setThumb((prev) => prev.ready ? { ...prev, ready: false } : prev);
      return;
    }
    setThumb((prev) => {
      const next = { left: active.offsetLeft, width: active.offsetWidth, ready: true };
      if (prev.ready && prev.left === next.left && prev.width === next.width) return prev;
      return next;
    });
  }, []);

  React.useLayoutEffect(() => {
    measure();
    const list = innerRef.current;
    if (!list) return;
    const mo = new MutationObserver(measure);
    mo.observe(list, { attributes: true, subtree: true, attributeFilter: ["data-state"] });
    const ro = new ResizeObserver(measure);
    ro.observe(list);
    const raf = window.requestAnimationFrame(() => setAnimated(true));
    return () => {
      mo.disconnect();
      ro.disconnect();
      window.cancelAnimationFrame(raf);
    };
  }, [measure, children]);

  return (
    <TabsPrimitive.List
      ref={setRefs}
      className={cn(
        "relative inline-flex items-center gap-0.5 rounded-xl border border-border bg-subtle p-0.5",
        className,
      )}
      {...props}
    >
      {thumb.ready ? (
        <span
          aria-hidden="true"
          style={{
            transform: `translate3d(${thumb.left}px, 0, 0)`,
            width: `${thumb.width}px`,
          }}
          className={cn(
            "pointer-events-none absolute inset-y-0.5 left-0 z-0 rounded-[0.55rem] bg-elevated ring-1 ring-inset ring-border shadow-xs",
            animated &&
              "transition-[transform,width] duration-200 ease-[cubic-bezier(0.22,1,0.36,1)] motion-reduce:transition-none",
          )}
        />
      ) : null}
      {children}
    </TabsPrimitive.List>
  );
});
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
      "relative z-10 inline-flex min-h-8 items-center justify-center gap-1.5 rounded-[0.55rem] px-3 py-1 text-xs font-semibold text-muted-foreground transition-colors duration-150 hover:text-foreground active:opacity-85 focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-ring data-[state=active]:text-foreground",
      className,
    )}
    {...props}
    aria-controls={controls}
  />
));
TabsTrigger.displayName = "TabsTrigger";

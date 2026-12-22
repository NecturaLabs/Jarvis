import * as React from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

interface WorkspaceActionDialogProps {
  title: React.ReactNode;
  description: React.ReactNode;
  confirmLabel: string;
  cancelLabel?: string;
  destructive?: boolean;
  busy?: boolean;
  error?: string;
  /** A choice that belongs to the action, under its description. */
  children?: React.ReactNode;
  onCancel: () => void;
  onConfirm: () => void;
}

export function WorkspaceActionDialog({
  title,
  description,
  confirmLabel,
  cancelLabel = "Cancel",
  destructive = false,
  busy = false,
  error,
  children,
  onCancel,
  onConfirm,
}: WorkspaceActionDialogProps) {
  const close = React.useRef(() => {});
  React.useLayoutEffect(() => {
    close.current = () => {
      if (!busy) onCancel();
    };
  }, [busy, onCancel]);
  const onOpenChange = React.useCallback((open: boolean) => {
    if (!open) close.current();
  }, []);

  return (
    <Dialog open onOpenChange={onOpenChange}>
      <DialogContent
        showClose={false}
        // A choice is not ringed before it is reached: with one, focus starts on the dialog itself.
        focusContainerOnOpen={Boolean(children)}
        className="overflow-y-auto sm:max-w-md"
      >
        <DialogHeader className="pr-0">
          <DialogTitle className="[overflow-wrap:anywhere]">{title}</DialogTitle>
          <DialogDescription className="[overflow-wrap:anywhere]">{description}</DialogDescription>
        </DialogHeader>
        {children}
        {error ? <p role="alert" className="text-sm text-error-text [overflow-wrap:anywhere]">{error}</p> : null}
        <div className="mt-2 flex shrink-0 flex-wrap justify-end gap-2">
          <Button type="button" variant="secondary" aria-disabled={busy} onClick={() => close.current()} className="min-h-10">
            {cancelLabel}
          </Button>
          <Button
            type="button"
            variant={destructive ? "destructive" : "default"}
            aria-disabled={busy}
            onClick={() => { if (!busy) onConfirm(); }}
            className="min-h-10"
          >
            {busy ? "Working…" : confirmLabel}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

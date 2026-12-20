import * as React from "react";
import { Button } from "@/components/ui/button";
import type { ButtonProps } from "@/components/ui/button";

export function ConfirmAction({
  label,
  target,
  title,
  consequence,
  disabled,
  variant,
  onConfirm,
}: {
  label: string;
  target: string;
  title: string;
  consequence: string;
  disabled: boolean;
  variant?: ButtonProps["variant"];
  onConfirm: () => void;
}) {
  const dialog = React.useRef<HTMLDialogElement>(null);
  const id = React.useId();
  return (
    <>
      <Button size="sm" variant={variant ?? "destructive-outline"} disabled={disabled}
        aria-label={`${label} ${target}`} aria-haspopup="dialog"
        onClick={() => dialog.current?.showModal()} className="pointer-coarse:min-h-10">
        {label}
      </Button>
      <dialog
        ref={dialog}
        aria-labelledby={`${id}-title`}
        aria-describedby={`${id}-description`}
        onKeyDown={(event) => event.stopPropagation()}
        className="m-auto max-h-[90dvh] w-[min(26rem,calc(100%-2rem))] overflow-y-auto overscroll-contain rounded-xl border border-border bg-surface p-5 text-foreground shadow-dialog backdrop:bg-[var(--scrim)]"
      >
        <h3 id={`${id}-title`} className="text-base font-semibold wrap-anywhere">{title}</h3>
        <p id={`${id}-description`} className="mt-2 text-sm text-muted-foreground">{consequence}</p>
        <div className="mt-5 flex flex-wrap justify-end gap-2">
          <Button autoFocus variant="outline" onClick={() => dialog.current?.close()}>Cancel</Button>
          <Button variant="destructive" onClick={() => {
            dialog.current?.close();
            onConfirm();
          }}>{label}</Button>
        </div>
      </dialog>
    </>
  );
}

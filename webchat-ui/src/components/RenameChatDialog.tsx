import * as React from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { failureText } from "@/lib/connection";
import { validateChatTitle } from "@/lib/chatTitles";
import { SessionEndedError } from "@/lib/api";

export function RenameChatDialog({
  title,
  onClose,
  onSave,
}: {
  title: string;
  onClose: () => void;
  onSave: (title: string) => Promise<void>;
}) {
  const inputId = React.useId();
  const errorId = React.useId();
  const savingRef = React.useRef(false);
  const [value, setValue] = React.useState(title);
  const [saving, setSaving] = React.useState(false);
  const [error, setError] = React.useState("");
  const onOpenChange = React.useCallback((open: boolean) => {
    if (!open && !savingRef.current) onClose();
  }, [onClose]);

  return (
    <Dialog open onOpenChange={onOpenChange}>
      <DialogContent showClose={false} focusContainerOnOpen={false} className="sm:max-w-md">
        <DialogHeader className="pr-0">
          <DialogTitle>Rename chat</DialogTitle>
          <DialogDescription>Give this chat a title you’ll recognize.</DialogDescription>
        </DialogHeader>
        <form
          noValidate
          className="grid gap-3"
          onSubmit={async (event) => {
            event.preventDefault();
            if (savingRef.current) return;
            setError("");
            try {
              const next = validateChatTitle(value);
              savingRef.current = true;
              setSaving(true);
              await onSave(next);
              onClose();
            } catch (err) {
              if (err instanceof SessionEndedError) onClose();
              else setError(failureText(err, "Could not rename chat."));
            } finally {
              savingRef.current = false;
              setSaving(false);
            }
          }}
        >
          <div className="grid gap-1.5">
            <label htmlFor={inputId} className="text-xs font-semibold text-muted-foreground">
              Chat title
            </label>
            <input
              id={inputId}
              dir="auto"
              required
              autoComplete="off"
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? errorId : undefined}
              readOnly={saving}
              value={value}
              onFocus={(event) => event.currentTarget.select()}
              onChange={(event) => {
                setValue(event.target.value);
                setError("");
              }}
              className="jarvis-field min-h-10 w-full rounded-lg border px-3 text-base text-foreground focus:outline-none focus-visible:outline-none sm:text-sm"
            />
          </div>
          {error ? <p id={errorId} role="alert" className="break-words text-sm text-error-text">{error}</p> : null}
          <div className="grid grid-cols-2 gap-2 sm:flex sm:justify-end">
            <Button type="button" variant="secondary" disabled={saving} onClick={onClose} className="min-h-10">
              Cancel
            </Button>
            <Button type="submit" disabled={saving} className="min-h-10">
              {saving ? "Renaming…" : "Rename"}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}

import * as React from "react";
import { WorkspaceActionDialog } from "@/components/WorkspaceActionDialog";
import { Button } from "@/components/ui/button";

/** A row's button for something that needs a second word: it asks in the page's own confirmation. */
export function ConfirmAction({ label, target, title, consequence, disabled, onConfirm }: {
  label: string;
  target: string;
  title: string;
  consequence: string;
  disabled: boolean;
  onConfirm: () => void;
}) {
  const [asking, setAsking] = React.useState(false);
  return (
    <>
      <Button size="sm" variant="secondary" disabled={disabled} aria-label={`${label} ${target}`} aria-haspopup="dialog"
        onClick={() => setAsking(true)} className="pointer-coarse:min-h-11">
        {label}
      </Button>
      {asking ? (
        <WorkspaceActionDialog title={title} description={consequence} confirmLabel={label} destructive
          onCancel={() => setAsking(false)} onConfirm={() => { setAsking(false); onConfirm(); }} />
      ) : null}
    </>
  );
}

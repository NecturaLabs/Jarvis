import * as React from "react";
import { pendingFile, RefusedFileError, tooLarge, upload } from "@/lib/attachments";
import { SessionEndedError } from "@/lib/api";
import { failureText } from "@/lib/connection";
import type { PendingFile } from "@/types";

type FolderFile = PendingFile & { folder: string };

/** Files on their way into folders of the workspace. They go on while another page of Jarvis is open. */
export function useFolderUploads({ onKept, onSignedOut }: {
  /** A file is now in `folder`. */
  onKept: (folder: string) => void;
  onSignedOut: () => void;
}) {
  const all = React.useRef<FolderFile[]>([]);
  const [files, setFiles] = React.useState<FolderFile[]>([]);
  /** What came last, said for a moment. */
  const [said, setSaid] = React.useState("");
  React.useEffect(() => {
    if (!said) return;
    const timer = window.setTimeout(() => setSaid(""), 6000);
    return () => window.clearTimeout(timer);
  }, [said]);
  const keep = React.useCallback((next: FolderFile[]) => {
    all.current = next;
    setFiles(next);
  }, []);
  const told = React.useRef({ onKept, onSignedOut });
  told.current = { onKept, onSignedOut };

  const send = React.useCallback((file: FolderFile) => {
    const { signal } = file.stop;
    const change = (next: Partial<PendingFile>) => {
      if (!signal.aborted) keep(all.current.map((one) => one.localId === file.localId ? { ...one, ...next } : one));
    };
    change({ sent: 0, error: undefined });
    const path = file.folder ? `${file.folder}/${file.name}` : file.name;
    upload(`/api/files/upload?path=${encodeURIComponent(path)}`, file.file, { signal, onProgress: (sent) => change({ sent }) })
      .then(({ note, size }) => {
        if (signal.aborted) return;
        // Only what was left out of it is worth a second look.
        if (note) change({ id: file.localId, note, size: size ?? file.size });
        else keep(all.current.filter((one) => one.localId !== file.localId));
        setSaid(`Uploaded ${path}`);
        told.current.onKept(file.folder);
      })
      .catch((err) => {
        if (signal.aborted) return;
        if (err instanceof SessionEndedError) told.current.onSignedOut();
        change({ error: failureText(err, "The file couldn’t be uploaded."), refused: err instanceof RefusedFileError });
      });
  }, [keep]);

  const add = React.useCallback((added: File[], folder: string) => {
    for (const file of added) {
      const refusal = tooLarge(file);
      const pending: FolderFile = { ...pendingFile(file), folder, ...(refusal ? { error: refusal, refused: true } : {}) };
      keep([...all.current, pending]);
      if (!refusal) send(pending);
    }
  }, [keep, send]);

  const retry = React.useCallback((localId: string) => {
    const file = all.current.find((one) => one.localId === localId);
    if (file) send(file);
  }, [send]);

  const remove = React.useCallback((localId: string) => {
    all.current.find((one) => one.localId === localId)?.stop.abort();
    keep(all.current.filter((one) => one.localId !== localId));
  }, [keep]);

  /** Another account may be signed in next: nothing of this one goes on. */
  const clear = React.useCallback(() => {
    for (const file of all.current) file.stop.abort();
    keep([]);
    setSaid("");
  }, [keep]);

  return { files, said, add, retry, remove, clear };
}

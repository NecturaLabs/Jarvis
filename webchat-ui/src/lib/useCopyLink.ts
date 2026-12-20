import * as React from "react";

export function useCopyLink() {
  const [feedback, setFeedback] = React.useState<{
    key: string;
    copied: boolean;
  } | null>(null);
  const request = React.useRef(0);
  const timer = React.useRef<number | undefined>(undefined);
  const reset = React.useCallback(() => {
    request.current += 1;
    window.clearTimeout(timer.current);
    setFeedback(null);
  }, []);

  React.useEffect(() => () => {
    request.current += 1;
    window.clearTimeout(timer.current);
  }, []);

  const copy = async (key: string, input: HTMLInputElement) => {
    reset();
    const id = request.current;
    const url = input.value;
    const current = () => request.current === id && input.isConnected && input.value === url;
    try {
      await navigator.clipboard.writeText(url);
      if (!current()) return;
      setFeedback({ key, copied: true });
      timer.current = window.setTimeout(() => setFeedback(null), 1800);
    } catch {
      if (!current()) return;
      input.focus();
      input.select();
      setFeedback({ key, copied: false });
    }
  };

  return { feedback, reset, copy };
}

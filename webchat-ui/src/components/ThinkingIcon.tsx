// A thought bubble is distinct from Jarvis's chat-tab speech bubble and from a loading spinner.
export function ThinkingIcon({ className }: { className?: string }) {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" className={className}>
      <path d="M8.3 16A4.2 4.2 0 0 1 7.4 7.7a4.6 4.6 0 0 1 8.5-1.1 4.75 4.75 0 1 1 .6 9.4Z" />
      <circle cx="7" cy="19" r="1.1" fill="currentColor" stroke="none" />
      <circle cx="3.8" cy="21.2" r=".8" fill="currentColor" stroke="none" />
    </svg>
  );
}

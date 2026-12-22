import type * as React from "react";

/** A page with nothing on it yet: what belongs here, and the ways to start. */
export function EmptyState({ art, title, children, actions }: {
  art: React.ReactNode;
  title: string;
  children: React.ReactNode;
  actions?: React.ReactNode;
}) {
  return (
    <div className="empty-state">
      {art}
      <h2>{title}</h2>
      <p>{children}</p>
      {actions ? <div className="flex flex-wrap justify-center gap-2 pt-3">{actions}</div> : null}
    </div>
  );
}

/** A page in a browser window. */
export function SiteArt() {
  return (
    <svg viewBox="0 0 160 100" aria-hidden="true" className="empty-art">
      <rect x="14" y="8" width="132" height="84" rx="9" data-part="sheet" />
      <path d="M14 27h132" data-part="line" />
      <circle cx="25" cy="17.5" r="2.5" data-part="mark" /><circle cx="34" cy="17.5" r="2.5" data-part="mark" /><circle cx="43" cy="17.5" r="2.5" data-part="mark" />
      <rect x="56" y="13.5" width="62" height="8" rx="4" data-part="mark" />
      <rect x="27" y="39" width="50" height="7" rx="3.5" data-part="accent" />
      <rect x="27" y="53" width="42" height="4" rx="2" data-part="mark" /><rect x="27" y="62" width="46" height="4" rx="2" data-part="mark" /><rect x="27" y="71" width="30" height="4" rx="2" data-part="mark" />
      <rect x="90" y="39" width="43" height="40" rx="5" data-part="mark" />
    </svg>
  );
}

/** A written page, with the one before it behind. */
export function ArtifactArt() {
  return (
    <svg viewBox="0 0 160 100" aria-hidden="true" className="empty-art">
      <rect x="62" y="6" width="58" height="76" rx="7" data-part="sheet" opacity="0.55" />
      <rect x="42" y="14" width="62" height="80" rx="8" data-part="sheet" />
      <rect x="52" y="26" width="30" height="7" rx="3.5" data-part="accent" />
      <rect x="52" y="41" width="42" height="4" rx="2" data-part="mark" /><rect x="52" y="50" width="38" height="4" rx="2" data-part="mark" /><rect x="52" y="59" width="42" height="4" rx="2" data-part="mark" />
      <rect x="52" y="70" width="42" height="14" rx="4" data-part="mark" />
    </svg>
  );
}

/** Notes, the newest on top. */
export function MemoryArt() {
  return (
    <svg viewBox="0 0 160 100" aria-hidden="true" className="empty-art">
      <rect x="38" y="8" width="84" height="40" rx="8" data-part="sheet" opacity="0.45" />
      <rect x="28" y="19" width="104" height="44" rx="8" data-part="sheet" opacity="0.75" />
      <rect x="18" y="32" width="124" height="58" rx="9" data-part="sheet" />
      <circle cx="35" cy="50" r="5" data-part="accent" />
      <rect x="48" y="47" width="76" height="6" rx="3" data-part="mark" />
      <rect x="48" y="60" width="58" height="4" rx="2" data-part="mark" />
      <rect x="48" y="71" width="26" height="7" rx="3.5" data-part="mark" /><rect x="79" y="71" width="34" height="7" rx="3.5" data-part="mark" />
    </svg>
  );
}

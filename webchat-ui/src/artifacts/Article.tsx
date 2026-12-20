import {
  BookOpen, Braces, ChevronDown, CircleCheck, CodeXml, List, Moon, ScanText, Sun, X,
  type LucideIcon,
} from "lucide-react";
import type { ReactNode } from "react";

export interface ArticleData {
  title: string;
  kind: string;
  label: string;
  sections: { id: string; label: string; icon: LucideIcon; content: ReactNode }[];
}

function Paper() {
  return (
    <svg className="paper" aria-hidden="true" focusable="false">
      <defs>
        <filter id="grain" x="0" y="0" width="100%" height="100%" colorInterpolationFilters="sRGB">
          <feTurbulence type="fractalNoise" baseFrequency=".72" numOctaves="3" stitchTiles="stitch"/>
          <feColorMatrix type="saturate" values="0"/>
        </filter>
        <pattern id="paper" width="160" height="160" patternUnits="userSpaceOnUse">
          <rect width="160" height="160" filter="url(#grain)"/>
        </pattern>
      </defs>
      <rect width="100%" height="100%" fill="url(#paper)"/>
    </svg>
  );
}

// Inline SVG inherits the document namespace. Keep generated pages free of URL attributes.
function Icon({ glyph: Glyph, size = 17 }: { glyph: LucideIcon; size?: number }) {
  return <Glyph size={size} strokeWidth={1.75} xmlns={undefined} aria-hidden="true" />;
}

function Sidebar({ article }: { article: ArticleData }) {
  const { title, label, sections } = article;
  return (
    <aside>
      <header>
        <span className="brand">
          <Icon glyph={BookOpen} size={22} />
          Jarvis <span className="label">{label}</span>
        </span>
        <button hidden id="theme" aria-label="Dark theme" aria-pressed="false">
          <Icon glyph={Moon} /><Icon glyph={Sun} />
        </button>
        <button hidden id="menu" aria-expanded="false" aria-controls="sections" aria-haspopup="dialog">
          <Icon glyph={List} /> Sections
        </button>
      </header>
      <dialog id="sheet" aria-label="Sections">
        <button id="close" aria-label="Close sections"><Icon glyph={X} /></button>
      </dialog>
      <nav id="sections" aria-label="Sections">
        <strong>{title}</strong>
        <span className="label" id="index">Contents</span>
        <progress hidden aria-label="Section progress" />
        <ol>
          {sections.map(({ id, label, icon }) => (
            <li key={id}><a href={`#${id}`}><Icon glyph={icon} />{label}</a></li>
          ))}
        </ol>
      </nav>
    </aside>
  );
}

export function Callout({ children }: { children: ReactNode }) {
  return <div className="lead"><Icon glyph={CircleCheck} size={21} /><p>{children}</p></div>;
}

export function CodeBlock({ language, children }: { language: string; children: ReactNode }) {
  return (
    <figure className="snippet">
      <figcaption>
        <Icon glyph={language === "Python" ? CodeXml : Braces} />
        {language}
        <button hidden className="select-code"><Icon glyph={ScanText} />Select code</button>
      </figcaption>
      <pre aria-label={language}><code className={`language-${language.toLowerCase()}`}>{children}</code></pre>
    </figure>
  );
}

export function Phase({ title, state, children }: {
  title: string;
  state: "Complete" | "In progress" | "Planned";
  children: ReactNode;
}) {
  return (
    <li>
      <details open>
        <summary>
          <span>{title}</span>
          <span className="badge" data-state={state}>{state}</span>
          <Icon glyph={ChevronDown} />
        </summary>
        <ul className="tasks">{children}</ul>
      </details>
    </li>
  );
}

export function Article({ article }: { article: ArticleData }) {
  return (
    <>
      <Paper />
      <a className="skip" href="#content">Skip to content</a>
      <Sidebar article={article} />
      <main id="content" tabIndex={-1} data-kind={article.kind}>
        {article.sections.map(({ id, content }, index) => (
          <section key={id} tabIndex={-1} id={id} aria-labelledby={index === 0 ? "title" : undefined}>
            {index === 0 && <h1 id="title">{article.title}</h1>}
            {content}
          </section>
        ))}
        <footer>Jarvis / {article.kind} <a href="#top">Back to top</a></footer>
      </main>
    </>
  );
}

interface TableProps {
  name: string;
  columns: string[];
  rows: { heading: string; values: string[]; preferred?: boolean }[];
}

export function Comparison({ name, columns, rows }: TableProps) {
  return (
    <div className="scroll" tabIndex={0} role="region" aria-label={name}>
      <table aria-label={name}>
        <thead><tr>{columns.map(column => <th key={column} scope="col">{column}</th>)}</tr></thead>
        <tbody>
          {rows.map(({ heading, values, preferred }) => (
            <tr key={heading} className={preferred ? "preferred" : undefined}>
              <th scope="row">{heading}{preferred && <small>Recommended</small>}</th>
              {values.map((value, i) => <td key={columns[i + 1]} data-label={columns[i + 1]}>{value}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

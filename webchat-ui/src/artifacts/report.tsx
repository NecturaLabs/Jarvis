import { FileText, Lightbulb, Table2, BookMarked, ListChecks, CircleHelp } from "lucide-react";
import { Callout, CodeBlock, Comparison, type ArticleData } from "./Article";

export const report: ArticleData = {
  title: "Reading saved articles offline",
  kind: "Research report",
  label: "Report",
  sections: [
    {
      id: "overview",
      label: "Overview",
      icon: FileText,
      content: (
        <>
          <dl className="meta">
            <div><dt>Date</dt><dd>12 June 2026</dd></div>
            <div><dt>Scope</dt><dd>Text articles</dd></div>
            <div className="status"><dt>Confidence</dt><dd><span className="badge">Moderate</span></dd></div>
          </dl>
          <h2>Executive summary</h2>
          <Callout><strong>Keep a local copy.</strong> A saved link helps readers find an article again. Only a copy lets them finish it without a connection.</Callout>
          <p>This illustrative study compares three ways to save a reading list. The deciding test was whether a reader could reopen the full text after restarting offline.</p>
          <dl className="highlights">
            <div><dt>Text recovered</dt><dd>8 of 8</dd></div>
            <div><dt>Space saved</dt><dd>90%</dd></div>
            <div><dt>Missing diagrams</dt><dd>2 of 2</dd></div>
          </dl>
        </>
      ),
    },
    {
      id: "findings",
      label: "Key findings",
      icon: Lightbulb,
      content: (
        <>
          <h2>Key findings</h2>
          <ol>
            <li><strong>Links depend on the network.</strong> None of the eight bookmarks reopened after the browser cache was cleared.&nbsp;<a href="#log" aria-label="[1] Offline reopening log">[1]</a></li>
            <li><strong>Text copies were the smallest complete option.</strong> All eight retained the article body at roughly one tenth the size of full pages.&nbsp;<a href="#sizes" aria-label="[2] Storage inventory">[2]</a></li>
            <li><strong>Images change the result.</strong> Two articles needed diagrams to explain a step. Their text copies were readable but incomplete as instructions.&nbsp;<a href="#log" aria-label="[1] Offline reopening log">[1]</a></li>
          </ol>
        </>
      ),
    },
    {
      id: "evidence",
      label: "Evidence & comparison",
      icon: Table2,
      content: (
        <>
          <h2>Evidence &amp; comparison</h2>
          <p>Each row covers the same eight articles. Storage includes the saved content and its index.</p>
          <Comparison
            name="Results by format"
            columns={["Format", "Bodies offline", "Diagrams kept", "Total size"]}
            rows={[
              { heading: "Bookmark", values: ["0 of 8", "0 of 2", "4\u00a0KB"] },
              { heading: "Text copy", values: ["8 of 8", "0 of 2", "320\u00a0KB"], preferred: true },
              { heading: "Full page", values: ["8 of 8", "2 of 2", "3.2\u00a0MB"] },
            ]}
          />
        </>
      ),
    },
    {
      id: "methods",
      label: "Methods & sources",
      icon: BookMarked,
      content: (
        <>
          <h2>Methodology &amp; sources</h2>
          <p>Save each format in a fresh profile. Clear the browser cache, disconnect, restart and compare the first and last paragraphs and every diagram with the original.</p>
          <p>Compare both sizes in kilobytes to calculate the savings.</p>
          <CodeBlock language="Python">
              <span className="cmt"># Sizes in kilobytes</span>{"\n"}
              text, full = <span className="num">320</span>, <span className="num">3200</span>{"\n"}
              saved = <span className="num">1</span> - text / full{"\n"}
              <span className="fn">print</span>(<span className="str">f"&#123;saved:.0%&#125;"</span>)
          </CodeBlock>
          <ol>
            <li tabIndex={-1} id="log">Test team. <cite>Offline reopening log</cite>, 11 June 2026. Sample observations for eight articles across three formats.</li>
            <li tabIndex={-1} id="sizes">Test team. <cite>Storage inventory</cite>, 11 June 2026. Sample file totals before compression.</li>
          </ol>
        </>
      ),
    },
    {
      id: "recommendations",
      label: "Next steps",
      icon: ListChecks,
      content: (
        <>
          <h2>Next steps &amp; trade-offs</h2>
          <p>Save text by default and show the capture date beside the title. Keep the original link for updates. When an article contains diagrams, offer to include them and show the extra space required.</p>
          <p>Copies can become stale. Refresh only on request so a reader can finish the version they started.</p>
        </>
      ),
    },
    {
      id: "limits",
      label: "Open questions",
      icon: CircleHelp,
      content: (
        <>
          <h2>Open questions &amp; limitations</h2>
          <p>The sample excludes interactive articles and restricted pages. How often do readers need diagrams? Repeat the test with illustrated guides before setting a storage budget.</p>
        </>
      ),
    },
  ],
};

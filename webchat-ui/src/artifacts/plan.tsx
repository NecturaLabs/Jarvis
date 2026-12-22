import { Target, Layers, ListTree, Files, ShieldAlert, ClipboardCheck, CircleHelp } from "../lib/icons";
import { Callout, CodeBlock, Comparison, Phase, type ArticleData } from "./Article";

export const plan: ArticleData = {
  title: "An offline reading list",
  kind: "Implementation plan",
  label: "Plan",
  sections: [
    {
      id: "overview",
      label: "Objective & scope",
      icon: Target,
      content: (
        <>
          <dl className="meta">
            <div className="status"><dt>Status</dt><dd><span className="badge">In design</span></dd></div>
            <div><dt>Target</dt><dd>First release</dd></div>
            <div><dt>Owner</dt><dd>Reader team</dd></div>
          </dl>
          <h2>Objective &amp; scope</h2>
          <Callout><strong>Goal.</strong> Let readers save an article, close the app and reopen the complete text without a connection.</Callout>
          <p><strong>In scope.</strong> Save plain text, show when it was captured and remove a saved copy on request.</p>
          <p><strong>Non-goals.</strong> Image downloads, background refresh and sync between devices can wait until we know how readers use the list.</p>
        </>
      ),
    },
    {
      id: "design",
      label: "Architecture",
      icon: Layers,
      content: (
        <>
          <h2>Architecture &amp; design decisions</h2>
          <h3>Keep the index and text together</h3>
          <p>Write the title, source, capture time and plain text in one local transaction. Show “Saved” only after the write succeeds. A failed refresh leaves the previous copy intact.</p>
          <CodeBlock language="TypeScript">
              <span className="kw">type</span> <span className="type">SavedArticle</span> = &#123;{"\n"}
              {"  "}<span className="attr">title</span>: <span className="type">string</span>;{"\n"}
              {"  "}<span className="attr">source</span>: <span className="type">string</span>;{"\n"}
              {"  "}<span className="attr">capturedAtUTC</span>: <span className="type">string</span>;{"\n"}
              {"  "}<span className="attr">text</span>: <span className="type">string</span>;{"\n"}
              &#125;;
          </CodeBlock>
          <h3>Read locally first</h3>
          <p>Open the stored version immediately. A separate refresh action replaces it on success. Readers can always see the age of the copy.</p>
        </>
      ),
    },
    {
      id: "phases",
      label: "Execution phases",
      icon: ListTree,
      content: (
        <>
          <h2>Phased execution plan</h2>
          <ol>
            <Phase title="Define the record" state="Complete">
              <li><span>Done</span> Document required fields and the record key.</li>
              <li><span>Done</span> Prepare short, long and empty article fixtures.</li>
            </Phase>
            <Phase title="Build the save and read path" state="In progress">
              <li><span>Done</span> Read saved text after a restart.</li>
              <li><span>To do</span> Connect the save control and surface write failures.</li>
              <li><span>To do</span> Verify that removing a copy also removes its index entry.</li>
            </Phase>
            <Phase title="Release to a trial group" state="Planned">
              <li><span>To do</span> Pass the offline checks below on both phone and desktop.</li>
              <li><span>To do</span> Confirm that disabling new saves preserves existing copies.</li>
            </Phase>
          </ol>
        </>
      ),
    },
    {
      id: "files",
      label: "Deliverables",
      icon: Files,
      content: (
        <>
          <h2>Deliverables &amp; file map</h2>
          <ul>
            <li><code>reader/<wbr />store.ts</code> Save, list and remove records in one local database.</li>
            <li><code>reader/<wbr />library.ts</code> Render the reading list, capture time and recovery actions.</li>
            <li><code>tests/<wbr />offline.<wbr />spec.ts</code> Exercise restart, interrupted refresh and removal.</li>
          </ul>
        </>
      ),
    },
    {
      id: "risks",
      label: "Risks",
      icon: ShieldAlert,
      content: (
        <>
          <h2>Risks &amp; mitigations</h2>
          <Comparison
            name="Risks and mitigations"
            columns={["Risk", "Signal", "Mitigation"]}
            rows={[
              { heading: "Full storage", values: ["Write rejected", "Keep the last copy and offer to manage space."] },
              { heading: "Missing text", values: ["Empty article body", "Reject the save and explain which content can be saved."] },
              { heading: "Stale article", values: ["Source has changed", "Show the capture date and offer a manual refresh."] },
            ]}
          />
        </>
      ),
    },
    {
      id: "verification",
      label: "Verification",
      icon: ClipboardCheck,
      content: (
        <>
          <h2>Verification &amp; acceptance criteria</h2>
          <ol>
            <li>Save a long article. Restart offline and compare every paragraph to the fixture. Expect an exact match and zero network requests.</li>
            <li>Interrupt a refresh during the write. Reopen the article and verify that the original text and date still match.</li>
            <li>Remove a copy by keyboard. Restart and confirm the entry is absent and focus returns to the list.</li>
          </ol>
        </>
      ),
    },
    {
      id: "decisions",
      label: "Open decisions",
      icon: CircleHelp,
      content: (
        <>
          <h2>Open decisions</h2>
          <p><strong>How much storage should the list reserve?</strong> Before the trial, the reader team will measure the largest fixture on the smallest supported device and propose a limit.</p>
        </>
      ),
    },
  ],
};

Design for a specific reader and their next action. Respect the brief,
existing stack, typography, assets and interaction patterns. Preserve content, brand and
controls on repairs. For new content sites prefer semantic HTML, CSS, minimal JavaScript,
local assets and system fonts. Add a framework only when the workflow benefits. Separate
long stylesheets and scripts from markup.

Lead with concrete, believable content. Make the first screen distinctive through composition,
type and an original visual tied to the subject. Avoid generic initials, decorative gradients,
badge rows and grids of identical cards. Group related content with alignment, spacing and a
clear type scale. Keep text readable with strong contrast and short lines. For task apps keep
frequent actions predictable and cover loading, empty, error, retry and success states.

Start narrow. Use min-width:0 on grid and flex children, responsive media and
overflow-wrap:anywhere on long text like email. Fit touch and zoom. Keep content visible
without JavaScript. Never hide content to debug. Use native controls with accessible names,
logical Tab order and visible focus. Honor reduced motion.
Wire every control to a useful outcome. Omit placeholder links and unavailable downloads.
Use example.com for mock email. Never link to invented URLs. Keep fictional websites as
plain text or omit them. Verify every destination.
Check keyboard use, phone and desktop layouts, clipping and the main action in rendered_ui.
Include print styles for documents.

Keep headings visible after anchor jumps. Allow scroll-margin for sticky headers.
Use a non-sticky header on phones. Check atRiskAnchors.

For hosting, use serve_site with the index.html path first if available. Otherwise serve
public assets only, 404 on missing files. Bind Bun.serve to 127.0.0.1 with port: 0 and
read server.port. Honor an explicit port or report it busy. Stop only your own PID.
Check the URL. Share it without opening a browser unless asked. Report untested states.

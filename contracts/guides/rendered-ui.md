---
description: Test a rendered page, controls and keyboard behavior in an isolated preview.
requires: browser_preview, browser_act
---
# Rendered UI audit

Start from the request, before reading any success summary. Record each expected outcome and
working behavior to preserve. Open the built folder with browser_preview. Verify the correct
page loaded, including its assets. A static preview cannot test a live backend.

Use browser_act with fresh references. Set expect to the exact property you check.
Compare the visible labels and selected controls before and after each action. The list can
be partial. Use focus_inside to check whether focus is in the dialog and focus_selected
to check whether the focused control is selected. A stationary page only measures scroll
position. Check actual labels,
identities and counts, including empty results with a container present. Try both selection
orders, clear and reload. Check persistence and failure states. Try narrow and wide viewports,
wheel and keyboard scrolling separately. Check overflow, focus visibility and clipping. In a
dialog, test both Tab directions, Escape, Close and backdrop, focus return, background lock
and scrolling after close. Check the next Enter still works after a toggle.
- [[browser_screenshot]] Capture browser_screenshot for each layout. A capture alone proves no visual result.
  Inspect it only with vision available.

Keep failures visible through edits. Reopen directly served files after a change.
For compiled output, rebuild and repeat the failed case and preservation checks. Report missing
capabilities and stale results. Never share a preview address.
- [[site_manage]] Verify the final build before hosting. Keep intermediate captures private.

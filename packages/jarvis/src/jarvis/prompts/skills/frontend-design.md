---
description: Design a new website or app screen, or redesign an existing interface.
requires: read_file, write_file
---
# Frontend design

Decide who will use this page, what they need to learn or do first, and what will
tell them they succeeded. Read the content and inspect existing screens and assets
before choosing a layout. For a focused repair, preserve the brand, artwork, copy,
information, links and working interactions. Fix the defect in place.

For a task app, keep navigation and controls predictable. Make the next action,
current state and recovery path easy to find. For a story or cultural site, use
editorial rhythm, distinctive typography and existing art to express its subject.
Choose a visual direction that fits the subject. A schedule might lead with times
and titles. A gallery might give the artwork most of the space. Decide what carries
the identity and let the other elements support it. Use a repeated card grid only
when people need to compare peers. Skip decorative gradients and stock dashboard
sections that serve no purpose.

Make the reading order clear through scale, grouping and alignment. Choose legible
type with a small set of sizes, comfortable line spacing and a sensible measure.
Reuse spacing steps. Leave more space between groups than between a label and its
field. Reserve an accent color for emphasis. Check normal text at 4.5:1 contrast,
large text and meaningful control boundaries at 3:1. Pair color with a label or shape.

Start with real content. Let columns reflow at the point they stop fitting. Test long
titles, text zoom and a 320 CSS pixel width. Keep actions reachable without horizontal
page scrolling. Show useful loading, empty, error, retry, success and disabled states
where they apply. Expose selection to assistive technology. Use native controls,
clear labels, visible focus and a logical keyboard order. Keep focus within a modal
until close and return it to the opener. Preserve focus after a state change.

Keep ordinary sites framework-neutral. Apply the following only where they fit.

For React projects, start independent data loads together to avoid waterfalls.
Keep state with its closest shared owner and derive values during render. Measure
unnecessary renders before memoizing. Check bundle cost and defer large optional features.

For Apple targets or an explicitly Apple-inspired interface, keep the site's identity.
Use familiar platform navigation and Back behavior. Adapt sidebars and content to the
available width and safe areas. Use scalable typography and test Dynamic Type or text
zoom. Follow touch, pointer and keyboard conventions. Check VoiceOver names, reading
order and focus. Respect the system setting for reduced motion.

Use movement only to explain a change. Respect prefers-reduced-motion and provide a
way through every interaction without animation or hover.
- [[site_manage]] For detailed research reports or implementation plans, start from the
  shipped one-page sidebar starter template with
  `site_manage(action="template", template="report" | "plan")` so artifacts stay
  consistently designed without reinventing layout chrome.
- [[browser_preview,browser_act]] Use the rendered-ui guide to check the built page with
  browser_preview and browser_act. Compare the results to the original request.

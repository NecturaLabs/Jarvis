import { renderToStaticMarkup } from "react-dom/server";
import { Article } from "./Article";
import { plan } from "./plan";
import { report } from "./report";

const articles = { plan, report };

// Keep block boundaries readable for Jarvis without changing whitespace inside code.
export function renderArtifact(kind: keyof typeof articles, read: (name: string) => string) {
  const article = articles[kind];
  const title = renderToStaticMarkup(<title>{`${article.title} · ${article.kind}`}</title>);
  const body = renderToStaticMarkup(<Article article={article} />)
    .replace(/<(\/?(?:aside|header|main|nav|section|footer|ol|ul|dl|table|thead|tbody|figure|details))\b/g, "\n<$1")
    .replace(/<(h[1-6]|p|li|div|tr|pre|button)\b/g, "\n  <$1")
    .replace(/<section /g, "\n<section ")
    .trim();

  return `<!doctype html>
${read("editing.txt").trim()}
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="color-scheme" content="light dark">
<meta name="viewport" content="width=device-width, initial-scale=1">
${title}
<style>
${read("article.css")}${read(kind + ".css")}</style>
</head>
<body id="top">
${body}
<script>
${read("navigation.js")}</script>
</body>
</html>
`;
}

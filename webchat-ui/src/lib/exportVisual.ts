/** Export a live inline SVG element to a standalone SVG or PNG file with resolved theme colors. */

const SVG_STYLE_PROPS = [
  "fill",
  "stroke",
  "stroke-width",
  "stroke-dasharray",
  "stroke-linecap",
  "stroke-linejoin",
  "opacity",
  "font-family",
  "font-size",
  "font-weight",
  "text-anchor",
  "dominant-baseline",
] as const;

function inlineComputedStyles(source: Element, clone: Element) {
  const computed = window.getComputedStyle(source);
  const target = clone as SVGElement;
  for (const prop of SVG_STYLE_PROPS) {
    const val = computed.getPropertyValue(prop);
    if (val) target.style.setProperty(prop, val);
  }
  const srcChildren = source.children;
  const dstChildren = clone.children;
  const len = Math.min(srcChildren.length, dstChildren.length);
  for (let i = 0; i < len; i++) {
    inlineComputedStyles(srcChildren[i], dstChildren[i]);
  }
}

export function serializeThemedSvg(svg: SVGSVGElement): { markup: string; width: number; height: number } {
  const box = svg.viewBox.baseVal;
  const rect = svg.getBoundingClientRect();
  const width = Math.max(1, Math.round(box && box.width > 0 ? box.width : rect.width || 640));
  const height = Math.max(1, Math.round(box && box.height > 0 ? box.height : rect.height || 360));

  const clone = svg.cloneNode(true) as SVGSVGElement;
  clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
  clone.setAttribute("width", String(width));
  clone.setAttribute("height", String(height));
  if (!clone.getAttribute("viewBox")) {
    clone.setAttribute("viewBox", `0 0 ${width} ${height}`);
  }
  inlineComputedStyles(svg, clone);

  // Add explicit opaque background rect matching current surface so exported files are readable anywhere.
  const rootStyle = window.getComputedStyle(document.documentElement);
  const surface = rootStyle.getPropertyValue("--surface").trim() || "#151619";
  const bg = document.createElementNS("http://www.w3.org/2000/svg", "rect");
  bg.setAttribute("x", "0");
  bg.setAttribute("y", "0");
  bg.setAttribute("width", String(width));
  bg.setAttribute("height", String(height));
  bg.setAttribute("fill", surface);
  clone.insertBefore(bg, clone.firstChild);

  const markup = new XMLSerializer().serializeToString(clone);
  return { markup, width, height };
}

function triggerDownload(url: string, filename: string) {
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

export function slugFilename(raw: string, fallback: string, ext: string): string {
  const clean = String(raw || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 48);
  return `${clean || fallback}.${ext}`;
}

export function downloadSvgElement(svg: SVGSVGElement, title: string, fallback = "visual") {
  const { markup } = serializeThemedSvg(svg);
  const blob = new Blob([markup], { type: "image/svg+xml;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  triggerDownload(url, slugFilename(title, fallback, "svg"));
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function downloadSvgAsPng(svg: SVGSVGElement, title: string, fallback = "visual") {
  const { markup, width, height } = serializeThemedSvg(svg);
  const svgBlob = new Blob([markup], { type: "image/svg+xml;charset=utf-8" });
  const svgUrl = URL.createObjectURL(svgBlob);
  const img = new Image();
  img.onload = () => {
    try {
      const scale = 2;
      const canvas = document.createElement("canvas");
      canvas.width = width * scale;
      canvas.height = height * scale;
      const ctx = canvas.getContext("2d");
      if (ctx) {
        ctx.scale(scale, scale);
        ctx.drawImage(img, 0, 0, width, height);
        canvas.toBlob((pngBlob) => {
          if (!pngBlob) return;
          const pngUrl = URL.createObjectURL(pngBlob);
          triggerDownload(pngUrl, slugFilename(title, fallback, "png"));
          window.setTimeout(() => URL.revokeObjectURL(pngUrl), 1000);
        }, "image/png");
      }
    } finally {
      URL.revokeObjectURL(svgUrl);
    }
  };
  img.onerror = () => {
    URL.revokeObjectURL(svgUrl);
  };
  img.src = svgUrl;
}

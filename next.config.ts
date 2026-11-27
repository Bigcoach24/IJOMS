import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Static export: `next build` writes plain HTML/CSS/JS to `out/`, published to
  // Cloudflare Pages. The site has no server code: the audit form posts to
  // Web3Forms and the chat calls the Fly.io API, both from the browser.
  output: "export",
  // No image optimisation server under static export: next/image serves the
  // files from public/ as they are (pre-size them before adding).
  images: { unoptimized: true },
  // cacheComponents / partialPrefetching are NOT set: Next 16.4 refuses them
  // with `output: "export"` ("PPR cannot be enabled in export mode"). The site
  // is a single fully static page with no `use cache`, so nothing is lost.
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;

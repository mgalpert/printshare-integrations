/*
 * "Share to PrintShare" bookmarklet for MakerWorld and Printables model pages.
 *
 * It opens PrintShare's new-post page in a new tab, with the title and link of the page you have open
 * filled in. You share it from there, signed in as yourself. It holds no token and calls no API,
 * because it runs inside the model site's page, where that site's scripts could read all of it.
 * Get a version for your server, ready to paste as a bookmark's URL, with:
 *
 *   node infra/ingestors/make-bookmarklet.mjs https://prints.example.com
 */
(() => {
  const SERVER = "__PRINTSHARE_URL__";

  const meta = (name) => document.querySelector(`meta[property="${name}"], meta[name="${name}"]`)?.content?.trim() || "";

  // Page titles look like "Name - Free 3D Print Model - MakerWorld" or "Name by Creator | Download ... | Printables.com".
  const title = (meta("og:title") || document.title).split(" | ")[0].replace(/\s+-\s+(free\s+)?3d\s+print.*$|\s+-\s+makerworld.*$/i, "").trim().slice(0, 120);
  const url = /^https?:$/.test(location.protocol) ? location.origin + location.pathname : "";

  window.open(`${SERVER}/new?${new URLSearchParams({ type: "found", title, url })}`, "_blank", "noopener,noreferrer");
})();

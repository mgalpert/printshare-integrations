// Prints makerworld-bookmarklet.js as a javascript: URL that opens your PrintShare's new-post page.
import { readFileSync } from "node:fs";

const [server, token] = process.argv.slice(2);
if (!/^https?:\/\/[^\s"\\]+$/.test(server ?? "")) {
  console.error("Usage: node make-bookmarklet.mjs <https://your-printshare>");
  process.exit(1);
}
if (token) console.error("The bookmarklet no longer takes an ingest token, so yours was left out of it.");

const source = readFileSync(new URL("./makerworld-bookmarklet.js", import.meta.url), "utf8")
  .replace(/^\/\*[\s\S]*?\*\/\s*/, "")
  .replace("__PRINTSHARE_URL__", server.replace(/\/+$/, ""));
console.log(`javascript:${encodeURIComponent(source)}`);

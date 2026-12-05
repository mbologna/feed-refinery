// Run the JavaScript extractors on the benchmark's cached pages: extraction.py calls this.
// Writes javascript.json in the cache: each article's HTML and time per extractor.
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import Mercury from "@jocmp/mercury-parser";
import { Readability } from "@mozilla/readability";
import { JSDOM, VirtualConsole } from "jsdom";

const cache = process.argv[2];
const results = {};
const ms = (start) => Number(process.hrtime.bigint() - start) / 1e6;

for (const article of JSON.parse(readFileSync(join(cache, "corpus.json"), "utf8"))) {
  const html = readFileSync(join(cache, "pages", `${article.key}.html`), "utf8");
  results[article.key] = {};

  // Mercury, as Feedbin's extract service runs it, on the page it is given rather than one it fetches.
  let start = process.hrtime.bigint();
  let content = "";
  try {
    const parsed = await Mercury.parse(article.url, { html, fetchAllPages: false });
    content = (parsed && !parsed.error && parsed.content) || "";
  } catch {}
  results[article.key].mercury = { html: content, ms: ms(start) };

  // Mozilla Readability, Firefox's Reader View, on a jsdom document.
  start = process.hrtime.bigint();
  content = "";
  try {
    const dom = new JSDOM(html, { url: article.url, virtualConsole: new VirtualConsole() });
    content = new Readability(dom.window.document).parse()?.content || "";
  } catch {}
  results[article.key].readability = { html: content, ms: ms(start) };
}

writeFileSync(join(cache, "javascript.json"), JSON.stringify(results));

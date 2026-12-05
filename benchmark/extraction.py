"""Benchmark full_text's article extraction against other extractors.

From the repository root, with uv, Node.js and the network:

    uv run python benchmark/extraction.py [--cache DIR] [--per-feed N]

It takes articles from public feeds that carry each article in full, caches
their pages, runs every extractor on the same cached page and scores the text
each one keeps against the feed's own: the share of its words that are the
article's (precision), the share of the article's words it keeps (recall), and
F1, their harmonic mean. feed-refinery never reads the feed's text when it
extracts, so the feed is a fair answer key. Prints a Markdown table.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import statistics
import subprocess  # nosec B404 # runs uv and node with fixed arguments
import time
import urllib.request
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import feedparser

from feed_refinery.preview import parse_preview

HERE = Path(__file__).resolve().parent
# Public feeds whose items hold the whole article, on the article's own site.
FEEDS = [
    "https://jvns.ca/atom.xml",
    "https://blog.cloudflare.com/rss/",
    "https://krebsonsecurity.com/feed/",
    "https://www.schneier.com/feed/atom/",
    "https://pluralistic.net/feed/",
    "https://www.404media.co/rss/",
    "https://blog.rust-lang.org/feed.xml",
    "https://go.dev/blog/feed.atom",
    "https://martinfowler.com/feed.atom",
    "https://www.joelonsoftware.com/feed/",
    "https://lucumr.pocoo.org/feed.atom",
    "https://blog.codinghorror.com/rss/",
    "https://www.raspberrypi.com/news/feed/",
    "https://hacks.mozilla.org/feed/",
]
MIN_WORDS = 250  # a feed item shorter than this is a link post or a teaser, not the article
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Safari/605.1.15"
# The Python extractors, run with uv in an environment of their own: morss
# needs a Python before 3.15, and none of them is a dependency of the project.
PYTHON_EXTRACTORS = [
    "trafilatura==2.4.0",
    "readability-lxml==0.9",
    "lxml-html-clean==0.4.7",
    "morss==20230627.2039",
]
NAMES = {
    "feed-refinery": "feed-refinery",
    "readability": "Mozilla Readability",
    "readability-lxml": "readability-lxml",
    "morss": "morss",
    "trafilatura": "trafilatura",
    "mercury": "Mercury (`@jocmp/mercury-parser`)",
}
WORD = re.compile(r"\w+")
WORDPRESS_FOOTER = re.compile(r"The post .{0,300}? appeared first on .{0,120}?\.\s*$")


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=25) as response:  # nosec B310 # https URLs from FEEDS and their items
        return response.read()


def text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", markup)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def site(url: str) -> str:
    """The registered domain, near enough: blog.example.com and example.com are one site."""
    return ".".join(urlsplit(url).netloc.lower().split(".")[-2:])


def collect(cache: Path, per_feed: int) -> list[dict[str, str]]:
    """Up to per_feed articles from each feed, with the feed's text as the answer key; their pages go in cache."""
    (cache / "pages").mkdir(parents=True, exist_ok=True)
    corpus = []
    for feed_url in FEEDS:
        try:
            entries = feedparser.parse(fetch(feed_url)).entries
        except OSError as error:
            print(f"skipped {feed_url}: {error}")
            continue
        taken = 0
        for entry in entries:
            if taken == per_feed:
                break
            link = entry.get("link") or ""
            answer = text((entry.get("content") or [{}])[0].get("value") or "")
            if len(answer.split()) < MIN_WORDS or site(link) != site(feed_url):
                continue
            key = hashlib.sha1(link.encode(), usedforsecurity=False).hexdigest()[:12]
            page = cache / "pages" / f"{key}.html"
            if not page.exists():
                try:
                    page.write_bytes(fetch(link))
                except OSError as error:
                    print(f"skipped {link}: {error}")
                    continue
            corpus.append({"key": key, "url": link, "site": urlsplit(feed_url).netloc, "answer": answer})
            taken += 1
    (cache / "corpus.json").write_text(json.dumps(corpus))
    return corpus


def run_feed_refinery(corpus: list[dict[str, str]], cache: Path) -> dict[str, dict[str, dict[str, object]]]:
    results = {}
    for article in corpus:
        page = (cache / "pages" / f"{article['key']}.html").read_bytes().decode("utf-8", "replace")
        start = time.perf_counter()
        content = parse_preview(page, article["url"], full_text=True).content or ""
        results[article["key"]] = {"feed-refinery": {"html": content, "ms": (time.perf_counter() - start) * 1000}}
    return results


def run_others(cache: Path) -> dict[str, dict[str, dict[str, object]]]:
    """The Python and JavaScript extractors' results, each run as a process of its own."""
    python = ["uv", "run", "--isolated", "--no-project", "--python", "3.13"]
    python += [arg for package in PYTHON_EXTRACTORS for arg in ("--with", package)]
    subprocess.run([*python, "python", "-I", str(HERE / "extract_python.py"), str(cache)], check=True)  # nosec B603
    subprocess.run(["npm", "ci", "--silent", "--prefix", str(HERE)], check=True)  # nosec B603 B607
    subprocess.run(["node", str(HERE / "extract.mjs"), str(cache)], check=True)  # nosec B603 B607
    results: dict[str, dict[str, dict[str, object]]] = {}
    for name in ("python.json", "javascript.json"):
        for key, by_extractor in json.loads((cache / name).read_text()).items():
            results.setdefault(key, {}).update(by_extractor)
    return results


def scores(answer: str, extracted: str) -> tuple[float, float, float]:
    """Precision, recall and F1 of the words extracted against the article's, counting repeats."""
    expected = Counter(w.lower() for w in WORD.findall(WORDPRESS_FOOTER.sub("", answer)))
    found = Counter(w.lower() for w in WORD.findall(text(extracted)))
    if not found:
        return 0.0, 0.0, 0.0
    common = sum((expected & found).values())
    precision, recall = common / sum(found.values()), common / sum(expected.values())
    return precision, recall, 2 * precision * recall / (precision + recall) if common else 0.0


def report(corpus: list[dict[str, str]], results: dict[str, dict[str, dict[str, object]]]) -> str:
    rows = []
    for name, label in NAMES.items():
        measured = []
        for article in corpus:
            result = results[article["key"]][name]
            extracted, ms = str(result["html"]), float(str(result["ms"]))
            measured.append((*scores(article["answer"], extracted), not text(extracted), ms))
        rows.append(
            (
                statistics.mean(m[2] for m in measured),
                f"| {label} | {statistics.mean(m[2] for m in measured):.3f} "
                f"| {statistics.mean(m[0] for m in measured):.3f} | {statistics.mean(m[1] for m in measured):.3f} "
                f"| {sum(m[3] for m in measured)} | {statistics.median(m[4] for m in measured):.1f} ms |",
            )
        )
    sites = len({a["site"] for a in corpus})
    lines = [
        f"{len(corpus)} articles from {sites} sites.",
        "",
        "| Extractor | F1 | Precision | Recall | Empty | Median time |",
        "|---|---|---|---|---|---|",
    ]
    return "\n".join(lines + [row for _, row in sorted(rows, key=lambda r: -r[0])])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cache", type=Path, default=Path(".benchmark"), help="where pages and results go")
    parser.add_argument("--per-feed", type=int, default=4, help="articles taken from each feed")
    args = parser.parse_args()
    corpus = collect(args.cache, args.per_feed)
    results = run_feed_refinery(corpus, args.cache)
    for key, by_extractor in run_others(args.cache).items():
        results[key].update(by_extractor)
    print(report(corpus, results))


if __name__ == "__main__":
    main()

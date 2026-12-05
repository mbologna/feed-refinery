"""Run the Python extractors on the benchmark's cached pages: extraction.py calls this in an environment of its own.

Writes python.json in the cache: each article's HTML and time per extractor.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
import time
import warnings
from collections.abc import Callable
from pathlib import Path

import trafilatura
from readability import Document

warnings.filterwarnings("ignore")
logging.disable(logging.CRITICAL)


def load_morss() -> Callable[..., object]:
    """morss's article extractor. Its package doesn't import on Python 3.13 (it imports cgi, since removed), but the
    extractor module has no such import, so it loads alone."""
    spec = importlib.util.find_spec("morss")
    assert spec and spec.submodule_search_locations  # nosec B101 # installed by extraction.py
    path = Path(next(iter(spec.submodule_search_locations))) / "readabilite.py"
    module_spec = importlib.util.spec_from_file_location("readabilite", path)
    assert module_spec and module_spec.loader  # nosec B101
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module.get_article  # type: ignore[no-any-return]


def main() -> None:
    cache = Path(sys.argv[1])
    get_article = load_morss()
    # Each one takes the page as text and as bytes, and its URL.
    extractors: dict[str, Callable[[str, bytes, str], object]] = {
        "trafilatura": lambda page, raw, url: trafilatura.extract(
            page, url=url, output_format="html", include_links=True, include_images=True
        ),
        "readability-lxml": lambda page, raw, url: Document(page).summary(html_partial=True),
        "morss": lambda page, raw, url: get_article(raw, url=url),
    }
    results: dict[str, dict[str, dict[str, object]]] = {}
    for article in json.loads((cache / "corpus.json").read_text()):
        raw = (cache / "pages" / f"{article['key']}.html").read_bytes()
        page = raw.decode("utf-8", "replace")
        results[article["key"]] = {}
        for name, extract in extractors.items():
            start = time.perf_counter()
            try:
                content = extract(page, raw, article["url"]) or ""
            except Exception:  # an extractor that fails on a page extracts nothing from it
                content = ""
            if isinstance(content, bytes):
                content = content.decode("utf-8", "replace")
            results[article["key"]][name] = {"html": str(content), "ms": (time.perf_counter() - start) * 1000}
    (cache / "python.json").write_text(json.dumps(results))


if __name__ == "__main__":
    main()

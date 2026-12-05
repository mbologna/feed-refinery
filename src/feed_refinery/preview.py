"""Link previews: the image, description and site name a page declares in its <head>, or its opening paragraphs; and,
for full_text feeds, the article itself."""

from __future__ import annotations

import json
import re
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from html import escape, unescape
from html.parser import HTMLParser
from urllib.parse import urlsplit

from . import USER_AGENT
from .text import EXCERPT_LIMIT, PARAGRAPH, excerpt, pixels, squash, web_url

MAX_BYTES = 512 * 1024  # the <head> comes first; no need for the whole page
FULL_MAX_BYTES = 4 * 1024 * 1024  # but the article may end further on
HTML_TYPES = {"text/html", "application/xhtml+xml"}
IMAGE_KEYS = ("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src")
DESCRIPTION_KEYS = ("og:description", "twitter:description", "description")


@dataclass(frozen=True)
class Preview:
    image: str | None = None
    description: str | None = None
    site_name: str | None = None
    # From the page's JSON-LD isAccessibleForFree: True when it says false
    # anywhere, False when it says true, None when it says nothing.
    paywalled: bool | None = None
    # In the article's paragraphs, for its reading time. None when they weren't
    # counted: a preview fetched before counting began, or one with nothing fetched.
    words: int | None = None
    # The article's HTML, for a full_text feed: "" when the page has none, None
    # when it wasn't asked for.
    content: str | None = None


PARAGRAPH_MIN = 80  # the first paragraph kept: shorter ones are bylines, captions and the like
LATER_MIN = 30  # the next ones: shorter ones are "Advertisement" and the like
IMAGE_MIN = 200  # pixels: an <img> declared narrower or shorter is an icon, not the article's picture
SKIPPED = {"script", "style", "noscript", "nav", "header", "footer", "aside", "form", "figcaption"}
CONTENT = {"article", "main"}
JSON_LD = "application/ld+json"
# What full_text keeps of the article: these tags, with no attributes but a
# link's href and an image's src, and the text inside the blocks. Buttons and
# icons inside the article are its sharing and follow widgets.
ARTICLE_BLOCKS = {"p", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote", "pre"}
ARTICLE_INLINE = {"a", "strong", "b", "em", "i", "code"}
CHROME = {"button", "svg"}
# Tags that keep loose text going: the article's text outside any block, which
# some pages split into paragraphs with <br><br> alone.
LOOSE_INLINE = ARTICLE_INLINE | {"span", "u", "s", "sub", "sup", "small", "mark", "abbr", "cite", "q", "time", "font"}
VOID = {"br", "img", "wbr"}  # neither begin nor end it: <br /> reaches the parser as a start and an end tag
# Elements with no end tag: they hold no others.
NO_END = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
Position = tuple[int, int]  # a start tag's line and column in the page
EMPTY = re.compile(rf"<({'|'.join(sorted(ARTICLE_BLOCKS | ARTICLE_INLINE))})(?: [^>]*)?>\s*</\1>")
SPACES = re.compile(r"\s+")
TAG = re.compile(r"<[^>]*>")
MARKER = re.compile(r"^[ \t]*(?:[*•-]|\d+[.)])[ \t]+", re.M)  # a list item's bullet or number in articleBody
ANCHOR = 40  # characters but spaces: a block this long found in articleBody is the article's, not a word that happens to be there


class _PageParser(HTMLParser):
    """Collects <meta property|name=... content=...> up to the end of <head>, and the opening paragraphs.

    The paragraphs are the page's opening: those inside the first <article>
    or <main> that has any, else those anywhere, outside navigation, headers,
    footers, captions and scripts, from the first of at least PARAGRAPH_MIN
    characters, up to EXCERPT_LIMIT characters in all. A later <article> or
    <main> is the page's related links, teasers or comments, not the article,
    and so is the rest of a <main> around the <article> that holds them.
    The first <img> inside <article> or <main> stands in for a missing og:image.
    Text inside them but outside any block is a paragraph too when a
    <br><br> comes right before or after it: pages that write their paragraphs
    that way have no <p>. Without one it's a byline, a caption or a bio.

    With full_text it also copies that <article> or <main>, the one whose
    paragraphs make the excerpt, as HTML made of ARTICLE_BLOCKS and
    ARTICLE_INLINE only. The element at article_at, when given, stands for
    one: parse_preview picks it on a page that has none.
    """

    def __init__(self, base_url: str = "", full_text: bool = False, article_at: Position | None = None) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.full_text = full_text
        self.article_at = article_at
        self.stack: list[tuple[str, Position]] = []  # the open elements, outermost first
        # Each element's share of the paragraphs' text: all of what its own <p>s
        # hold, half of what its children's do.
        self.scores: dict[Position, float] = {}
        self.owners: tuple[Position, ...] = ()  # the open <p>'s parent and grandparent
        self.blocks: list[str] = []  # the article's top-level blocks, as HTML
        self.block: list[str] = []  # the open block's HTML so far
        self.open_tags: list[str] = []  # the tags open in it
        self.chrome = 0  # depth inside CHROME elements
        self.meta: dict[str, str] = {}
        self.in_head = True
        self.skip = 0  # depth inside SKIPPED elements
        self.content = 0  # depth inside CONTENT elements
        self.content_opened: list[int] = []  # how many content_paragraphs there were as each open one began
        self.buffer: list[str] | None = None  # the open <p>'s text, or the loose text's
        self.loose = False  # in loose text, which ends at a <br><br> or a tag outside LOOSE_INLINE
        self.loose_after_pair = False  # the loose text began right after a <br><br>
        self.brs = 0  # <br>s in a row, with nothing but whitespace between them
        self.block_depth = 0  # depth inside ARTICLE_BLOCKS elements other than <p>: no loose text there
        self.paragraphs: list[str] = []
        self.content_paragraphs: list[str] = []  # those inside CONTENT elements
        self.words = 0  # in every paragraph
        self.content_words = 0  # in those inside CONTENT elements
        self.content_done = False  # the CONTENT element with the paragraphs has closed: later ones aren't the article
        self.content_image: str | None = None  # the first <img> inside CONTENT elements, as written
        self.json_ld: list[str] = []  # the text of each <script type="application/ld+json">
        self.ld_buffer: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br":
            self.brs += 1
            if self.loose and self.brs == 2:
                self._end_loose(paired=True)
        elif tag in LOOSE_INLINE:
            self._start_loose()
        elif tag not in VOID:
            if self.loose:
                self._end_loose(paired=False)
            self.brs = 0
        if tag in ARTICLE_BLOCKS and tag != "p":
            self.block_depth += 1
        if tag == "body":
            self.in_head = False
        elif tag == "meta" and self.in_head:
            a = {k.lower(): v for k, v in attrs if v is not None}
            key = (a.get("property") or a.get("name") or "").strip().lower()
            content = (a.get("content") or "").strip()
            if key and content:
                self.meta.setdefault(key, content)
        if tag == "script" and any(k == "type" and (v or "").strip().lower() == JSON_LD for k, v in attrs):
            self.ld_buffer = []
        position = self.getpos()
        if tag not in NO_END:
            if tag == "p" and self.stack and self.stack[-1][0] == "p":  # an unclosed <p> ends where the next begins
                self.stack.pop()
            if tag == "p":
                self.owners = () if self.skip else tuple(p for _, p in reversed(self.stack[-2:]))
            self.stack.append((tag, position))
        if tag in SKIPPED:
            self.skip += 1
        elif tag in CONTENT or position == self.article_at:
            if tag == "main":  # never inside navigation: what's still open is a <nav> the page didn't close
                self.skip = 0
            self.content += 1
            self.content_opened.append(len(self.content_paragraphs))
        elif tag == "p":
            self._close_paragraph()  # an unclosed <p> ends where the next begins
            if not self.skip:
                self.buffer = []
        elif tag == "br" and self.buffer is not None:
            self.buffer.append(" ")
        elif tag == "img" and self.content and not self.skip and self.content_image is None:
            self.content_image = _image(attrs)
        if self.full_text:
            self._copy_start(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if self.loose and tag not in LOOSE_INLINE | VOID:
            self._end_loose(paired=False)
        if tag in ARTICLE_BLOCKS and tag != "p":
            self.block_depth = max(0, self.block_depth - 1)
        is_content = tag in CONTENT or self.article_at in self._pop(tag)
        if self.full_text:
            self._copy_end(tag, is_content)
        if tag == "script" and self.ld_buffer is not None:
            self.json_ld.append("".join(self.ld_buffer))
            self.ld_buffer = None
        if tag == "head":
            self.in_head = False
        elif tag in SKIPPED:
            self.skip = max(0, self.skip - 1)
        elif is_content:
            self._close_paragraph()
            self.content = max(0, self.content - 1)
            opened = self.content_opened.pop() if self.content_opened else 0
            # The innermost one holding every paragraph is the article: the rest
            # of a <main> around an <article> is its most-read list and the like.
            if self.content_paragraphs and not opened:
                self.content_done = True
            elif not self.content and not self.content_paragraphs:
                # Only short text, a card or a byline: the article is further on.
                self.content_words = 0
                self.blocks = []
            if not self.content:
                self.block_depth = 0  # unclosed <li>s and the like don't outlast the element
        elif tag == "p":
            self._close_paragraph()

    def handle_data(self, data: str) -> None:
        if self.ld_buffer is not None:
            self.ld_buffer.append(data)
        if data.strip():
            self._start_loose()
            self.brs = 0
        if self.buffer is not None and not self.skip:
            self.buffer.append(data)
        if self.full_text and self.open_tags and self._copying:
            self.block.append(escape(data if "pre" in self.open_tags else SPACES.sub(" ", data), quote=False))

    @property
    def _copying(self) -> bool:
        """Whether the parser is inside the article, outside the elements it leaves out."""
        return bool(self.content) and not self.content_done and not self.skip and not self.chrome

    def _start_loose(self) -> None:
        """Begin loose text, if the parser is in the article and outside any block."""
        if self.loose or self.buffer is not None or self.block_depth or not self.content or self.content_done:
            return
        if self.skip or self.chrome:
            return
        self.loose, self.loose_after_pair, self.brs = True, self.brs >= 2, 0
        self.buffer = []
        if self.full_text:
            self._open("p")

    def _end_loose(self, paired: bool) -> None:
        """End loose text: a paragraph when a <br><br> is right before or after it, else left out."""
        self.loose = False
        keep = paired or self.loose_after_pair
        if keep:
            self._close_paragraph()
        else:
            self.buffer = None
        if not self.open_tags:
            return
        if keep:
            while self.block and (self.block[-1] == "<br>" or not self.block[-1].strip()):
                self.block.pop()
            if len(self.block) > 1:  # escaped text never starts with "<": trim it, not tags
                first, last = 1, len(self.block) - 1
                if not self.block[first].startswith("<"):
                    self.block[first] = self.block[first].lstrip()
                if not self.block[last].startswith("<"):
                    self.block[last] = self.block[last].rstrip()
            self._close_to(None)
        else:  # its text is left out, as outside any block, but not its images
            self.blocks += [f"<p>{piece}</p>" for piece in self.block if piece.startswith("<img ")]
            self.block, self.open_tags = [], []

    def _copy_start(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in CHROME:
            self.chrome += 1
        if not self._copying:
            return
        if tag in ARTICLE_BLOCKS:
            if "p" in self.open_tags:  # a block ends an unclosed <p>, as in a browser
                self._close_to("p")
            self._open(tag)
        elif tag in ARTICLE_INLINE and self.open_tags:  # text outside the blocks is left out
            if tag != "a":
                self._open(tag)
            elif href := web_url(dict(attrs).get("href"), self.base_url):
                self._open("a", f' href="{escape(href)}"')
        elif tag == "br" and self.open_tags:
            self.block.append("<br>")
        elif tag == "img" and (src := web_url(_image(attrs), self.base_url)):
            img = f'<img src="{escape(src)}" alt="">'
            if self.open_tags:
                self.block.append(img)
            else:
                self.blocks.append(f"<p>{img}</p>")

    def _pop(self, tag: str) -> list[Position]:
        """Close the innermost open tag and the elements left open inside it, as a browser does; the positions of
        those it closed, none when no such tag is open."""
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                closed = [p for _, p in self.stack[i:]]
                del self.stack[i:]
                return closed
        return []

    def _copy_end(self, tag: str, is_content: bool) -> None:
        if tag in CHROME:
            self.chrome = max(0, self.chrome - 1)
        if is_content:
            self._close_to(None)
        elif tag in self.open_tags:
            self._close_to(tag)

    def _open(self, tag: str, attrs: str = "") -> None:
        self.block.append(f"<{tag}{attrs}>")
        self.open_tags.append(tag)

    def _close_to(self, tag: str | None) -> None:
        """Close the open tags up to the innermost tag, or all of them when tag is None."""
        while self.open_tags:
            last = self.open_tags.pop()
            self.block.append(f"</{last}>")
            if not self.open_tags:
                self.blocks.append("".join(self.block))
                self.block = []
            if last == tag:
                return

    def article_html(self) -> str:
        """The article's blocks, without empty elements and repeats; "" when the page has no <article> or <main> with
        paragraphs.

        A page's JSON-LD articleBody is the article's text alone: when there is
        one, the article runs from the first to the last block of at least
        ANCHOR characters whose text it holds, with the blocks it holds next to
        them, and keeps the blocks in between whose text it holds, and the
        images. That leaves out the standfirst, disclosures, related stories
        and ads around the article.

        The article ends with its last block of text: images after it are the
        author's photo in a bio box, a promo or a loader.
        """
        if not self.content_paragraphs:
            return ""
        blocks = []
        for block in self.blocks:
            html, previous = block, None
            while html != previous:  # removing an empty element may empty its parent
                html, previous = EMPTY.sub("", html), html
            # Pages repeat an image or a line for wide and narrow screens, one of them hidden.
            if html and html not in blocks:
                blocks.append(html)
        if body := "".join(_text(MARKER.sub("", b)) for b in _find(self.json_ld, "articleBody") if isinstance(b, str)):
            texts = [_text(TAG.sub("", b)) for b in blocks]
            found = [bool(t) and t in body for t in texts]
            anchors = [i for i, t in enumerate(texts) if found[i] and len(t) >= ANCHOR]
            if anchors:
                first, last = anchors[0], anchors[-1]
                # A short opening or closing line next to them ("See you next week!") is the article's too.
                while first > 0 and found[first - 1]:
                    first -= 1
                while last < len(blocks) - 1 and found[last + 1]:
                    last += 1
                blocks = [blocks[i] for i in range(first, last + 1) if found[i] or not texts[i]]
        while blocks and not TAG.sub("", blocks[-1]).strip():
            blocks.pop()
        return "".join(blocks)

    def _close_paragraph(self) -> None:
        if self.buffer is None:
            return
        text = squash("".join(self.buffer))
        self.buffer = None
        for share, owner in zip((1, 0.5), self.owners, strict=False):
            self.scores[owner] = self.scores.get(owner, 0) + share * len(text)
        self.owners = ()
        words = len(text.split())
        self.words += words
        _keep(self.paragraphs, text)
        if self.content and not self.content_done:
            self.content_words += words
            _keep(self.content_paragraphs, text)

    def close(self) -> None:
        super().close()
        if self.loose:
            self._end_loose(paired=False)
        self._close_paragraph()
        self._close_to(None)


def _image(attrs: list[tuple[str, str | None]]) -> str | None:
    """An <img>'s source, as written; None for one declared smaller than IMAGE_MIN, an icon."""
    a = {k: v for k, v in attrs if v is not None}
    sizes = [s for s in (pixels(a.get("width")), pixels(a.get("height"))) if s is not None]
    # Lazy-loading pages put a placeholder in src and the image in data-src.
    src = next((s for s in (a.get("src"), a.get("data-src")) if s and not s.startswith("data:")), None)
    return src if src and all(s >= IMAGE_MIN for s in sizes) else None


def _keep(paragraphs: list[str], text: str) -> None:
    if len(text) >= (LATER_MIN if paragraphs else PARAGRAPH_MIN) and sum(map(len, paragraphs)) < EXCERPT_LIMIT:
        paragraphs.append(text)


def _values(data: object, name: str) -> Iterator[object]:
    """Every value of the key name in a JSON-LD document, at any depth (@graph, hasPart, …)."""
    if isinstance(data, dict):
        for key, value in data.items():
            if key == name:
                yield value
            else:
                yield from _values(value, name)
    elif isinstance(data, list):
        for value in data:
            yield from _values(value, name)


def _find(blocks: list[str], name: str) -> Iterator[object]:
    """Every value of the key name in JSON-LD blocks. A block that isn't JSON is skipped."""
    for block in blocks:
        try:
            data = json.loads(block)
        except ValueError:
            continue
        yield from _values(data, name)


def paywalled(blocks: list[str]) -> bool | None:
    """Whether JSON-LD blocks mark the page as paywalled; None when none says."""
    flags: list[bool] = []
    for value in _find(blocks, "isAccessibleForFree"):
        if isinstance(value, bool):
            flags.append(value)
        elif isinstance(value, str) and value.strip().lower() in ("true", "false"):
            flags.append(value.strip().lower() == "true")
    if not flags:
        return None
    return not all(flags)


def _text(text: str) -> str:
    """Text without its entities and whitespace, to compare an article's blocks with its articleBody: pages leave
    entities (&nbsp;) in articleBody, and drop or add spaces around their markup ("<em>Title</em>for")."""
    return "".join(unescape(text).split())


def _first(meta: dict[str, str], keys: tuple[str, ...]) -> str | None:
    return next((meta[k] for k in keys if k in meta), None)


def _parse(html: str, base_url: str, full_text: bool, article_at: Position | None = None) -> _PageParser:
    parser = _PageParser(base_url, full_text, article_at)
    parser.feed(html)
    parser.close()
    return parser


def parse_preview(html: str, base_url: str, full_text: bool = False) -> Preview:
    parser = _parse(html, base_url, full_text)
    if full_text and not parser.content_paragraphs and parser.scores:
        # No <article> or <main> holds the article: the element whose paragraphs hold the most text stands for one.
        parser = _parse(html, base_url, full_text, max(parser.scores, key=parser.scores.__getitem__))
    meta = parser.meta

    # The first image that resolves to a web URL: skip data: and javascript: ones.
    declared = [meta[k] for k in IMAGE_KEYS if k in meta] + [parser.content_image or ""]
    image = next((u for u in (web_url(u, base_url) for u in declared) if u), None)
    # The article's opening when it says more than the page's own summary.
    opening = PARAGRAPH.join(parser.content_paragraphs or parser.paragraphs)
    summary = _first(meta, DESCRIPTION_KEYS) or ""
    description = opening if len(opening) > len(summary) else summary
    site_name = meta.get("og:site_name")
    return Preview(
        image=image,
        description=excerpt(description) if description else None,
        site_name=excerpt(site_name, 80) if site_name else None,
        paywalled=paywalled(parser.json_ld),
        words=parser.content_words if parser.content_paragraphs else parser.words,
        content=parser.article_html() if full_text else None,
    )


def fetch_preview(url: str, timeout: float = 10, full_text: bool = False) -> Preview:
    """The page's preview, with its article when full_text. A response that isn't HTML (a PDF, an image) has none.

    Raises on network and HTTP errors, so the caller can retry on a later run.
    """
    # A story's link comes from whoever submitted it: never open file: or
    # another local scheme, which would publish the runner's files.
    nothing = Preview(content="" if full_text else None)
    if urlsplit(url).scheme not in ("http", "https"):
        return nothing
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
            "Accept-Language": "en",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310 # http(s) only, checked above
        if r.headers.get_content_type() not in HTML_TYPES:
            return nothing
        body = r.read(FULL_MAX_BYTES if full_text else MAX_BYTES)
        charset = r.headers.get_content_charset() or "utf-8"
        final_url = r.geturl()
    try:
        html = body.decode(charset, errors="replace")
    except LookupError:  # a charset Python doesn't know
        html = body.decode("utf-8", errors="replace")
    return parse_preview(html, final_url, full_text)

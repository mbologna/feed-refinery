"""Which entries you saved, and which you read without saving, from Feedly: what classify.py learns from.

Feedly keeps an entry's read state for about 30 days, and opening a saved
entry elsewhere may unsave it, so the build keeps its own ledger, labels.json
in Workers KV next to state.json. Unlike the state it can't be rebuilt: an
entry Feedly no longer remembers is gone from it.

The ledger holds every entry Feedly lists, from any feed, keyed by its
canonical link, so an item of this site's feeds and its Feedly entry meet.
Saved wins: an entry once saved stays a positive, though it shows unsaved and
read later. It holds no token: Feedly's origin for a feed of this site carries
the token in its query, which is dropped.
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .feed import STAR, domain
from .feedly import READ, SAVED, Entry, Feedly, FeedlyError
from .rss import canonical_link

VERSION = 1
REFRESH = 2 * 3600  # how often the build asks Feedly
OVERLAP = 86400  # a refresh reads back this far past the newest action it has, for late syncs
PAGES = 4  # pages per stream and refresh: 1,000 entries, about two weeks of reading
BACKFILL_PAGES = 40  # the first refresh reads what Feedly still remembers
MAX_EXAMPLES = 20000  # the newest ones; about a year of reading


@dataclass
class Example:
    title: str
    source: str | None  # the feed: its file for a feed of this site, else its URL
    domain: str | None  # the article's
    saved: bool
    at: int  # Unix time it was saved or read


@dataclass
class Ledger:
    examples: dict[str, Example] = field(default_factory=dict)  # canonical link -> example
    user: str | None = None  # Feedly's user id, asked once
    saved_until: int = 0  # the newest save seen, Unix time
    read_until: int = 0  # the newest read seen
    checked: int = 0  # when Feedly was last asked, answer or not
    last_ok: int | None = None  # when it last answered
    error: str | None = None  # "auth" when it rejected the token, "unreachable" on any other failure

    @property
    def positives(self) -> int:
        return sum(1 for e in self.examples.values() if e.saved)

    @property
    def negatives(self) -> int:
        return len(self.examples) - self.positives

    def to_json(self) -> bytes:
        data = {
            "version": VERSION,
            "user": self.user,
            "saved_until": self.saved_until,
            "read_until": self.read_until,
            "checked": self.checked,
            "last_ok": self.last_ok,
            "error": self.error,
            "examples": {key: asdict(e) for key, e in self.examples.items()},
        }
        return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    @classmethod
    def from_json(cls, raw: bytes) -> Ledger:
        """Raises ValueError on anything that isn't a ledger of this version."""
        try:
            data = json.loads(raw)
            if data.get("version") != VERSION:
                raise ValueError(f"labels version {data.get('version')!r}, expected {VERSION}")
            return cls(
                examples={key: Example(**e) for key, e in data["examples"].items()},
                user=data["user"],
                saved_until=int(data["saved_until"]),
                read_until=int(data["read_until"]),
                checked=int(data["checked"]),
                last_ok=None if data["last_ok"] is None else int(data["last_ok"]),
                error=data["error"],
            )
        except (AttributeError, KeyError, TypeError) as e:
            raise ValueError(f"malformed labels: {e!r}") from e


def load(source: str) -> Ledger:
    """The ledger at a path; empty when source is empty, missing or unreadable."""
    if not source:
        return Ledger()
    try:
        return Ledger.from_json(Path(source).read_bytes())
    except FileNotFoundError:
        return Ledger()
    except (OSError, ValueError) as e:
        print(f"previous labels {source}: {e}; starting empty", file=sys.stderr)
        return Ledger()


def source_name(origin: str | None, page_url: str) -> str | None:
    """A feed of this site by its file, as the [[feed]] and [[rss]] tables name it; any other by its URL."""
    if origin and origin.startswith(page_url):
        return origin.removeprefix(page_url)
    return origin


def add(ledger: Ledger, found: Entry, saved: bool, page_url: str) -> bool:
    """Record an entry; returns whether the ledger changed. Saved wins over read."""
    if not found.link:
        return False
    key = canonical_link(found.link)
    known = ledger.examples.get(key)
    if known is not None and (known.saved or not saved):
        return False
    title = found.title.removeprefix(STAR)  # a star this site's feed added isn't part of the title
    ledger.examples[key] = Example(title, source_name(found.origin, page_url), domain(found.link), saved, found.at)
    return True


def refresh(ledger: Ledger, client: Feedly, page_url: str, now: int) -> int:
    """Ask Feedly for what was saved and read since the last refresh, at most every REFRESH.

    Returns how many entries were added or turned positive. A failure is
    recorded in ledger.error and the ledger keeps what it had.
    """
    if now - ledger.checked < REFRESH:
        return 0
    ledger.checked = now
    pages = PAGES if ledger.examples else BACKFILL_PAGES
    changed = 0
    try:
        ledger.user = ledger.user or client.user_id()
        # Reads first: an entry saved later turns positive with the saves.
        newest = ledger.read_until
        for found in client.tag(ledger.user, READ, ledger.read_until - OVERLAP if ledger.read_until else 0, pages):
            changed += add(ledger, found, found.saved, page_url)
            newest = max(newest, found.at)
        ledger.read_until = newest
        newest = ledger.saved_until
        for found in client.tag(ledger.user, SAVED, ledger.saved_until - OVERLAP if ledger.saved_until else 0, pages):
            changed += add(ledger, found, True, page_url)
            newest = max(newest, found.at)
        ledger.saved_until = newest
    except FeedlyError as e:
        ledger.error = "auth" if e.auth else "unreachable"
        return changed
    ledger.last_ok, ledger.error = now, None
    if len(ledger.examples) > MAX_EXAMPLES:
        newest_first = sorted(ledger.examples.items(), key=lambda ke: ke[1].at, reverse=True)
        ledger.examples = dict(newest_first[:MAX_EXAMPLES])
    return changed

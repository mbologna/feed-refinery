"""Feedly's Cloud API, read only: the entries you saved and the ones you read, which labels.py learns from.

Errors say what failed, never the token or an entry: the build's log is public.
"""

from __future__ import annotations

import html
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass

from . import USER_AGENT

API = "https://cloud.feedly.com/v3"
PAGE = 250  # the most entries streams/contents returns at once
TIMEOUT = 30
SAVED, READ = "global.saved", "global.read"


class FeedlyError(RuntimeError):
    def __init__(self, message: str, auth: bool = False):
        super().__init__(message)
        self.auth = auth  # the token was rejected: it expired or was revoked


@dataclass(frozen=True)
class Entry:
    """One entry of a tag stream, newest action first."""

    title: str
    link: str | None
    origin: str | None  # the feed's URL, without its query: a feed of this site carries its token there
    saved: bool  # still saved when read
    at: int  # Unix time of the action that put it in the stream: when it was saved or read


def _origin(stream_id: str | None) -> str | None:
    if not stream_id or not stream_id.startswith("feed/"):
        return None
    return stream_id.removeprefix("feed/").split("?", 1)[0]


def _link(data: dict) -> str | None:
    for alternate in data.get("alternate") or []:
        if str(alternate.get("href", "")).startswith(("http://", "https://")):
            return str(alternate["href"])
    for key in ("canonicalUrl", "originId"):
        value = data.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    return None


def entry(data: dict) -> Entry:
    tags = data.get("tags") or []
    return Entry(
        title=html.unescape(str(data.get("title") or "")).strip(),
        link=_link(data),
        origin=_origin((data.get("origin") or {}).get("streamId")),
        saved=any(str(t.get("id", "")).endswith("/tag/" + SAVED) for t in tags),
        at=int(data.get("actionTimestamp") or data.get("crawled") or 0) // 1000,
    )


@dataclass
class Feedly:
    token: str

    def _get(self, path: str, query: dict | None = None) -> dict:
        url = API + path + ("?" + urllib.parse.urlencode(query) if query else "")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}", "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:  # nosec B310 # a fixed https host
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise FeedlyError("Feedly rejected the token", auth=True) from None
            raise FeedlyError(f"Feedly: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise FeedlyError(f"Feedly unreachable: {type(e).__name__}") from None
        except ValueError:
            raise FeedlyError("Feedly: unreadable answer") from None

    def user_id(self) -> str:
        user = self._get("/profile").get("id")
        if not isinstance(user, str) or not user:
            raise FeedlyError("Feedly: no user id in the profile")
        return user

    def tag(self, user: str, tag: str, since: int, pages: int) -> Iterator[Entry]:
        """The tag stream's entries, newest action first, down to since (Unix time) or for at most pages pages."""
        stream = f"user/{user}/tag/{tag}"
        continuation = None
        for _ in range(pages):
            query = {"streamId": stream, "count": PAGE, "ranked": "newest"}
            if continuation:
                query["continuation"] = continuation
            data = self._get("/streams/contents", query)
            for item in data.get("items") or []:
                found = entry(item)
                if found.at < since:
                    return
                yield found
            continuation = data.get("continuation")
            if not continuation:
                return

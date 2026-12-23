import json
import urllib.error

import pytest
from conftest import FakeResponse

from feed_refinery.feedly import API, Entry, Feedly, FeedlyError, entry

STREAM = API + "/streams/contents?streamId=user%2Fu1%2Ftag%2Fglobal.read&count=250&ranked=newest"


def raw(n: int, at: int, saved: bool = False, **extra) -> dict:
    """A Feedly entry as streams/contents lists it."""
    tags = [{"id": "user/u1/tag/global.read"}] + ([{"id": "user/u1/tag/global.saved"}] if saved else [])
    return {
        "title": f"Story &quot;{n}&quot;",
        "alternate": [{"href": f"https://example.com/{n}", "type": "text/html"}],
        "origin": {"streamId": f"feed/https://feeds.example/a.xml?token=secret{n}"},
        "tags": tags,
        "actionTimestamp": at * 1000,
        **extra,
    }


def test_an_entry_keeps_what_the_ledger_needs_and_drops_the_feeds_query():
    found = entry(raw(1, 100, saved=True))
    assert found == Entry('Story "1"', "https://example.com/1", "https://feeds.example/a.xml", True, 100)
    assert "secret" not in repr(found)


def test_an_entry_falls_back_to_other_links_and_times():
    assert entry({"canonicalUrl": "https://example.com/c", "crawled": 5000}).link == "https://example.com/c"
    assert (
        entry({"originId": "https://example.com/o", "alternate": [{"href": "tag:x"}]}).link == "https://example.com/o"
    )
    bare = entry({"originId": "guid-1", "origin": {"streamId": "user/u1/category/x"}})
    assert (bare.title, bare.link, bare.origin, bare.saved, bare.at) == ("", None, None, False, 0)


def test_a_tag_stream_pages_down_to_since(web):
    web.json(STREAM, {"items": [raw(1, 300), raw(2, 200)], "continuation": "c2"})
    web.json(STREAM + "&continuation=c2", {"items": [raw(3, 150), raw(4, 90), raw(5, 80)], "continuation": "c3"})
    found = list(Feedly("tok").tag("u1", "global.read", 100, pages=5))
    assert [e.at for e in found] == [300, 200, 150]
    assert web.sent[0].get_header("Authorization") == "Bearer tok"
    assert len(web.requests) == 2


def test_a_tag_stream_stops_at_its_end_or_after_pages(web):
    web.json(STREAM, {"items": [raw(1, 300)], "continuation": "c2"})
    web.json(STREAM + "&continuation=c2", {"items": [raw(2, 200)]})
    assert len(list(Feedly("tok").tag("u1", "global.read", 0, pages=5))) == 2
    assert len(list(Feedly("tok").tag("u1", "global.read", 0, pages=1))) == 1


def test_the_user_id_comes_from_the_profile(web):
    web.json(API + "/profile", {"id": "u1"})
    assert Feedly("tok").user_id() == "u1"
    web.json(API + "/profile", {"email": "x"})
    with pytest.raises(FeedlyError, match="no user id"):
        Feedly("tok").user_id()


@pytest.mark.parametrize(
    ("failure", "message", "auth"),
    [
        (401, "Feedly rejected the token", True),
        (500, "Feedly: HTTP 500", False),
        (urllib.error.URLError("dns"), "Feedly unreachable: URLError", False),
        (b"not json", "Feedly: unreadable answer", False),
    ],
)
def test_errors_say_what_failed_never_the_token(web, failure, message, auth):
    url = API + "/profile"
    if isinstance(failure, int):
        web.status(url, failure)
    elif isinstance(failure, bytes):
        web.routes[url] = lambda: FakeResponse(failure, "application/json", url)
    else:
        web.error(url, failure)
    with pytest.raises(FeedlyError) as raised:
        Feedly("secret-token").user_id()
    assert str(raised.value) == message
    assert raised.value.auth is auth
    assert "secret-token" not in json.dumps(str(raised.value))

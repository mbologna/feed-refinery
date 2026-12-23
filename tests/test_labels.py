from dataclasses import replace

import pytest

from feed_refinery import labels
from feed_refinery.feedly import Entry, FeedlyError
from feed_refinery.labels import REFRESH, Example, Ledger, add, load, refresh, source_name

PAGE = "https://feeds.example/"
NOW = 1_800_000_000


def found(n: int, at: int, saved: bool = False, title: str = "", origin: str | None = PAGE + "a.xml") -> Entry:
    return Entry(title or f"Story {n}", f"https://Example.com/{n}/?utm_source=x", origin, saved, at)


class FakeFeedly:
    """Answers tag streams from lists of entries, newest first, as Feedly does."""

    def __init__(self, read=(), saved=(), error: FeedlyError | None = None):
        self.streams = {"global.read": list(read), "global.saved": list(saved)}
        self.error = error
        self.asked: list[tuple[str, int, int]] = []
        self.profiles = 0

    def user_id(self):
        self.profiles += 1
        if self.error:
            raise self.error
        return "u1"

    def tag(self, user, tag, since, pages):
        self.asked.append((tag, since, pages))
        for e in self.streams[tag]:
            if e.at < since:
                return
            yield e


def test_entries_are_keyed_by_canonical_link_and_saved_wins():
    ledger = Ledger()
    assert add(ledger, found(1, 10), False, PAGE)
    assert add(ledger, found(1, 20), True, PAGE)  # saved later: turns positive
    assert not add(ledger, found(1, 30), False, PAGE)  # read again, unsaved: stays positive
    assert not add(ledger, found(1, 40), True, PAGE)
    assert ledger.examples == {"https://example.com/1": Example("Story 1", "a.xml", "example.com", True, 20)}
    assert not add(ledger, replace(found(2, 10), link=None), True, PAGE)


def test_a_star_this_site_added_is_not_part_of_the_title():
    ledger = Ledger()
    add(ledger, found(1, 10, title="★ Story"), False, PAGE)
    assert ledger.examples["https://example.com/1"].title == "Story"


def test_feeds_of_this_site_go_by_file_others_by_url():
    assert source_name(PAGE + "top.xml", PAGE) == "top.xml"
    assert source_name("https://blog.example/feed", PAGE) == "https://blog.example/feed"
    assert source_name(None, PAGE) is None


def test_the_first_refresh_backfills_then_later_ones_read_since_the_last():
    client = FakeFeedly(
        read=[found(2, NOW - 50), found(1, NOW - 100, saved=True)], saved=[found(3, NOW - 10, saved=True)]
    )
    ledger = Ledger()
    assert refresh(ledger, client, PAGE, NOW) == 3
    assert (ledger.positives, ledger.negatives, ledger.user) == (2, 1, "u1")
    assert (ledger.read_until, ledger.saved_until, ledger.last_ok, ledger.error) == (NOW - 50, NOW - 10, NOW, None)
    assert client.asked == [("global.read", 0, labels.BACKFILL_PAGES), ("global.saved", 0, labels.BACKFILL_PAGES)]

    assert refresh(ledger, client, PAGE, NOW + REFRESH - 1) == 0  # too soon: Feedly isn't asked
    assert len(client.asked) == 2

    client.streams["global.saved"].insert(0, found(2, NOW + 100, saved=True))
    assert refresh(ledger, client, PAGE, NOW + REFRESH) == 1
    assert ledger.examples["https://example.com/2"].saved
    since_read, since_saved = NOW - 50 - labels.OVERLAP, NOW - 10 - labels.OVERLAP
    assert client.asked[2:] == [("global.read", since_read, labels.PAGES), ("global.saved", since_saved, labels.PAGES)]
    assert client.profiles == 1  # the user id is kept


@pytest.mark.parametrize(("auth", "error"), [(True, "auth"), (False, "unreachable")])
def test_a_failed_refresh_keeps_the_ledger_and_says_why(auth, error):
    ledger = Ledger(examples={"k": Example("t", None, None, True, 1)}, last_ok=NOW - REFRESH)
    assert refresh(ledger, FakeFeedly(error=FeedlyError("no", auth=auth)), PAGE, NOW) == 0
    assert (ledger.error, ledger.last_ok, ledger.checked, len(ledger.examples)) == (error, NOW - REFRESH, NOW, 1)


def test_the_ledger_keeps_the_newest_examples(monkeypatch):
    monkeypatch.setattr(labels, "MAX_EXAMPLES", 2)
    ledger = Ledger()
    refresh(ledger, FakeFeedly(read=[found(n, NOW - n) for n in (1, 2, 3)]), PAGE, NOW)
    assert sorted(ledger.examples) == ["https://example.com/1", "https://example.com/2"]


def test_the_ledger_round_trips_and_holds_no_token(tmp_path):
    ledger = Ledger(user="u1", saved_until=5, read_until=6, checked=7, last_ok=7)
    add(ledger, found(1, 10, origin=PAGE + "a.xml"), True, PAGE)
    raw = ledger.to_json()
    assert Ledger.from_json(raw) == ledger
    path = tmp_path / "labels.json"
    path.write_bytes(raw)
    assert load(str(path)) == ledger
    assert b"token" not in raw


def test_a_missing_empty_or_unreadable_ledger_starts_empty(tmp_path, capsys):
    assert load("") == Ledger()
    assert load(str(tmp_path / "none.json")) == Ledger()
    assert capsys.readouterr().err == ""
    for bad in (b"not json", b'{"version": 99}', b'{"version": 1}'):
        (tmp_path / "bad.json").write_bytes(bad)
        assert load(str(tmp_path / "bad.json")) == Ledger()
    assert "previous labels" in capsys.readouterr().err

import datetime as dt
import json
import xml.etree.ElementTree as ET
from email.utils import format_datetime
from pathlib import Path

import pytest
from conftest import FakeResponse, hit

from feed_refinery import cli
from feed_refinery.kv import Published
from feed_refinery.source import API, FIREBASE

PAGE = "https://site.example/"
CONFIG = """
[[feed]]
file = "frontpage.xml"
title = "Front"
tags = "front_page"

[[feed]]
file = "best.xml"
title = "Best"
tags = "story"
min_points = 100
"""
OG = '<head><meta property="og:image" content="/i.png"><meta property="og:description" content="Desc {n}"></head>'


def setup(tmp_path, web, now):
    config = tmp_path / "feeds.toml"
    config.write_text(CONFIG)
    t = int(now.timestamp())
    web.json(API + "search?", {"hits": [hit(1, points=150, created=t - 600), hit(2, points=20, created=t - 300)]})
    web.json(
        API + "search_by_date?", {"hits": [hit(1, points=150, created=t - 600), hit(3, points=300, created=t - 900)]}
    )
    for n in (1, 2):
        web.html(f"https://example.com/{n}", OG.format(n=n))
    web.status("https://example.com/3", 403)
    web.json(FIREBASE + "item/1.json", {"kids": [11]})
    web.json(FIREBASE + "item/11.json", {"by": "alice", "text": "First! <i>really</i>"})
    web.json(FIREBASE + "item/", {"kids": []})  # the other stories: no comments yet
    return config


def build(config, out, *extra):
    return cli.main(["build", "--config", str(config), "--output-dir", str(out), "--page-url", PAGE, *extra])


def guids(path):
    return [i.findtext("guid").rsplit("=", 1)[1] for i in ET.parse(path).getroot().iter("item")]


def test_build_writes_every_feed_and_reuses_the_state(tmp_path, web, capsys):
    now = dt.datetime.now(dt.UTC)
    config = setup(tmp_path, web, now)
    out = tmp_path / "public"

    assert build(config, out, "--previous-state", "") == 0
    assert sorted(p.name for p in out.iterdir()) == [
        "best.xml",
        "favicon.svg",
        "frontpage.xml",
        "health.json",
        "icon.png",
        "index.html",
        "state.json",
    ]
    assert guids(out / "frontpage.xml") == ["2", "1"]
    assert guids(out / "best.xml") == ["1", "3"]
    front = (out / "frontpage.xml").read_text()
    assert (out / "icon.png").read_bytes().startswith(b"\x89PNG")
    health = json.loads((out / "health.json").read_text())
    assert abs(health["built"] - now.timestamp()) < 60
    assert health["feeds"]["best.xml"] == {
        "items": 2,
        "images": 1,
        "excerpts": 1,
        "ok": True,
        "last_ok": health["built"],
    }
    assert health["digests"] == {}
    assert "https://example.com/i.png" in front
    assert "Desc 1" in front
    log = capsys.readouterr().out
    assert "previews: fetched 2 new, 1 failed" in log
    assert "https://example.com/3: HTTPError: HTTP Error 403" in log
    assert "best.xml: 2 items, 1 with an image, 1 with an excerpt" in log
    assert "top comments: looked up 3, 0 failed" in log
    assert "💬 &lt;b&gt;alice&lt;/b&gt;: First! really" in front
    # One request per distinct query, one per page.
    assert sum(r.startswith(API) for r in web.requests) == 2

    # The next run in the same directory reads the state the last one left
    # there: nothing is fetched again, and the 403 is not retried.
    web.requests.clear()
    assert build(config, out) == 0
    assert not [r for r in web.requests if not r.startswith(API)]
    log = capsys.readouterr().out
    assert "previous state" not in log
    assert "previews: fetched 0 new, 0 failed" in log
    assert "top comments: looked up 0, 0 failed" in log  # checked less than COMMENT_INTERVAL ago
    state = json.loads((out / "state.json").read_bytes())
    assert set(state["stories"]) == {"1", "2", "3"}


def test_a_failed_hn_query_keeps_the_feeds_stories_and_the_build_goes_on(tmp_path, web, capsys):
    now = dt.datetime.now(dt.UTC)
    config = setup(tmp_path, web, now)
    config.write_text(CONFIG + '[[rss]]\nfile = "news.xml"\ntitle = "News"\nsource = "https://n.example/feed"\n')
    web.feed("https://n.example/feed", rss_doc("https://n.example/1"))
    web.html("https://n.example/1", OG.format(n=1))
    out = tmp_path / "public"
    assert build(config, out, "--previous-state", "") == 0
    answered = json.loads((out / "health.json").read_text())["built"]
    capsys.readouterr()

    # Algolia down: the HN feeds keep what they held, the RSS feed refreshes.
    web.error(API + "search?", TimeoutError("slow"))
    web.error(API + "search_by_date?", TimeoutError("slow"))
    web.feed("https://n.example/feed", rss_doc("https://n.example/1", "https://n.example/2"))
    web.html("https://n.example/2", OG.format(n=2))
    assert build(config, out) == 0
    assert guids(out / "frontpage.xml") == ["2", "1"]
    assert guids(out / "best.xml") == ["1", "3"]
    health = json.loads((out / "health.json").read_text())
    # Still ok: a feed is stale only once its query has failed for MAX_AGE.
    assert [health["feeds"][f]["ok"] for f in ("frontpage.xml", "best.xml")] == [True, True]
    assert health["feeds"]["best.xml"]["last_ok"] == answered
    assert health["rss"]["news.xml"]["items"] == 2
    log = capsys.readouterr().out
    assert "::warning::best.xml: TimeoutError: slow; the feed keeps its stories" in log
    assert "::warning::counts: TimeoutError: slow" in log

    state = json.loads((out / "state.json").read_text())
    state["feeds_ok"] = dict.fromkeys(state["feeds_ok"], answered - cli.MAX_AGE - 60)
    (out / "state.json").write_text(json.dumps(state))
    assert build(config, out, "--quiet") == 0
    assert capsys.readouterr().out.startswith("built 2 HN feeds, 0 digests, 1 RSS feed: 6 items, 2 stale\n")


def test_failed_ranking_and_digest_queries_leave_them_for_the_next_run(tmp_path, web, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text(
        '[[feed]]\nfile = "top.xml"\ntitle = "Top"\ntags = "story"\nranked = true\n'
        '[[digest]]\nfile = "digest.xml"\ntitle = "Daily"\ndays = 2\n'
    )
    web.error(FIREBASE + "topstories.json", TimeoutError("slow"))
    web.error(API + "search?", TimeoutError("slow"))
    out = tmp_path / "out"
    assert build(config, out, "--previous-state", "") == 0
    assert guids(out / "top.xml") == []
    health = json.loads((out / "health.json").read_text())
    assert health["feeds"]["top.xml"]["ok"] is False and health["digests"]["digest.xml"] == {"days": 0}
    log = capsys.readouterr().out
    assert "::warning::top.xml: TimeoutError: slow" in log
    assert "::warning::digest.xml: " in log and "published" not in log


def test_build_rejects_a_bad_config(tmp_path, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text("[[feed]]\nfile = 'x.xml'\n")
    assert build(config, tmp_path / "out") == 2
    assert "feed #1: missing title, tags" in capsys.readouterr().err


def feed_doc(built):
    return f"<rss><channel><lastBuildDate>{format_datetime(built)}</lastBuildDate></channel></rss>".encode()


def check(config, *extra):
    return cli.main(["check", "--config", str(config), "--page-url", PAGE, *extra])


def test_check_passes_on_fresh_feeds(tmp_path, web, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text(CONFIG)
    built = dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)
    for name in ("frontpage.xml", "best.xml"):
        web.routes[PAGE + name] = lambda: FakeResponse(feed_doc(built), "application/rss+xml")
    assert check(config) == 0
    assert "1.0 hours ago (limit 3)" in capsys.readouterr().out


def test_check_fails_on_a_stale_or_missing_feed(tmp_path, web, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text(CONFIG)
    stale = dt.datetime.now(dt.UTC) - dt.timedelta(hours=5)
    web.routes[PAGE + "frontpage.xml"] = lambda: FakeResponse(feed_doc(stale), "application/rss+xml")
    web.status(PAGE + "best.xml", 404)
    assert check(config, "--max-age-hours", "4.5") == 1
    err = capsys.readouterr().err
    assert "5.0 hours ago (limit 4.5)" in err
    assert "best.xml: HTTP Error 404" in err


RANKED_CONFIG = """
[[feed]]
file = "top.xml"
title = "Top"
tags = "story"
min_points = 150
ranked = true
max_items = 2
"""


def test_ranked_feed_keeps_ranked_stories_in_rank_order(tmp_path, web):
    config = tmp_path / "feeds.toml"
    config.write_text(RANKED_CONFIG)
    now = int(dt.datetime.now(dt.UTC).timestamp())
    web.json(FIREBASE + "topstories.json", [30, 10, 20, 40])
    # Algolia answers the id query with the ranked stories that have 150+
    # points, in its own order. 40 is ranked last and falls off max_items.
    web.json(
        API + "search?",
        {
            "hits": [
                hit(10, points=200, created=now - 3 * 86400),
                hit(30, points=160, created=now - 600),
                hit(40, points=999, created=now - 60),
            ]
        },
    )
    for n in (10, 30, 40):
        web.html(f"https://example.com/{n}", "<head></head>")
    assert build(config, tmp_path / "out", "--previous-state", "") == 0
    # 10 is three days old but still ranked: it stays, as with the bot.
    assert guids(tmp_path / "out" / "top.xml") == ["30", "10"]
    (query,) = [r for r in web.requests if r.startswith(API)]
    assert "story_30" in query and "story_40" in query and "points%3E%3D150" in query


def test_digest_publishes_due_days_once(tmp_path, web, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text('[[digest]]\nfile = "digest.xml"\ntitle = "Daily"\ntop = 1\ndays = 2\n')
    web.json(API + "search?", {"hits": [hit(5, points=10), hit(6, points=90)]})
    web.html("https://example.com/6", OG.format(n=6))
    out = tmp_path / "out"
    assert build(config, out, "--previous-state", "") == 0
    items = ET.parse(out / "digest.xml").getroot().findall("channel/item")
    assert 1 <= len(items) <= 2  # yesterday only once past 06:00 UTC
    assert all("Desc 6" in i.findtext("description") for i in items)
    day_queries = [r for r in web.requests if r.startswith(API)]
    assert len(day_queries) == len(items)
    assert "digest.xml: published" in capsys.readouterr().out

    web.requests.clear()
    again = tmp_path / "again"
    assert build(config, again, "--previous-state", str(out / "state.json")) == 0
    assert not [r for r in web.requests if r.startswith(API)]  # frozen: never asked again
    assert "previews: fetched 0 new" in capsys.readouterr().out
    assert "digest.xml" in (again / "index.html").read_text()


PAYWALLED = '<script type="application/ld+json">{"isAccessibleForFree": false}</script>'
WALLED_CONFIG = """
[[feed]]
file = "walled.xml"
title = "Free only"
tags = "story"
exclude_paywalled = true

[[feed]]
file = "open.xml"
title = "Everything"
tags = "story"

[[digest]]
file = "digest.xml"
title = "Daily"
top = 3
days = 2
exclude_paywalled = true
"""


def test_hn_feeds_and_digests_can_hide_paywalled_stories(tmp_path, web):
    config = tmp_path / "feeds.toml"
    config.write_text(WALLED_CONFIG)
    t = int(dt.datetime.now(dt.UTC).timestamp())
    hits = {"hits": [hit(1, created=t - 60), hit(2, created=t - 60), hit(3, created=t - 60)]}
    web.json(API + "search?", hits)
    web.json(API + "search_by_date?", hits)
    web.html("https://example.com/1", OG.format(n=1))
    web.html("https://example.com/2", PAYWALLED)
    web.status("https://example.com/3", 503)  # not read yet: held back until it is, or fails for good
    web.json(FIREBASE + "item/", {"kids": []})
    out = tmp_path / "out"
    assert build(config, out, "--previous-state", "") == 0
    assert guids(out / "walled.xml") == ["1"]
    assert sorted(guids(out / "open.xml")) == ["1", "2", "3"]
    days = [d.findtext("description") for d in ET.parse(out / "digest.xml").getroot().findall("channel/item")]
    assert days and all("Story 1" in d and "Story 2" not in d and "Story 3" not in d for d in days)


def test_stories_no_longer_listed_get_fresh_counts(tmp_path, web, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text('[[feed]]\nfile = "f.xml"\ntitle = "F"\ntags = "front_page"\n')
    now = int(dt.datetime.now(dt.UTC).timestamp())
    web.json(API + "search?tags=front_page", {"hits": [hit(1, points=10, created=now), hit(2, created=now)]})
    for n in (1, 2):
        web.html(f"https://example.com/{n}", "<head></head>")
    web.json(FIREBASE + "item/", {"kids": []})
    out = tmp_path / "out"
    assert build(config, out, "--previous-state", "") == 0

    # Story 1 drops off the front page; the id query reports its new count.
    web.json(API + "search?tags=front_page", {"hits": [hit(2, created=now)]})
    web.json(API + "search?tags=story%2C%28story_1%29", {"hits": [hit(1, points=321, created=now)]})
    assert build(config, tmp_path / "next", "--previous-state", str(out / "state.json")) == 0
    assert "321 points" in (tmp_path / "next" / "f.xml").read_text()
    assert "counts: refreshed 1 stories no longer listed" in capsys.readouterr().out


def test_a_low_image_rate_warns(tmp_path, web, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text('[[feed]]\nfile = "f.xml"\ntitle = "F"\ntags = "front_page"\n')
    web.json(API + "search?", {"hits": [hit(n) for n in range(1, 11)]})
    web.html("https://example.com/", "<head></head>")  # no page has an image
    web.json(FIREBASE + "item/", {"kids": []})
    assert build(config, tmp_path / "out", "--previous-state", "") == 0
    assert "::warning::f.xml: only 0 of 10 items have an image" in capsys.readouterr().out


FIXTURES = Path(__file__).parent / "fixtures"
NEWS_SAMPLE_FEED = "https://www.newssite.example/feed"
ATOM_FEED = "https://blog.example.org/feed.atom"
RSS_CONFIG = """
[[rss]]
file = "newssite.xml"
title = "News Site: articles"
source = "https://www.newssite.example/feed"
exclude_categories = ["peanuts", "foto del giorno", "celebrity"]
exclude_links = ['^https://www\\.newssite\\.example/(episodes|newsletter)/']
exclude_titles = ['(?i)^le prime pagine']

[[rss]]
file = "mixed.xml"
title = "Mixed"
sources = ["https://www.newssite.example/feed", "https://blog.example.org/feed.atom"]
include_categories = ["Mondo", "releases", "Cultura"]
"""
TOPICS = "https://www.newssite.example/topics/da-leggere-per-provare-a-capire-lex-ilva-di-taranto/"
# Items with an image but no text in the source's description.
NO_TEXT = [
    "https://www.newssite.example/2026/11/23/morto-senzatetto-tenda-sapienza-roma/",
    "https://www.newssite.example/flashes/poster-artificial/",
]


def items_of(path):
    return ET.parse(path).getroot().findall("channel/item")


def test_build_rss_feeds_end_to_end(tmp_path, web, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text(RSS_CONFIG)
    web.feed(NEWS_SAMPLE_FEED, (FIXTURES / "newssite.xml").read_bytes(), {"ETag": '"v1"'})
    web.feed(ATOM_FEED, (FIXTURES / "atom.xml").read_bytes(), content_type="application/atom+xml")
    web.html(
        TOPICS, '<head><meta property="og:image" content="/ilva.jpg"><meta name="description" content="Ilva"></head>'
    )
    for url in NO_TEXT:
        web.html(url, '<head><meta property="og:image" content="/og.jpg"><meta name="description" content="OG"></head>')
    # The other items' descriptions are teasers: their pages are read too, and say no more.
    web.html("https://www.newssite.example/", "<p>Nothing longer here.</p>")
    web.html("https://blog.example.org/", "<p>Nothing longer here.</p>")
    out = tmp_path / "public"
    now = dt.datetime(2026, 11, 23, 21, 30, tzinfo=dt.UTC)

    cli.build(config, out, PAGE, "", now)
    log = capsys.readouterr().out
    assert "newssite.xml: https://www.newssite.example/feed: 12 items, 7 pass the filters" in log
    assert "mixed.xml: https://blog.example.org/feed.atom: 3 items, 1 pass the filters" in log
    # One request per source, though two feeds share News Site; one per item that lacks an image or has only a
    # teaser, which is every item here, though two feeds share some.
    assert web.requests.count(NEWS_SAMPLE_FEED) == 1
    pages = sorted(r for r in web.requests if r not in (NEWS_SAMPLE_FEED, ATOM_FEED))
    published = items_of(out / "newssite.xml") + items_of(out / "mixed.xml")
    assert pages == sorted({i.findtext("link") for i in published} - {None})
    assert {TOPICS, *NO_TEXT} <= set(pages)
    assert f"rss previews: fetched {len(pages)} new, 0 failed" in log

    newssite = items_of(out / "newssite.xml")
    assert len(newssite) == 7
    first = newssite[1]  # after the Bits item at 19:47
    assert first.findtext("title") == "Cosa dice il film di Chiara Ferragni del “pandorogate”"
    assert first.findtext("pubDate") == "Mon, 23 Nov 2026 19:01:24 +0000"
    assert first.findtext("guid") == "https://www.newssite.example/2026/11/23/chiara-ferragni-pandorogate-documentario/"
    assert [c.text for c in newssite[2].findall("category")] == ["Mondo", "Tecnologia"]
    topics = next(i for i in newssite if i.findtext("link") == TOPICS)
    assert '<img src="https://www.newssite.example/ilva.jpg"' in topics.findtext("description")
    assert "<p>Ilva</p>" in topics.findtext("description")
    mixed = [i.findtext("title") for i in items_of(out / "mixed.xml")]
    assert "Release 2.0 is out" in mixed and len(mixed) == 5  # Cultura, Mondo x3 and the release

    health = json.loads((out / "health.json").read_text())
    stamp = int(now.timestamp())
    assert health["rss"]["newssite.xml"] == {
        "items": 7,
        "images": 7,
        "excerpts": 7,
        "ok": True,
        "last_ok": stamp,
        "sources_failed": [],
    }
    assert health["feeds"] == {} and health["digests"] == {}
    index = (out / "index.html").read_text()
    assert "https://site.example/newssite.xml" in index and "Mixed" in index

    # Next run, 4 hours later: News Site is unchanged (a conditional 304), the
    # blog fails. Nothing is fetched again and the blog's items stay.
    web.requests.clear()
    web.sent.clear()
    web.status(NEWS_SAMPLE_FEED, 304)
    web.status(ATOM_FEED, 503)
    later = now + dt.timedelta(hours=4)
    cli.build(config, tmp_path / "next", PAGE, str(out / "state.json"), later)
    log = capsys.readouterr().out
    assert "newssite.xml: https://www.newssite.example/feed: unchanged" in log
    assert "::warning::mixed.xml: https://blog.example.org/feed.atom: HTTPError: HTTP Error 503" in log
    assert "rss previews: fetched 0 new, 0 failed" in log
    assert sorted(web.requests) == [ATOM_FEED, NEWS_SAMPLE_FEED]
    assert web.sent[0].get_header("If-none-match") == '"v1"'
    assert len(items_of(tmp_path / "next" / "newssite.xml")) == 7
    assert "Release 2.0 is out" in [i.findtext("title") for i in items_of(tmp_path / "next" / "mixed.xml")]
    health = json.loads((tmp_path / "next" / "health.json").read_text())
    assert health["rss"]["newssite.xml"]["ok"] and health["rss"]["newssite.xml"]["last_ok"] == int(later.timestamp())
    assert health["rss"]["mixed.xml"]["ok"] is False  # the blog last answered 4 hours ago
    assert health["rss"]["mixed.xml"]["last_ok"] == stamp
    assert health["rss"]["mixed.xml"]["sources_failed"] == [ATOM_FEED]


def test_a_source_that_never_answered_is_not_ok(tmp_path, web, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text('[[rss]]\nfile = "r.xml"\ntitle = "R"\nsource = "https://gone.example/feed"\n')
    web.status("https://gone.example/feed", 404)
    cli.build(config, tmp_path / "out", PAGE, "", dt.datetime(2026, 11, 23, tzinfo=dt.UTC))
    health = json.loads((tmp_path / "out" / "health.json").read_text())
    assert health["rss"]["r.xml"] == {
        "items": 0,
        "images": 0,
        "excerpts": 0,
        "ok": False,
        "last_ok": None,
        "sources_failed": ["https://gone.example/feed"],
    }
    assert items_of(tmp_path / "out" / "r.xml") == []


def test_an_rss_feed_with_few_images_warns(tmp_path, web, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text('[[rss]]\nfile = "r.xml"\ntitle = "R"\nsource = "https://s.example/feed"\n')
    body = "".join(f"<item><title>T{n}</title><link>https://s.example/{n}</link></item>" for n in range(10))
    web.feed("https://s.example/feed", f'<rss version="2.0"><channel><title>S</title>{body}</channel></rss>'.encode())
    web.status("https://s.example/", 403)
    cli.build(config, tmp_path / "out", PAGE, "", dt.datetime(2026, 11, 23, tzinfo=dt.UTC))
    log = capsys.readouterr().out
    assert "rss previews: fetched 0 new, 10 failed" in log
    assert "  https://s.example/3: HTTPError: HTTP Error 403" in log
    assert "::warning::r.xml: only 0 of 10 items have an image" in log


def test_check_config_lists_what_a_valid_file_publishes(tmp_path, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text(CONFIG)
    assert cli.main(["check-config", str(config)]) == 0
    assert capsys.readouterr().out == f"{config}: ok, 2 HN feeds, 0 digests, 0 RSS feeds\n  frontpage.xml\n  best.xml\n"


def test_check_config_fails_with_the_builds_message(tmp_path, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text(CONFIG + '[[digest]]\nfile = "best.xml"\ntitle = "D"\n')
    assert cli.main(["check-config", str(config)]) == 2
    assert capsys.readouterr().err == f"{config}: digest #1: best.xml is already used by another feed\n"
    assert cli.main(["check-config", str(tmp_path / "missing.toml")]) == 2
    assert capsys.readouterr().err == f"{tmp_path / 'missing.toml'}: No such file or directory\n"


PROMO_CONFIG = """
[[feed]]
file = "frontpage.xml"
title = "Front"
tags = "front_page"
exclude_titles = ['^Launch HN:']

[[feed]]
file = "best.xml"
title = "Best"
tags = "story"
min_points = 100

[[rss]]
file = "links.xml"
title = "Links minus HN"
source = "https://links.example/top.rss"
exclude_on_hacker_news = true

[[rss]]
file = "paper.xml"
title = "Paper"
source = "https://paper.example/feed"
exclude_paywalled = true
"""


def rss_doc(*links):
    body = "".join(
        f"<item><title>Item {link.rsplit('/', 1)[1]}</title><link>{link}</link>"
        f"<description>About {link}</description></item>"
        for link in links
    )
    return f'<rss version="2.0"><channel><title>S</title>{body}</channel></rss>'.encode()


def test_build_hides_hn_duplicates_paywalled_items_jobs_and_launches(tmp_path, web, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text(PROMO_CONFIG)
    now = dt.datetime(2026, 11, 24, 12, 0, tzinfo=dt.UTC)
    t = int(now.timestamp())
    web.json(
        API + "search?tags=front_page",
        {
            "hits": [
                hit(1, url="https://shared.example/1", created=t - 600),
                hit(2, "Launch HN: Acme (YC W26) – Widgets for everyone", created=t - 600),
                hit(3, "Acme (YC S13) Is Hiring", created=t - 600, _tags=["job", "front_page"]),
            ]
        },
    )
    web.json(API + "search_by_date?", {"hits": []})
    web.json(FIREBASE + "item/", {"kids": []})
    for n in (1, 2):
        web.html(f"https://example.com/{n}", OG.format(n=n))
    # Links: 1 is on the HN front page, 2 had 300 points on HN some days ago, 3 never reached HN.
    links = ["https://shared.example/1", "https://links.example/2", "https://links.example/3"]
    web.feed("https://links.example/top.rss", rss_doc(*links))
    web.json(API + "search?query=links.example%2F2", {"hits": [hit(20, url=links[1], points=300)]})
    web.json(API + "search?query=links.example%2F3", {"hits": []})
    for link in links:
        web.html(link, OG.format(n=link[-1]))
    # The paper: one article free, one paywalled, one whose page never answers.
    web.feed("https://paper.example/feed", rss_doc(*(f"https://paper.example/{n}" for n in (1, 2, 3))))
    web.html("https://paper.example/1", '<script type="application/ld+json">{"isAccessibleForFree": true}</script>')
    web.html("https://paper.example/2", '<script type="application/ld+json">{"isAccessibleForFree": false}</script>')
    web.status("https://paper.example/3", 503)
    out = tmp_path / "public"

    cli.build(config, out, PAGE, "", now)
    log = capsys.readouterr().out
    assert [i.findtext("title") for i in items_of(out / "frontpage.xml")] == ["Story 1"]
    assert [i.findtext("link") for i in items_of(out / "links.xml")] == ["https://links.example/3"]
    assert "hacker news: looked up 2 links, 0 failed" in log
    assert [i.findtext("link") for i in items_of(out / "paper.xml")] == ["https://paper.example/1"]
    health = json.loads((out / "health.json").read_text())
    assert health["rss"]["links.xml"]["items"] == 1 and health["rss"]["paper.xml"]["items"] == 1

    # Two runs later the unanswered page has used up its attempts: it shows, as nothing says it's paywalled.
    previous = out / "state.json"
    for hours in (1, 2):
        nxt = tmp_path / f"run{hours}"
        cli.build(config, nxt, PAGE, str(previous), now + dt.timedelta(hours=hours))
        previous = nxt / "state.json"
    assert sorted(i.findtext("link") for i in items_of(nxt / "paper.xml")) == [
        "https://paper.example/1",
        "https://paper.example/3",
    ]


def test_a_changed_filter_refetches_in_full_and_judges_held_items_again(tmp_path, web, capsys):
    config = tmp_path / "feeds.toml"
    table = '[[rss]]\nfile = "r.xml"\ntitle = "R"\nsource = "https://s.example/feed"\nenrich = false\n'
    config.write_text(table)
    body = (
        b'<rss version="2.0"><channel><title>S</title>'
        b"<item><title>Study</title><link>https://s.example/1</link><description>Sponsored by Acme</description></item>"
        b"<item><title>News</title><link>https://s.example/2</link><description>Plain</description></item>"
        b"</channel></rss>"
    )
    web.feed("https://s.example/feed", body, {"ETag": '"e1"'})
    now = dt.datetime(2026, 11, 24, tzinfo=dt.UTC)
    cli.build(config, tmp_path / "a", PAGE, "", now)
    assert len(items_of(tmp_path / "a" / "r.xml")) == 2

    # Same filters: a conditional GET.
    web.sent.clear()
    cli.build(config, tmp_path / "b", PAGE, str(tmp_path / "a" / "state.json"), now + dt.timedelta(hours=1))
    assert web.sent[0].get_header("If-none-match") == '"e1"'

    # A new filter: the source answers in full and the held study leaves at once.
    config.write_text(table + "exclude_text = ['(?i)sponsored by']\n")
    web.sent.clear()
    cli.build(config, tmp_path / "c", PAGE, str(tmp_path / "b" / "state.json"), now + dt.timedelta(hours=2))
    assert web.sent[0].get_header("If-none-match") is None
    assert [i.findtext("title") for i in items_of(tmp_path / "c" / "r.xml")] == ["News"]


def test_source_titles_label_each_sources_items_before_the_filters(tmp_path, web):
    config = tmp_path / "feeds.toml"
    a, b = "https://github.example/a/releases.atom", "https://github.example/b/releases.atom"
    config.write_text(
        f'[[rss]]\nfile = "r.xml"\ntitle = "R"\nsources = ["{a}", "{b}"]\n'
        "exclude_titles = ['^Beta v1.0-rc']\nenrich = false\n"
        f'[rss.source_titles]\n"{a}" = "Alpha"\n"{b}" = "Beta"\n'
        # A second feed reads source a too, without labels: the one fetch serves both.
        f'[[rss]]\nfile = "plain.xml"\ntitle = "P"\nsource = "{a}"\nenrich = false\n'
    )

    def atom(*versions, repo):
        entries = "".join(
            f"<entry><id>{repo}-{v}</id><title>{v}</title><link href='https://github.example/{repo}/{v}'/>"
            "<updated>2026-11-20T10:00:00Z</updated></entry>"
            for v in versions
        )
        return f'<feed xmlns="http://www.w3.org/2005/Atom"><title>R</title>{entries}</feed>'.encode()

    web.feed(a, atom("v2.15.3", repo="a"), content_type="application/atom+xml")
    web.feed(b, atom("v1.0-rc1", "v1.0", repo="b"), content_type="application/atom+xml")
    cli.build(config, tmp_path / "out", PAGE, "", dt.datetime(2026, 11, 24, tzinfo=dt.UTC))
    assert sorted(i.findtext("title") for i in items_of(tmp_path / "out" / "r.xml")) == ["Alpha v2.15.3", "Beta v1.0"]
    assert [i.findtext("title") for i in items_of(tmp_path / "out" / "plain.xml")] == ["v2.15.3"]
    assert web.requests.count(a) == 1


def test_quiet_build_prints_totals_only(tmp_path, web, capsys):
    now = dt.datetime.now(dt.UTC)
    config = setup(tmp_path, web, now)
    out = tmp_path / "public"
    assert build(config, out, "--previous-state", "", "--quiet") == 0
    log = capsys.readouterr()
    assert log.out == "built 2 HN feeds, 0 digests, 0 RSS feeds: 4 items, 0 stale\n"
    assert log.err == ""
    assert (out / "frontpage.xml").exists()


def test_quiet_build_hides_warnings_and_errors(tmp_path, web, capsys, monkeypatch):
    config = tmp_path / "feeds.toml"
    config.write_text('[[rss]]\nfile = "secret.xml"\ntitle = "R"\nsource = "https://private.example/feed"\n')
    web.status("https://private.example/feed", 503)
    assert build(config, tmp_path / "out", "--previous-state", "", "--quiet") == 0
    log = capsys.readouterr()
    assert "private.example" not in log.out + log.err and "secret.xml" not in log.out + log.err
    assert "::warning::1 warning; the details stay out of this log" in log.out

    def boom(*args):
        raise RuntimeError("https://private.example/feed broke")

    monkeypatch.setattr(cli, "build", boom)
    assert build(config, tmp_path / "out", "--quiet") == 1
    log = capsys.readouterr()
    assert log.err == "build failed: RuntimeError\n" and log.out == ""

    config.write_text('[[rss]]\nfile = "secret.xml"\ntitle = "R"\nsource = "https://private.example/feed"\nnope = 1\n')
    monkeypatch.undo()
    assert build(config, tmp_path / "out", "--quiet") == 2
    assert capsys.readouterr().err == "feeds.toml is invalid: run check-config on it\n"


KV_BASE = "https://api.cloudflare.com/client/v4/accounts/acct/storage/kv/namespaces/ns1"


@pytest.fixture
def kv_env(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct")
    monkeypatch.setenv("CLOUDFLARE_KV_NAMESPACE", "ns1")
    monkeypatch.setenv("CLOUDFLARE_KV_TOKEN", "t")
    monkeypatch.delenv("CLOUDFLARE_ANALYTICS_TOKEN", raising=False)


def test_kv_get_copies_a_key_or_says_it_is_missing(tmp_path, web, kv_env, capsys):
    web.html(f"{KV_BASE}/values/state.json", '{"version": 3}', "application/octet-stream")
    target = tmp_path / "previous.json"
    assert cli.main(["kv-get", "state.json", str(target)]) == 0
    assert target.read_text() == '{"version": 3}'
    web.status(f"{KV_BASE}/values/state.json", 404)
    target.unlink()
    assert cli.main(["kv-get", "state.json", str(target)]) == 0
    assert not target.exists()
    assert capsys.readouterr().out.endswith("state.json: not in KV\n")
    web.status(f"{KV_BASE}/values/state.json", 403)
    assert cli.main(["kv-get", "state.json", str(target)]) == 1
    assert capsys.readouterr().err == "kv-get failed: KV get: HTTP 403\n"


def test_kv_publish_prints_counts(tmp_path, web, kv_env, capsys):
    config = tmp_path / "feeds.toml"
    config.write_text(CONFIG)
    out = tmp_path / "public"
    out.mkdir()
    for name in ("frontpage.xml", "best.xml"):
        (out / name).write_text("<rss><channel></channel></rss>")
    (out / "state.json").write_text("{}")
    (out / "health.json").write_text('{"built": 1}')
    web.status(f"{KV_BASE}/keys", 403)
    assert cli.main(["kv-publish", str(out), "--config", str(config)]) == 1
    assert capsys.readouterr().err == "publish failed: KV list: HTTP 403\n"
    web.json(f"{KV_BASE}/keys", {"result": [], "result_info": {}})
    web.status(f"{KV_BASE}/values/health.json", 404)
    web.routes[f"{KV_BASE}/values/"] = lambda: FakeResponse(b'{"success": true}', "application/json")
    del web.routes[f"{KV_BASE}/values/health.json"]
    assert cli.main(["kv-publish", str(out), "--config", str(config)]) == 0
    out_text = capsys.readouterr().out
    assert (
        out_text == "kv: 4 written, 0 unchanged, 0 deferred, 0 deleted; 4 of 1000 this build's writes today, mode all\n"
    )


@pytest.mark.parametrize(
    ("published", "code", "lines"),
    [
        (
            Published(7, 10, 0, 0, 118, 240, "all", "account"),
            0,
            ["kv: 7 written, 10 unchanged, 0 deferred, 0 deleted; 240 of 1000 account writes today, mode all"],
        ),
        (
            Published(5, 10, 3, 0, 300, 790, "items", "account"),
            0,
            ["kv: 5 written, 10 unchanged, 3 deferred, 0 deleted; 790 of 1000 account writes today, mode items",
             "::warning::KV budget tight: 3 changed feeds left for a later run"],
        ),
        (
            Published(2, 10, 4, 0, 300, 830, "frozen", "estimate", "KV analytics: HTTP 500"),
            0,
            ["kv: 2 written, 10 unchanged, 4 deferred, 0 deleted; 830 of 1000 estimated account writes today, mode frozen",
             "::warning::KV analytics: HTTP 500: the budget counts this build's writes and the others' last rate",
             "::warning::KV budget spent: no feed written, only the state, until 00:00 UTC"],
        ),
        (
            Published(0, 10, 4, 0, 300, 860, "none", "account"),
            0,
            ["kv: 0 written, 10 unchanged, 4 deferred, 0 deleted; 860 of 1000 account writes today, mode none",
             "::warning::KV budget spent: nothing written until 00:00 UTC"],
        ),
        (
            Published(2, 10, 0, 0, 300, 1000, "all", "account", quota=True),
            1,
            ["kv: 2 written, 10 unchanged, 0 deferred, 0 deleted; 1000 of 1000 account writes today, mode all"],
        ),
    ],
)  # fmt: skip
def test_kv_publish_says_how_the_budget_went(tmp_path, monkeypatch, kv_env, capsys, published, code, lines):
    config = tmp_path / "feeds.toml"
    config.write_text(CONFIG)
    monkeypatch.setattr(cli.kv, "publish", lambda *args: published)
    assert cli.main(["kv-publish", str(tmp_path), "--config", str(config)]) == code
    captured = capsys.readouterr()
    assert captured.out.splitlines() == lines
    assert ("daily write limit reached" in captured.err) == published.quota


def test_kv_publish_without_credentials_fails(tmp_path, monkeypatch, capsys):
    for name in ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_KV_NAMESPACE", "CLOUDFLARE_KV_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "feeds.toml"
    config.write_text(CONFIG)
    assert cli.main(["kv-publish", str(tmp_path), "--config", str(config)]) == 1
    assert "publish failed: set CLOUDFLARE_ACCOUNT_ID" in capsys.readouterr().err
    assert cli.main(["kv-get", "state.json", str(tmp_path / "x")]) == 1


SCORED_CONFIG = """
[[feed]]
file = "best.xml"
title = "Best"
tags = "story"
min_points = 100
score = "on"
star_top = 0.3
rest_below = 0.5
rest_file = "best-rest.xml"
"""
FEEDLY = "https://cloud.feedly.com/v3"


def feedly_entry(n: int, title: str, saved: bool, at: int) -> dict:
    tags = [{"id": "user/u1/tag/global.read"}] + ([{"id": "user/u1/tag/global.saved"}] if saved else [])
    return {
        "title": title,
        "alternate": [{"href": f"https://example.com/old{n}"}],
        "origin": {"streamId": f"feed/{PAGE}best.xml?token=feed-secret"},
        "tags": tags,
        "actionTimestamp": at * 1000,
    }


def test_scored_feeds_star_and_move_items_once_they_have_labels(tmp_path, web, capsys, monkeypatch):
    now = dt.datetime.now(dt.UTC).replace(microsecond=0)
    t = int(now.timestamp())
    config = tmp_path / "feeds.toml"
    config.write_text(SCORED_CONFIG)
    # What you read in Feedly: saved kernel stories, unsaved football and weather ones.
    titles = (
        [("Linux kernel", True)] * 10
        + [("Linux kernel Rust", True)] * 10
        + [("Football match report", False)] * 20
        + [("Weather", False)] * 10
    )
    read = [feedly_entry(n, title, saved, t - 1000 - n) for n, (title, saved) in enumerate(titles)]
    web.json(FEEDLY + "/profile", {"id": "u1"})
    web.json(FEEDLY + "/streams/contents?streamId=user%2Fu1%2Ftag%2Fglobal.read", {"items": read})
    web.json(FEEDLY + "/streams/contents?streamId=user%2Fu1%2Ftag%2Fglobal.saved", {"items": []})
    monkeypatch.setenv("FEEDLY_TOKEN", "feedly-secret")
    web.json(API + "search_by_date?", {"hits": [hit(1, "Linux kernel Rust", points=150, created=t - 600)]})
    web.html("https://example.com/1", OG.format(n=1))
    web.json(FIREBASE + "item/", {"kids": []})
    out = tmp_path / "public"

    assert build(config, out, "--previous-state", "") == 0
    ledger = (out / "labels.json").read_bytes()
    assert b"secret" not in ledger and b'"best.xml"' in ledger
    health = json.loads((out / "health.json").read_text())
    assert health["labels"] == {"ok": True, "last_ok": t, "error": None, "saved": 20, "read": 30}
    assert health["classify"] is None  # too few labels to hold some out
    # The first scoring only measures: readers already have the feed's items.
    assert [i.findtext("title") for i in items_of(out / "best.xml")] == ["Linux kernel Rust"]
    assert health["feeds"]["best.xml"]["score"]["mode"] == "on"
    assert health["feeds"]["best.xml"]["score"]["starred"] == 0
    assert items_of(out / "best-rest.xml") == []
    assert "https://site.example/best-rest.xml" in (out / "index.html").read_text()

    # An hour later, two new stories: both decided, and shown so. Feedly isn't asked again yet.
    web.requests.clear()
    hits = [
        hit(1, "Linux kernel Rust", points=150, created=t - 600),
        hit(2, "Linux kernel Rust", points=150, created=t - 60),
        hit(3, "Football match report", points=150, created=t - 60),
    ]
    web.json(API + "search_by_date?", {"hits": hits})
    for n in (2, 3):
        web.html(f"https://example.com/{n}", OG.format(n=n))
    assert build(config, out, "--page-url", PAGE) == 0
    assert not any(r.startswith(FEEDLY) for r in web.requests)
    titles_now = {i.findtext("guid").rsplit("=", 1)[1]: i.findtext("title") for i in items_of(out / "best.xml")}
    assert titles_now == {"1": "Linux kernel Rust", "2": "★ Linux kernel Rust"}
    assert [i.findtext("title") for i in items_of(out / "best-rest.xml")] == ["Football match report"]
    health = json.loads((out / "health.json").read_text())
    assert health["feeds"]["best.xml"]["score"]["starred"] == 1
    assert health["feeds"]["best.xml"]["score"]["rest"] == 1
    capsys.readouterr()

    # A rejected token: the labels are kept and health says so.
    web.status(FEEDLY + "/profile", 401)
    (out / "labels.json").write_bytes(ledger.replace(b'"user":"u1"', b'"user":null'))
    later = ["build", "--config", str(config), "--output-dir", str(out), "--page-url", PAGE, "--quiet"]
    monkeypatch.setattr(cli.labels, "REFRESH", 0)
    assert cli.main(later) == 0
    quiet = capsys.readouterr().out
    assert "labels not ok (auth): 20 saved, 30 read" in quiet
    assert "secret" not in quiet
    assert json.loads((out / "health.json").read_text())["labels"]["error"] == "auth"


def test_a_scored_rss_feed_has_a_rest_feed_and_health_without_labels(tmp_path, web, monkeypatch):
    monkeypatch.delenv("FEEDLY_TOKEN", raising=False)
    config = tmp_path / "feeds.toml"
    config.write_text(
        '[[rss]]\nfile = "r.xml"\ntitle = "R"\nsource = "https://gone.example/feed"\n'
        'score = "on"\nrest_below = 0.5\nrest_file = "r-rest.xml"\n'
    )
    web.status("https://gone.example/feed", 404)
    out = tmp_path / "out"
    cli.build(config, out, PAGE, "", dt.datetime(2026, 11, 23, tzinfo=dt.UTC))
    health = json.loads((out / "health.json").read_text())
    assert health["rss"]["r.xml"]["score"] == {
        "mode": "on",
        "starred": 0,
        "rest": 0,
        "judged": 0,
        "saves": 0,
        "star_precision": None,
        "star_recall": None,
        "rest_lost_saves": None,
    }
    assert "labels" not in health and health["classify"] is None
    assert not (out / "labels.json").exists()
    assert items_of(out / "r-rest.xml") == []
    assert ET.parse(out / "r-rest.xml").getroot().findtext("channel/title") == "R: the rest"


def test_a_source_token_comes_from_the_environment_and_stays_out_of_the_log(tmp_path, web, capsys, monkeypatch):
    config = tmp_path / "feeds.toml"
    config.write_text(
        '[[rss]]\nfile = "r.xml"\ntitle = "R"\nsource = "https://private.example/feed?token=${SOURCE_TOKEN}"\n'
        "enrich = false\n"
    )
    monkeypatch.delenv("SOURCE_TOKEN", raising=False)
    now = dt.datetime(2026, 11, 23, tzinfo=dt.UTC)
    cli.build(config, tmp_path / "unset", PAGE, "", now)
    assert "r.xml: https://private.example/feed?token=${SOURCE_TOKEN}: LookupError: set SOURCE_TOKEN" in (
        capsys.readouterr().out
    )
    monkeypatch.setenv("SOURCE_TOKEN", "s3cret")
    web.feed("https://private.example/feed?token=s3cret", (FIXTURES / "atom.xml").read_bytes())
    cli.build(config, tmp_path / "out", PAGE, "", now)
    log = capsys.readouterr().out
    assert web.requests == ["https://private.example/feed?token=s3cret"]
    assert "s3cret" not in log and "s3cret" not in (tmp_path / "out" / "state.json").read_text()
    assert items_of(tmp_path / "out" / "r.xml")

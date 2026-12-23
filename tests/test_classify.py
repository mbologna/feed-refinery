import math

import pytest

from feed_refinery import classify
from feed_refinery.classify import (
    Cutoffs,
    auc,
    cutoffs,
    decide,
    evaluate,
    measure,
    shown,
    train,
    words,
)
from feed_refinery.config import Feed, Rss
from feed_refinery.labels import Example, Ledger
from feed_refinery.rss import Item
from feed_refinery.source import Story
from feed_refinery.state import Decision, Entry, RssEntry, RssFeed, State

NOW = 1_800_000_000
DAY = 86400


def example(title: str, saved: bool, source: str = "top.xml", at: int = NOW, site: str = "example.com") -> Example:
    return Example(title, source, site, saved, at)


def labelled(n: int = 40) -> list[Example]:
    """Saved stories about kernels, unsaved ones about football: a model tells them apart."""
    saved = [example(f"Linux kernel scheduler {i}", True, at=NOW - 2 * i) for i in range(n)]
    unsaved = [example(f"Football match report {i}", False, at=NOW - 2 * i - 1) for i in range(n)]
    return saved + unsaved


def test_words_are_lowercased_without_stopwords_or_numbers_and_with_the_site():
    assert words("The Linux 6.12 kernel, and Rust!", "lwn.net") == {"linux", "kernel", "rust", "site:lwn.net"}
    assert words("Il governo e la legge di bilancio", None) == {"governo", "legge", "bilancio"}


def test_no_model_without_enough_of_either_label():
    assert train(labelled(classify.MIN_LABELS - 1)) is None
    assert train(labelled()) is not None


def test_scores_follow_the_words_and_ignore_unknown_ones():
    model = train(labelled())
    assert model is not None
    kernel = model.score("A new kernel release", "top.xml", None)
    football = model.score("The football final", "top.xml", None)
    assert kernel > 0 > football
    assert model.score("Completely unseen words", "top.xml", None) == pytest.approx(0)


def test_a_feeds_own_rate_counts_more_as_its_labels_grow():
    examples = labelled() + [example(f"Other {i}", False, source="quiet.xml") for i in range(200)]
    model = train(examples)
    assert model is not None
    unseen = model.score("Nothing known", "new.xml", None)
    assert unseen == pytest.approx(math.log(model.rate / (1 - model.rate)))
    assert model.score("Nothing known", "quiet.xml", None) < unseen


def test_cutoffs_mark_the_given_shares():
    scores = [float(n) for n in range(10)]
    cut = cutoffs(scores, 0.2, 0.5)
    assert cut == Cutoffs(7, 5)
    assert [cut.verdict(s) for s in scores] == ["rest"] * 5 + ["plain"] * 3 + ["star"] * 2
    assert sum(cutoffs(scores, 0.3, 0).verdict(s) == "star" for s in scores) == 3
    assert cutoffs(scores, 1, 0) == Cutoffs(0, None)  # all but the lowest: a tie at the cutoff goes unmarked
    assert cutoffs([1.0, 2.0], 0.5, 0.5) == Cutoffs(1, 2)
    assert cutoffs(scores, 0, 0) == Cutoffs(None, None)
    assert cutoffs([], 0.2, 0.5).verdict(100) == "plain"


def test_auc_counts_ties_as_half():
    assert auc([(1, False), (2, True)]) == 1
    assert auc([(2, False), (1, True)]) == 0
    assert auc([(1, False), (1, True)]) == 0.5
    assert auc([(1, True), (2, True)]) is None


def test_evaluate_measures_on_the_newest_labels():
    result = evaluate(labelled(100))
    assert result == {"auc": 1.0, "tested": 40}
    assert evaluate(labelled(5)) is None
    newest = [example(f"Kernel {i}", True, at=NOW + 1 + i) for i in range(25)]
    assert evaluate([*labelled(), *newest]) is None  # the held-out labels are all saves


FEED = Feed("top.xml", "Top", "story", score="on", star_top=0.5, rest_below=0.5, rest_file="top-rest.xml")


def hn_state(*titles: str) -> State:
    stories = {
        str(n): Entry(Story(str(n), title, f"https://example.com/{n}", 0, 0, 0, "a", ""))
        for n, title in enumerate(titles)
    }
    return State(stories=stories, feeds={"top.xml": dict.fromkeys(stories, NOW)})


def test_decisions_are_made_once_and_measured_only_on_a_feeds_first_scoring():
    model = train(labelled())
    mixed = ["Linux kernel scheduler", "Football match report", "Football kernel", "Match scheduler"]
    ledger = Ledger(examples={t: example(t, False) for t in mixed})  # the cutoffs: ties never star
    state = hn_state("Linux kernel scheduler", "Football match report")
    decide(state, [FEED], model, ledger, NOW)
    first = state.decisions["top.xml"]
    assert {d.live for d in first.values()} == {False}
    assert first["0"].verdict == "star" and first["1"].verdict == "rest"
    assert first["0"].link == "https://example.com/0"
    assert shown(state, FEED, "0") == "plain"  # already in readers' hands

    state.stories["2"] = Entry(Story("2", "Linux kernel scheduler", "https://example.com/2", 0, 0, 0, "a", ""))
    state.feeds["top.xml"]["2"] = NOW
    decide(state, [FEED], train([*labelled(), example("Football kernel", True)]), ledger, NOW + 60)
    assert state.decisions["top.xml"]["0"] == first["0"]  # never decided again
    assert state.decisions["top.xml"]["2"].live
    assert shown(state, FEED, "2") == "star"


def test_without_a_model_items_stay_plain():
    state = hn_state("Kernel news")
    decide(state, [FEED], None, Ledger(), NOW)
    assert state.decisions["top.xml"]["0"] == Decision("https://example.com/0", None, "plain", False, NOW)


def test_old_decisions_go_once_their_item_left_and_unscored_feeds_lose_theirs():
    state = hn_state("Kernel news")
    state.decisions = {
        "top.xml": {
            "gone": Decision("x", 1.0, "plain", True, NOW - classify.KEEP_DAYS * DAY - 1),
            "recent": Decision("y", 1.0, "plain", True, NOW - DAY),
        },
        "other.xml": {"1": Decision("z", 1.0, "plain", True, NOW)},
    }
    decide(state, [FEED], None, Ledger(), NOW)
    assert sorted(state.decisions) == ["top.xml"]
    assert sorted(state.decisions["top.xml"]) == ["0", "recent"]


def test_cutoffs_come_from_the_feeds_recent_scores_once_it_has_enough():
    model = train(labelled())
    state = hn_state("Football news")
    # Recent decisions all scored very low: a football story is in their top half.
    state.decisions["top.xml"] = {
        f"old{i}": Decision(f"l{i}", -100.0 + i, "plain", True, NOW) for i in range(classify.MIN_CUTOFF_SCORES)
    }
    decide(state, [FEED], model, Ledger(), NOW)
    assert state.decisions["top.xml"]["0"].verdict == "star"


def test_rss_feeds_decide_by_dedup_key():
    feed = Rss("news.xml", "News", ("https://news.example/feed",), score="shadow")
    item = Item("g1", "https://news.example/a", "Kernel news", None, (), "", "", None)
    state = State(rss={"news.xml": RssFeed(items={"https://news.example/a": RssEntry(item, NOW)})})
    decide(state, [feed], train(labelled()), Ledger(), NOW)
    assert state.decisions["news.xml"]["https://news.example/a"].score is not None
    assert shown(state, feed, "https://news.example/a") == "plain"  # shadow: never shown
    assert shown(state, feed, "missing") == "plain"
    decide(State(), [feed], None, Ledger(), NOW)  # a feed with nothing yet


def test_rest_needs_a_rest_file_to_show():
    feed = Feed("top.xml", "Top", "story", score="on", rest_below=0.5)
    state = State(decisions={"top.xml": {"1": Decision("x", -5.0, "rest", True, NOW)}})
    assert shown(state, feed, "1") == "plain"
    assert shown(state, FEED, "1") == "rest"


def test_measure_compares_decisions_with_labels():
    ledger = Ledger(
        examples={
            "a": example("a", True),
            "b": example("b", False),
            "c": example("c", True),
            "d": example("d", False),
        }
    )
    decisions = [
        Decision("a", 2.0, "star", True, NOW),
        Decision("b", 1.5, "star", True, NOW),
        Decision("c", -2.0, "rest", True, NOW),
        Decision("d", 0.0, "plain", True, NOW),
        Decision("e", 0.0, "plain", True, NOW),  # not read yet
        Decision("a", None, "plain", True, NOW),  # no model then
    ]
    assert measure(decisions, ledger) == {
        "judged": 4,
        "saves": 2,
        "star_precision": 0.5,
        "star_recall": 0.5,
        "rest_lost_saves": 0.5,
    }
    assert measure([], ledger) == {
        "judged": 0,
        "saves": 0,
        "star_precision": None,
        "star_recall": None,
        "rest_lost_saves": None,
    }


def test_a_feed_without_labels_of_its_own_sets_cutoffs_from_its_new_items():
    feed = Feed("new.xml", "New", "story", score="shadow", star_top=0.5)
    state = hn_state("Linux kernel scheduler", "Football match report")
    state.feeds = {"new.xml": state.feeds.pop("top.xml")}
    decide(state, [feed], train(labelled()), Ledger(), NOW)
    assert state.decisions["new.xml"]["0"].verdict == "star"

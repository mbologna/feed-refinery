"""How likely you are to save an item: naive Bayes over its title's words and its site, from the labels ledger.

A score is log-odds: the feed's own save rate, pulled toward the overall
rate while the feed has few labels, plus each word's evidence. A word's
rates are pulled toward its overall rate too, so a word seen once in a saved
title doesn't decide on its own, and a word never seen says nothing. The
model is rebuilt from the ledger on every build: counting takes milliseconds.

A feed stars the items in the top star_top of its scores and moves those in
the bottom rest_below to its rest feed. The cutoffs come from the scores of
what the feed listed lately, so they follow the feed's own mix of stories; a
feed with too few of those borrows its labelled entries' scores.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from .config import Feed, Rss
from .feed import domain
from .labels import Example, Ledger
from .rss import canonical_link
from .state import Decision, State

MIN_LABELS = 20  # saved and read-unsaved entries each, before there's a model
SOURCE_WEIGHT = 20  # labels a feed needs before its own save rate counts as much as the overall one
WORD_WEIGHT = 10  # likewise for a word's rate in saved and in unsaved titles
MIN_CUTOFF_SCORES = 50  # scores a feed needs for its own cutoffs
TEST_SHARE = 0.2  # the newest labels, held out to measure the model
CUTOFF_DAYS = 14  # how far back a feed's own scores set its cutoffs
KEEP_DAYS = 45  # how long a decision stays once its item has left the feed: its label may come later

WORD = re.compile(r"[^\W_]{2,}")
# Words that say nothing about a story, in the languages the feeds are in.
STOPWORDS = frozenset(
    """a an and are as at be but by for from has have how i in is it its my new not of on or our so than that the
    their this to vs was we what when where which who why will with you your
    al alla alle agli ai che chi come con da dal dalla dei del della delle di e gli il in la le lo nel nella nei
    non per più se si sono su sul sulla tra un una uno""".split()
)


def words(title: str, site: str | None) -> set[str]:
    """What the model sees of an item: its title's words, lowercased and without stopwords or numbers, and its site."""
    found = {w for w in WORD.findall(title.casefold()) if w not in STOPWORDS and not w.isdigit()}
    if site:
        found.add("site:" + site)
    return found


@dataclass
class Model:
    saved: Counter[str] = field(default_factory=Counter)  # word -> saved titles with it
    unsaved: Counter[str] = field(default_factory=Counter)
    n_saved: int = 0
    n_unsaved: int = 0
    sources: dict[str | None, tuple[int, int]] = field(default_factory=dict)  # feed -> (saved, labelled)

    @property
    def rate(self) -> float:
        return self.n_saved / (self.n_saved + self.n_unsaved)

    def score(self, title: str, source: str | None, site: str | None) -> float:
        """Log-odds of a save."""
        saved, labelled = self.sources.get(source, (0, 0))
        prior = (saved + SOURCE_WEIGHT * self.rate) / (labelled + SOURCE_WEIGHT)
        total = math.log(prior / (1 - prior))
        n = self.n_saved + self.n_unsaved
        for word in words(title, site):
            yes, no = self.saved[word], self.unsaved[word]
            if not yes and not no:
                continue
            overall = (yes + no) / n
            p_yes = (yes + WORD_WEIGHT * overall) / (self.n_saved + WORD_WEIGHT)
            p_no = (no + WORD_WEIGHT * overall) / (self.n_unsaved + WORD_WEIGHT)
            total += math.log(p_yes / p_no)
        return total


def train(examples: Iterable[Example]) -> Model | None:
    """A model of the examples; None with fewer than MIN_LABELS of either kind."""
    model = Model()
    counts: dict[str | None, list[int]] = {}
    for example in examples:
        seen = words(example.title, example.domain)
        tally = counts.setdefault(example.source, [0, 0])
        tally[1] += 1
        if example.saved:
            model.saved.update(seen)
            model.n_saved += 1
            tally[0] += 1
        else:
            model.unsaved.update(seen)
            model.n_unsaved += 1
    if model.n_saved < MIN_LABELS or model.n_unsaved < MIN_LABELS:
        return None
    model.sources = {source: (saved, labelled) for source, (saved, labelled) in counts.items()}
    return model


def _at(ordered: Sequence[float], share: float) -> float:
    """The score at the given share of the sorted scores: the first one past that share of them."""
    position = math.ceil(round(share * len(ordered), 9))  # rounded: 0.7 * 10 is 7.000000000000001
    return ordered[min(len(ordered) - 1, max(0, position))]


@dataclass(frozen=True)
class Cutoffs:
    star: float | None  # a score above this stars an item; None stars nothing
    rest: float | None  # a score below this moves it to the rest feed; None moves nothing

    def verdict(self, score: float) -> str:
        if self.star is not None and score > self.star:
            return "star"
        if self.rest is not None and score < self.rest:
            return "rest"
        return "plain"


def cutoffs(scores: Sequence[float], star_top: float, rest_below: float) -> Cutoffs:
    """Cutoffs that star the top star_top of the scores and move the bottom rest_below; ties go unmarked."""
    if not scores:
        return Cutoffs(None, None)
    ordered = sorted(scores)
    star = ordered[max(0, math.ceil(round((1 - star_top) * len(ordered), 9)) - 1)] if star_top > 0 else None
    return Cutoffs(star, _at(ordered, rest_below) if rest_below > 0 else None)


def auc(scored: Iterable[tuple[float, bool]]) -> float | None:
    """The chance a saved entry outscores an unsaved one (ties count half); None without both kinds."""
    ranked = sorted(scored, key=lambda s: s[0])
    positives = sum(1 for _, saved in ranked if saved)
    negatives = len(ranked) - positives
    if not positives or not negatives:
        return None
    rank_sum, n = 0.0, 0
    while n < len(ranked):
        tied = n
        while tied < len(ranked) and ranked[tied][0] == ranked[n][0]:
            tied += 1
        mean_rank = (n + 1 + tied) / 2  # ranks n+1 .. tied
        rank_sum += mean_rank * sum(1 for _, saved in ranked[n:tied] if saved)
        n = tied
    return (rank_sum - positives * (positives + 1) / 2) / (positives * negatives)


def evaluate(examples: Iterable[Example]) -> dict | None:
    """Train on all but the newest TEST_SHARE of the labels and measure the model on those: how it would have done."""
    ordered = sorted(examples, key=lambda e: e.at)
    split = int(len(ordered) * (1 - TEST_SHARE))
    model = train(ordered[:split])
    if model is None:
        return None
    test = ordered[split:]
    measured = auc((model.score(e.title, e.source, e.domain), e.saved) for e in test)
    return None if measured is None else {"auc": round(measured, 3), "tested": len(test)}


def _held(state: State, feed: Feed | Rss) -> dict[str, tuple[str, str | None]]:
    """The items a feed holds, by key, with their title and link."""
    if isinstance(feed, Feed):
        return {
            sid: (state.stories[sid].story.title, state.stories[sid].story.url or state.stories[sid].story.comments_url)
            for sid in state.feeds.get(feed.file, {})
            if sid in state.stories
        }
    known = state.rss.get(feed.file)
    return {key: (e.item.title, e.item.link) for key, e in known.items.items()} if known else {}


def decide(state: State, feeds: Sequence[Feed | Rss], model: Model | None, ledger: Ledger, now: int) -> None:
    """Score each item a scored feed holds and hasn't decided on, and record what it makes of it.

    A decision is made once, so a published item never changes title or
    feed. On the first build that scores a feed, the items it already holds
    are only measured: readers have them as they are. The cutoffs come from
    the scores of what the feed listed lately, these new items included; while
    those are fewer than MIN_CUTOFF_SCORES, its labelled entries' scores join them.
    """
    for feed in feeds:
        first = feed.file not in state.decisions
        decided = state.decisions.setdefault(feed.file, {})
        held = _held(state, feed)
        new = {key: title_link for key, title_link in held.items() if key not in decided}
        scores: dict[str, float | None] = {
            key: None if model is None else model.score(title, feed.file, domain(link))
            for key, (title, link) in new.items()
        }
        pool = [d.score for d in decided.values() if d.score is not None and now - d.at <= CUTOFF_DAYS * 86400]
        pool += [score for score in scores.values() if score is not None]
        if len(pool) < MIN_CUTOFF_SCORES and model is not None:
            pool += [
                model.score(e.title, e.source, e.domain) for e in ledger.examples.values() if e.source == feed.file
            ]
        cut = cutoffs(pool, feed.star_top, feed.rest_below)
        for key, (_, link) in new.items():
            score = scores[key]
            verdict = "plain" if score is None else cut.verdict(score)
            live = feed.score == "on" and not first
            decided[key] = Decision(canonical_link(link) if link else "", score, verdict, live, now)
        state.decisions[feed.file] = {
            key: d for key, d in decided.items() if key in held or now - d.at <= KEEP_DAYS * 86400
        }
    scored = {f.file for f in feeds}
    state.decisions = {f: decided for f, decided in state.decisions.items() if f in scored}


def shown(state: State, feed: Feed | Rss, key: str) -> str:
    """How a feed shows an item: "star", "plain" or "rest". Only live decisions count."""
    decision = state.decisions.get(feed.file, {}).get(key)
    if decision is None or not decision.live or feed.score != "on":
        return "plain"
    if decision.verdict == "rest" and not feed.rest_file:
        return "plain"
    return decision.verdict


def measure(decisions: Iterable[Decision], ledger: Ledger) -> dict:
    """How a feed's decisions did against what you then saved or read: counts and rates, no titles.

    star_precision: the share of starred items you saved; star_recall: the
    share of your saves that were starred; rest_lost_saves: the share of your
    saves that went, or would have gone, to the rest feed.
    """
    judged = saves = starred = starred_saves = rest_saves = 0
    for d in decisions:
        example = ledger.examples.get(d.link) if d.score is not None else None
        if example is None:
            continue
        judged += 1
        saves += example.saved
        starred += d.verdict == "star"
        starred_saves += example.saved and d.verdict == "star"
        rest_saves += example.saved and d.verdict == "rest"
    return {
        "judged": judged,
        "saves": saves,
        "star_precision": round(starred_saves / starred, 3) if starred else None,
        "star_recall": round(starred_saves / saves, 3) if saves else None,
        "rest_lost_saves": round(rest_saves / saves, 3) if saves else None,
    }

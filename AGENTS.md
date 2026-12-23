# AGENTS.md: feed-refinery

Refines RSS feeds: Hacker News feeds with each story's image, excerpt and top comment, and any RSS, Atom or JSON source filtered, merged and enriched. User-facing docs: `README.md`.

## Layout

`feed-refinery` (`src/feed_refinery/`) builds two kinds of feed from a `feeds.toml` ([`examples/feeds.toml`](examples/feeds.toml) shows every key); `feed_refinery.cli:main` is the console script `feed-refinery`.

- Hacker News: `[[feed]]` and `[[digest]]` tables; `source.py` asks the Algolia and Firebase APIs, `comments.py` finds the top comment.
- Other RSS or Atom feeds: `[[rss]]` tables; `rss.py` fetches (conditional GET), parses with feedparser, filters and computes the dedup keys.

`config.py` validates every table. `rss.select` filters a feed's items (`rss.verdict` names the rule that drops one) and merges the copies of each story; `state.py` merges each run's results into `state.json`, which the build keeps in Workers KV with the feeds, and fetches previews (`preview.py`) with one set of retry rules for both kinds. `feed.py` renders the documents, `page.py` the index, `cli.py` runs a build and writes `health.json`; `kv.py` publishes a build to Workers KV, writing only what changed.

Save prediction: `feedly.py` reads the Feedly entries you saved and read (`FEEDLY_TOKEN`), `labels.py` keeps them in `labels.json` (in KV next to `state.json`, and unlike it not rebuildable), and `classify.py` trains naive Bayes on them, decides once on each new item of a feed with `score`, and measures those decisions. The decisions live in `state.json`.

The web editor lives in `src/feed_refinery/site/editor/`: plain HTML, CSS and JavaScript, no build step. `worker.js` runs Pyodide with the feed-refinery wheel and `bridge.py`, which validates with `config.parse`, edits with tomlkit and previews with `rss.parse` (or `rss.parse_json`), `rss.labelled` and `rss.select`, so the browser runs the build's code. CI publishes the folder at `/editor/` with the wheel and `requirements.txt`; `feed-refinery build` copies only the files directly in `site/`.

`tests/` holds the pytest suite. RSS fixtures live in `tests/fixtures/`.

`benchmark/extraction.py` compares `full_text`'s extraction with other extractors on articles from public full-text feeds; the README has its results. It runs the Python extractors with uv in an environment of their own (`extract_python.py`) and the JavaScript ones with Node.js (`extract.mjs`, `package.json`), and caches pages in `.benchmark/`. Its feed list holds public sites only, none from the private feed list. Rerun it after a change to `preview.py` and update the README's table.

## Conventions

- Conventional Commits, header at most 72 characters. The commit subjects
  that reach main are the changelog: `feat`/`fix`/`perf`/`revert` release, `refactor`,
  `test`, `docs`, `ci`, `chore` don't (a dependency update to runtime files
  goes into the weekly maintenance release). CI lints every commit with
  [commitlint-config-mbologna](https://github.com/mbologna/commitlint-config)
  and rejects `fixup!` commits; pull requests merge with a merge commit.
- Coverage may not drop below `fail_under` in `pyproject.toml`; raise it
  when tests are added, through the template answer so the two stay equal:
  `uvx copier update --defaults --vcs-ref=:current: -d coverage_fail_under=N`.
- Dependencies: `uv add <pkg>`; uv.lock is committed and CI installs it
  with `--locked`. `exclude-newer` keeps releases younger than 7 days out.
- The pre-commit hooks run ruff, mypy and bandit in the project's
  environment (`uv run`): type stubs (`types-requests` and the like) go in
  the `dev` group, `uv add --dev <stubs>`.
- `requires-python` is `>=3.15`, and ruff's `target-version` matches it.
- Tests never touch the network: `tests/conftest.py` swaps `urlopen` for canned responses. They use `tests/fixtures/feeds.toml`; `examples/feeds.toml` is only checked to build.
- The browser test (`tests/test_editor_browser.py`) needs the `editor` dependency group and the network; the python job skips it, the `editor` CI job runs it.
- The editor's HTML, CSS and JavaScript are formatted with `npx prettier --print-width 120`.

## Constraints

- `state.json` is versioned (`VERSION` in `state.py`). A change to its shape bumps the version and keeps `from_json` reading the previous one (`READABLE`), so a deploy never drops the published state; drop the version before it from `READABLE` in the same change.
- **Never commit a personal feed list.** The real `feeds.toml` is private (mbologna/feeds-config: it shows what someone reads); this repository has only `examples/feeds.toml` and `tests/fixtures/feeds.toml`, with example or sample sites. The same goes for README examples, test data, commit messages and pull request text.
- The repository is public: test data and examples use public sites only.
- The build's Actions log is public: in CI it runs `feed-refinery build --quiet`, which prints totals only, and nothing of the feeds goes to Pages or an artifact (`kv-publish` writes them to KV). Don't add output that names a feed, a source or an article URL to the quiet path or to `kv-publish`. The same goes for `labels.json`, which lists what someone read: KV only, and never a Feedly token in it (`labels.source_name` drops a feed URL's query).
- `main` is what runs, built and published to Workers KV on every push and every 30-minute dispatch. A tag builds and deploys nothing, and nothing reads `version` in `pyproject.toml`: tags are the version.
- The Pyodide version and its Subresource Integrity hashes are pinned in `worker.js`; a new version means new hashes for every file listed there.
- The feeds Worker serves `/editor/fetch` and sends the editor's Content-Security-Policy; `CSP` in the browser test is a copy of it. An editor change that needs another origin, or inline code, changes both.

## Versioning

Plain SemVer, per the
[versioning standard](https://github.com/mbologna/.github/blob/main/VERSIONING.md):
`vX.Y.Z` tags with a GitHub Release each, a changelog of the commit
subjects. A tag builds nothing.

- Never create, move or delete tags, and never edit a version number to cut
  a release: auto-release tags from the commit types (`feat` minor; `fix`,
  `perf`, `revert` patch; `!` or a `BREAKING CHANGE:` footer major).
- Write Conventional Commit subjects; they decide the next version.
- `version` in `pyproject.toml` is a placeholder and stays `0.0.0`.

## Template

The skeleton comes from https://github.com/mbologna/python-app-template
(`.copier-answers.yml`). Renovate's copier manager opens a pull request
for each template release; resolve conflicts in favour of this project's
code. By hand: `uvx copier update`, then `uv lock` if dependencies changed.
To change an answer: `uvx copier update -d <question>=<value>`.

`README.md` and this file are the project's after the first copy, but keep
the template's skeleton: README's badges, then Development, Why not an
existing tool, Versioning and Licence; here Layout, Conventions, then the
project's own sections, Versioning and Template. The Versioning, Licence
and Template text matches what the template renders for these answers.
The template's `scripts/check-project-docs.py` compares them.

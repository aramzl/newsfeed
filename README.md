# news-digest

A personal daily news digest that runs entirely on your Mac. It pulls articles
from the RSS feeds and websites you configure, picks the ones that match
interests you describe in plain English, summarizes each in two or three
sentences with a local Ollama model, stores everything in SQLite, and sends you
the result over iMessage at 6:00 AM.

Nothing leaves the machine except the HTTP requests that fetch the articles.

```
feeds.yaml ─┐
            ├─> fetch ─> dedupe ─> extract ─> score ─> summarize ─> SQLite ─> iMessage
criteria.md ┘                                   ↑
                                      your past good/bad ratings
```

## Prerequisites

| Requirement | Notes |
|---|---|
| macOS | Apple Silicon; the iMessage notifier uses the `shortcuts` CLI |
| Python ≥ 3.11 | installed for you by `uv` |
| [uv](https://docs.astral.sh/uv/) | `brew install uv` |
| [Ollama](https://ollama.com/) | running locally on port 11434 |

Pull the models named in `config/settings.yaml`. With the defaults shipped here:

```bash
ollama pull qwen3.6:35b-a3b     # scores relevance and writes the summaries
ollama pull nomic-embed-text    # embeds articles for the learning signal
```

One chat model does both scoring and summarizing. Embeddings need a dedicated
embedding model — a chat model cannot stand in for one.

Any Ollama model works; model names are read from config and never hardcoded.
A run refuses to start if a configured model is not pulled, and tells you
exactly which `ollama pull` to run.

## Setup

```bash
cd ~/projects/newsfeed
uv venv --python 3.11
uv pip install -e ".[dev]"
```

That puts the `digest` command in `.venv/bin/digest`. Check your sources work:

```bash
.venv/bin/digest sources test
```

Then try a full run without sending anything:

```bash
.venv/bin/digest run --dry-run
```

## Configuration

Everything lives in `config/`. All three files are validated on startup, and a
mistake fails the run with a message naming the file and the key.

### `config/feeds.yaml` — where articles come from

```yaml
sources:
  - name: Krebs on Security
    type: rss
    url: https://krebsonsecurity.com/feed/
    tags: [security, incidents]

  # A page with no feed: article links are discovered from the HTML.
  - name: Wiz Research
    type: website
    url: https://www.wiz.io/blog/tag/research
    tags: [security, cloud]

  # Hosts that reject the default agent get their own.
  - name: CISA Advisories
    type: rss
    url: https://www.cisa.gov/cybersecurity-advisories/all.xml
    tags: [security, advisories]
    user_agent: python-httpx/0.28.1

  # Kept in the file but not fetched.
  - name: IonQ SEC filings (8-K)
    type: rss
    url: https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=IONQ&type=8-K&output=atom
    tags: [quantum, filings]
    enabled: false
```

The shipped `config/feeds.yaml` has 50 sources across IAM/authz, AI agent
identity, security incidents, post-quantum crypto, and quantum computing.

- `type: rss` — any RSS or Atom feed.
- `type: website` — the page is checked for an RSS/Atom
  `<link rel="alternate">` first and that feed is used if it exists; otherwise
  article links are discovered from the page HTML.
- `tags` are passed to the scoring model as extra context about the source.
- `enabled: false` keeps a source in the file without fetching it.
- `user_agent` overrides `fetch.user_agent` for one source. Two hosts need it:
  **CISA** 403s any agent it does not recognise (browser strings included) but
  accepts `python-httpx/0.28.1`, and **SEC EDGAR** requires a contact email in
  the agent string. Add your own address there if you enable the SEC source.
- `headline_only: true` is for feeds whose links cannot be scraped. The page is
  never fetched, the headline (plus the publisher name, where the feed supplies
  one) is all that gets scored, and **no summary is generated** — the digest
  shows the headline and the link rather than prose invented from a title.
  These items are judged on the headline alone, which suits announcements where
  the headline *is* the news ("Rigetti Signs Definitive Agreement for \$100M")
  and correctly sinks the rest: a *"IonQ vs. D-Wave: Better Quantum Stock"*
  headline scored 0.00 against the shipped `criteria.md`, citing its
  financial-noise rule. Note that Google News links run 250+ characters, so a
  few of these eat into `notifications.max_chars_per_message`.

A source that fails is logged and skipped; the rest of the run continues.

**Run cost at this scale**, measured on an M-series Mac (32 GB) with the
shipped 50 sources and `criteria.md`, from run 2's `TIMING` table:

| Stage | n | Total | Mean | p95 |
|---|---|---|---|---|
| fetch (all sources) | 48 | 50s | 1.05s | 1.68s |
| dedupe | 1 | 0.25s | — | — |
| extract | 113 | 42s | 0.37s | 1.05s |
| embed | 99 | 5.6s | 0.06s | 0.09s |
| score | 99 | 349s | 3.53s | 7.25s |
| summarize | 10 | 58s | 5.77s | 8.51s |
| deliver | 9 msgs | 52s | 5.7s | — |
| **whole run** | | **9m22s** | | |

Scoring is ~68% of a run and has a warm-up curve worth knowing about: the first
article pays ~21s to load the model, the next few run ~7.5s, and it settles at
**~2.2s** once Ollama's prefix cache holds the `criteria.md` prefix that every
prompt shares. A full day of ~360 candidates therefore projects to **~19
minutes**, not the ~50 an un-warmed per-article figure would suggest.

Counter-intuitively the 35B MoE is about twice as fast as `qwen2.5:14b`
(1.7s vs 3.4s per article) because only ~3B parameters are active per token —
which is why one model now does both jobs rather than pairing a "smart" model
with a "fast" one.

**Google News search feeds need `headline_only: true`.**
`news.google.com/rss/search` items link to a page that redirects via
JavaScript, so there is no article for a scraper to read — 0 of 10 sampled
produced usable text, and without the flag they are silently dropped before
scoring. The five such sources carry it. The link still works when you tap it,
because a browser runs the redirect; only the scraper cannot.

### `config/criteria.md` — what counts as relevant

Free text, handed to the scoring model verbatim. Edit it whenever your
interests change; no code touches it.

```markdown
## Things I care about

- Substantial engineering writeups with real detail: architecture decisions,
  postmortems, benchmarks with stated methodology
- Local and self-hosted AI tooling, small-model research
- Database internals, query planners, storage engines

## Things to ignore

- Funding rounds with no product detail
- Opinion pieces and hot takes with no new information
- Consumer gadget reviews, crypto price movements
- Press releases and lightly-rewritten vendor marketing
```

Be specific. "Deep technical writeups on database internals" selects far better
than "tech stuff".

### `config/settings.yaml` — everything else

```yaml
ollama:
  host: http://localhost:11434
  scoring_model: qwen3.6:35b-a3b
  summary_model: qwen3.6:35b-a3b
  embedding_model: nomic-embed-text
  timeout_seconds: 180
  max_retries: 3

selection:
  max_articles: 10              # hard cap on digest size
  min_score: 0.55               # keep articles scoring at least this
  lookback_hours: 36            # ignore anything older
  llm_weight: 0.7               # learned_weight is the remaining 0.3
  min_ratings_for_learning: 10  # learning stays off below this
  top_k_similar: 5
  few_shot_examples: 6

summary:
  max_sentences: 2          # per New/Impact/Action line, not per summary
  max_input_chars: 12000    # article text is truncated to this before prompting

fetch:
  user_agent: "news-digest/0.1 (personal use; +local)"
  timeout_seconds: 20
  max_retries: 2
  per_host_delay_seconds: 1.0   # minimum gap between hits on one host
  max_links_per_website: 25

notifications:
  enabled: true
  notifier: imessage            # imessage | console | disabled
  shortcut_name: NewsDigestNotify
  payload_path: /tmp/news_digest_message.txt
  max_chars_per_message: 1200
  message_delay_seconds: 3.0
  alert_on_failure: true

logging:
  level: INFO                   # DEBUG logs every per-article decision
  file: ~/Library/Logs/news-digest/digest.log
  max_bytes: 5242880
  backup_count: 5

database:
  path: ~/.local/share/news-digest/digest.db
```

### What a summary contains

Each summary answers three questions, one labelled line each:

```
New: Wiz Research disclosed CVE-2026-59822, an authentication bypass in
     LiteLLM's MCP endpoint allowing arbitrary session creation.
Impact: 9.6% of scanned public instances accepted the default master key or
     required no authentication, enabling pre-auth root-level RCE.
Action: Apply patches for CVE-2026-59822 and CVE-2026-35029, change the default
     master key from sk-1234, and enforce PROXY_ADMIN role checks.
```

For anything vulnerability-, advisory-, breach-, patch- or deprecation-shaped
the **Action** line is required whenever the article names a fix, and the prompt
demands the exact version or concrete steps rather than "update to the latest
version". A line the article cannot support is dropped rather than filled with
"not stated" — and `max_sentences` caps each line, so raising it to 3 buys
detail at the cost of a longer digest.

Articles with less than 400 characters of text are never sent to the summary
model; their text is used verbatim instead, and headline-only articles get no
summary at all. Asking a model for prose about a headline is how a digest ends
up containing things the article never said.

Raising `min_score` makes the digest pickier; raising `max_articles` makes it
longer. If the digest feels too short, drop `min_score` to 0.45 for a few days
and rate what arrives.

## iMessage setup

The notifier writes the message body to `/tmp/news_digest_message.txt` and runs
a macOS Shortcut that `cat`s that file and texts you the result.
**You have to create the Shortcut once by hand** — Shortcuts has no CLI for
building one.

The whole Shortcut is two actions:

1. Open **Shortcuts.app** → **+** for a new shortcut.
2. Name it exactly `NewsDigestNotify` (or change `shortcut_name` in
   `config/settings.yaml` to match whatever you call it).
3. Search for **Run Shell Script** and add it. Set:
   - **Shell**: `zsh`
   - **Script**: `cat /tmp/news_digest_message.txt`
   - **Input**: Shortcut Input, **Pass Input**: to stdin (the defaults)

   The script must `cat` the same path as `notifications.payload_path` in
   `config/settings.yaml`. Reading the file in the shell sidesteps the file
   actions entirely, which is the fiddly part of doing this in Shortcuts.
4. Search for **Send Message** and add it below. Set **To** to your own Apple ID
   or phone number, and leave the message body as the **Shell Script Result**
   that Shortcuts fills in automatically.

The finished shortcut reads:

```
Receive Apps and 18 more from Quick Actions
  If there's no input: Continue

Run Shell Script
  cat /tmp/news_digest_message.txt
  Shell: zsh   Input: Shortcut Input   Pass Input: to stdin

Send Shell Script Result to <your name>
```

The recipient lives in the Send Message action, which is why no phone number or
Apple ID is stored in this project.

Trigger the Messages permission prompt once from Terminal, so it does not
appear later under launchd:

```bash
echo "test" > /tmp/news_digest_message.txt
shortcuts run NewsDigestNotify
```

Click **OK** when macOS asks to allow control of Messages.

To check the path end to end from the project:

```bash
.venv/bin/digest run          # sends for real
.venv/bin/digest run --dry-run  # prints to stdout instead
```

Set `notifications.notifier: console` to keep it printing permanently, or
`enabled: false` to send nothing.

## Scheduling the 6:00 AM run with launchd

`local.news-digest.plist` in this repo is ready to edit. It uses
`StartCalendarInterval` with **Hour 5 and Minute 35**, absolute paths (launchd
runs with almost no environment), and separate stdout/stderr log files.

It starts at 05:35 rather than 06:00 so the digest *finishes* by about 06:00: a
full day of ~360 candidates takes ~19 minutes, leaving 25 minutes of slack.
launchd interprets the time as local, so it follows daylight saving on its own.

```bash
mkdir -p ~/Library/Logs/news-digest
cp local.news-digest.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.news-digest.plist
```

Trigger a run immediately to confirm the agent works:

```bash
launchctl kickstart -p gui/$(id -u)/local.news-digest
```

Inspect, reload after editing the plist, and remove:

```bash
launchctl print gui/$(id -u)/local.news-digest    # state, last exit status
launchctl bootout gui/$(id -u)/local.news-digest  # unload
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.news-digest.plist
```

`bootout` then `bootstrap` is the modern replacement for `unload`/`load`; you
must do both after any change to the plist.

### Sleep, wake, and missed runs

launchd does not run a `StartCalendarInterval` job while the Mac is asleep. It
runs it **once, as soon as the Mac wakes**, so a machine woken at 09:00 gets
the 05:35 digest at 09:00 rather than not at all.

To have the digest actually arrive by 06:00, wake the Mac first:

```bash
# wake (or power on) every day at 05:30, five minutes before the run
sudo pmset repeat wakeorpoweron MTWRFSU 05:30:00

pmset -g sched     # show the current schedule
sudo pmset repeat cancel
```

`wakeorpoweron` also powers the Mac on if it was shut down; use `wake` if you
only want it to wake from sleep. A closed-lid MacBook on battery may ignore
this — it needs to be plugged in.

### Making sure Ollama is running at 05:35

The run checks Ollama first and fails fast with an alert if it is not up, so a
stopped Ollama costs you the digest for that day. Keep it running:

- Open the Ollama app → **Settings** → enable **Launch at login**, or
- run the server under its own launchd agent (`ollama serve`).

`ProcessType: Background` in the plist gives Ollama a moment to finish starting
after a wake; the client also retries a few times with backoff.

## Timing and where a run spends itself

Every run logs per-item timings at INFO, so they land in the log file at the
default level:

```
fetch[OpenID Foundation] 0.29s 10 item(s)
extract[12/113] 0.84s ok Off Guard: Breaking LiteLLM from authentication bypass
score[37/99] 2.18s 0.85 Your Agentic Identity Problem Probably Isn't New
summarize[3/10] 5.68s 11990 chars in Uncloaking VoidProxy
```

and a per-stage table at the end:

```
stage             n     total     mean     p50     p95     max   drift
----------------------------------------------------------------------
score            99      349s    3.53s   3.31s   7.25s     22s   0.43x
summarize        10       58s    5.77s   5.68s   8.51s   8.51s   0.79x
fetch_source     48       50s    1.05s   0.44s   1.68s     23s   1.07x
extract         113       42s    0.37s   0.00s   1.05s   1.21s   0.33x
embed            99     5.61s    0.06s   0.05s   0.09s   0.61s   0.21x
```

**`drift`** is the mean of the last fifth of samples over the mean of the first
fifth. Below 1.0 the stage sped up as the run went on (model warm-up, prefix
cache). Above ~1.5 it slowed down, which points at the machine — thermal
throttling or contention — rather than at the workload. The same figures are
stored as JSON in `runs.timings`, and `digest status` shows each run's wall
duration, so runs stay comparable over time.

### On parallelism

Scoring is sequential, and on a 32 GB machine it should stay that way. Ollama
starts `llama-server` with `-np 1` here because a 22.6 GB model plus a
16,384-token KV cache leaves no room for a second slot. Firing concurrent
requests at it therefore just queues them: measured at four concurrent scores,
throughput was **0.99x** and per-request latency **2.5x** mean (4x worst) with
no gain whatsoever.

Our prompts need far less context than is allocated — 2,364 tokens for the
worst-case scoring prompt and 3,942 for the worst-case summary, against 16,384
allocated. Setting `OLLAMA_CONTEXT_LENGTH=6144` keeps 1.6x headroom while
shrinking the KV cache ~2.7x, which lowers memory pressure and would be the
prerequisite for ever trying `OLLAMA_NUM_PARALLEL=2`. Note that 76% of each
scoring prompt is the shared `criteria.md` prefix, and the 7.5s -> 2.2s speedup
comes from caching exactly that; more slots mean more caches to warm, so
parallelism could easily be slower per article. Measure before adopting it.

## Rating articles, and how the learning works

Every digest item carries a short id like `k7f2`. Rate them:

```bash
digest rate k7f2 good
digest rate k7f2 bad
digest rate --last          # interactive pass over the newest digest
```

The interactive pass shows each item and takes `g`, `b`, `s` to skip, or `q` to
quit.

Each article's final score blends two signals:

1. **The LLM judgement** — the scoring model reads `criteria.md` and the
   article and returns a 0–1 score plus a one-line reason. Your few most recent
   ratings are included as examples, so the model sees your taste directly.
2. **The learned signal** — every article is embedded with the embedding model.
   The signal is the mean of the top-k cosine similarities to articles you rated
   *good*, minus the same for articles you rated *bad*, rescaled to 0–1. It is
   computed with numpy; there is no vector database.

```
final = llm_weight × llm_score + (1 − llm_weight) × learned_score
```

The learned signal stays off until you have rated
`min_ratings_for_learning` articles (10 by default) — below that, the LLM score
stands alone rather than being diluted by a signal built on three data points.
`digest rate` tells you how close you are:

```
4/10 rated article(s) — learned signal not active yet.
```

Ratings are stored in SQLite and never expire, so the signal keeps sharpening.
The rating API is transport-agnostic: rating by replying to the iMessage could
be added later without changing how any of this works.

## Commands

The examples above call `.venv/bin/digest` explicitly. To type plain `digest`
from any directory, symlink it onto your `PATH` once:

```bash
ln -s "$PWD/.venv/bin/digest" ~/.local/bin/digest
```

The install is editable, so the symlink always runs current code. No `cd` is
needed either way: the config, migrations, database and log paths all resolve
absolutely, independent of the working directory.

| Command | Does |
|---|---|
| `digest run` | the full pipeline, delivered over iMessage |
| `digest run --dry-run` | same, printed to stdout, nothing sent |
| `digest run --verbose` | per-article decisions on the console |
| `digest rate <id> good\|bad` | record feedback for one item |
| `digest rate --last` | interactive pass over the newest digest |
| `digest status` | the last 10 runs, with failures |
| `digest status -n 30` | more history |
| `digest show` | re-display the most recent digest |
| `digest show --date 2026-10-02` | re-display a past digest |
| `digest sources test` | fetch each source once, report OK/fail |
| `digest sources test --all` | include disabled sources |

Every command takes `--config DIR` if you keep config elsewhere.

## Troubleshooting

**Where things are**

| Path | Contents |
|---|---|
| `~/Library/Logs/news-digest/digest.log` | the application log, rotated at 5 MB × 5 |
| `~/Library/Logs/news-digest/launchd.{out,err}.log` | process-level output from launchd |
| `~/.local/share/news-digest/digest.db` | articles, scores, summaries, ratings, runs |

**Start here**

```bash
digest status                                    # recent runs and what failed
tail -f ~/Library/Logs/news-digest/digest.log    # follow a live run
```

Every run is recorded as `success`, `partial`, or `failed`, with counts and an
error summary. A `partial` or `failed` run also sends a short iMessage alert
naming what broke and where the log is.

**Common failures**

| Symptom | Cause and fix |
|---|---|
| `Ollama not ready: Configured model(s) not pulled` | run the `ollama pull` the message names |
| `Ollama is not reachable at http://localhost:11434` | Ollama is not running; start the app or `ollama serve` |
| Run is `partial`, one source failed | usually a transient feed outage; `digest sources test` to confirm. A dead URL needs fixing in `feeds.yaml` |
| Digest is empty: "Nothing cleared the relevance threshold" | `min_score` is too high for your criteria, or `lookback_hours` is too short. Try `digest run --dry-run --verbose` to see each article's score and reason |
| Digest arrives with everything in it | `criteria.md` is too vague — name specific topics and specific things to ignore |
| Nothing arrives, but `digest status` says `success` | the Shortcut is broken or lost its Messages permission. Test it with `echo test > /tmp/news_digest_message.txt && shortcuts run NewsDigestNotify` |
| `Shortcut 'NewsDigestNotify' failed` | the Shortcut does not exist under that name, or `shortcut_name` in settings does not match |
| Shortcut runs but the message is empty | the `Run Shell Script` path does not match `notifications.payload_path`, or Shortcuts → Settings → **Advanced** → **Allow Running Scripts** is off |
| Digest arrives hours late | the Mac was asleep at 05:35; see *Sleep, wake, and missed runs* |
| A `website` source returns nothing | the page has no feed and its links do not look like articles. Point the source at the site's real feed if it has one |
| Summaries look truncated mid-article | expected: article text is truncated to `summary.max_input_chars` before prompting |

Set `logging.level: DEBUG` (or pass `--verbose`) to log every per-article
decision: the LLM score, the learned score, the final score, and whether the
article was kept or dropped and why.

## Development

```bash
.venv/bin/python -m pytest -q      # 288 tests, no network, Ollama mocked
.venv/bin/python -m ruff check .
```

Layout:

```
src/digest/
├── cli.py          # typer commands
├── config.py       # loading and validation of config/
├── db.py           # sqlite3 access and migrations
├── http.py         # shared polite HTTP client: UA, timeouts, retries, throttle
├── sources/        # rss.py, website.py — one FetchResult per source
├── extract.py      # feed content or trafilatura page extraction
├── dedupe.py       # URL normalization, title fingerprints, near-duplicates
├── ollama.py       # Ollama HTTP client
├── scoring.py      # LLM relevance + score combination
├── preferences.py  # feedback storage and the learned signal
├── summarize.py    # the summary prompt
├── render.py       # digest formatting and message splitting
├── timing.py       # per-stage timings, totals and drift
├── pipeline.py     # one run, start to finish
└── notify/         # Notifier protocol: imessage, console, disabled
migrations/         # numbered .sql, applied on startup
```

Schema changes go in a new `migrations/00N_description.sql`; applied migrations
are tracked in `schema_migrations` and never re-run.

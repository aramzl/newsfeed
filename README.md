# news-digest

A personal daily news digest that runs entirely on your Mac. It pulls articles
from the RSS feeds and websites you configure, picks the ones that match
interests you describe in plain English, summarizes each in two or three
sentences with a local Ollama model, stores everything in SQLite, and sends you
the result over iMessage at 6:00 AM. After the digest is sent, every stored
article is classified (domain, attack layer, attacker action, severity, who is
affected) so a local dashboard can show security trends over time.

A second, separate search tracks **cyber attacks around the world**: news
searches in nine languages plus incident-focused outlets, read into structured
incidents (victim company or institution, country, dates, attack type, threat
actor, impact, and whether and how AI was involved, with the quote that shows
it). It has its own tab and graphs on the dashboard and exports to CSV/JSON.
See [Cyber attack tracker](#cyber-attack-tracker).

Nothing leaves the machine except the HTTP requests that fetch the articles
(for the digest and the attack search) and the CISA Known Exploited
Vulnerabilities catalog.

```
feeds.yaml ─┐
            ├─> fetch ─> dedupe ─> extract ─> score ─> summarize ─> SQLite ─> iMessage
criteria.md ┘     │                             ↑                     │
                  │                   your past good/bad ratings      │  after delivery:
              sightings log                                           └─> CISA KEV, classify,
           (every item seen)                                              embed, cluster
                                                                          ─> `digest dashboard`
```

## Prerequisites

| Requirement | Notes |
|---|---|
| macOS | Apple Silicon; the iMessage notifier uses the `shortcuts` CLI |
| [mise](https://mise.jdx.dev/) | `brew install mise`; installs Python 3.11 and uv from `mise.toml` |
| Python ≥ 3.11, [uv](https://docs.astral.sh/uv/) | installed for you by mise (or `brew install uv` without it) |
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

With [mise](https://mise.jdx.dev/) (recommended):

```bash
cd ~/projects/newsfeed
mise trust && mise install   # Python 3.11 + uv, pinned in mise.toml
mise run setup               # creates .venv and installs the project into it
```

mise activates `.venv` whenever you are in this directory (with
`eval "$(mise activate zsh)"` in your `~/.zshrc`), so `digest` works directly.
`mise tasks` lists the shortcuts:

| Task | Runs |
|---|---|
| `mise run dashboard` | `digest dashboard` — the trends dashboard |
| `mise run run` / `mise run dry-run` | `digest run` / `digest run --dry-run` |
| `mise run enrich` | `digest enrich --limit 200` — catch up on the classification backlog |
| `mise run backfill` | `caffeinate -i digest enrich` — classify everything, Mac kept awake |
| `mise run status` | `digest status` |
| `mise run attacks` / `attacks-backfill` / `attacks-export` | cyber attack sweep / read the whole backlog / export to `cyber-incidents.csv` |
| `mise run test` / `mise run lint` | pytest / ruff |

Without mise:

```bash
cd ~/projects/newsfeed
uv venv --python 3.11
uv pip install -e ".[dev]"
```

Either way the `digest` command lands in `.venv/bin/digest`, the path the
launchd agent uses. Then create your personal settings file (see
[Personal settings](#personal-settings-env)):

```bash
cp .env.example .env    # then edit it; git ignores .env
```

Check your sources work:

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

### Personal settings (`.env`)

Nothing that identifies you is kept in a tracked file. Personal values live in
`.env` at the project root, which git ignores; `.env.example` documents every
key:

| Key | Used for |
|---|---|
| `DIGEST_READER` | who the digest is for; `criteria.md` says "a daily digest for `${DIGEST_READER}`" |
| `LAUNCHD_LABEL`, `LAUNCHD_HOUR`, `LAUNCHD_MINUTE` | the launchd job's label and time (see [Scheduling](#scheduling-the-600-am-run-with-launchd)) |
| `SEC_CONTACT_EMAIL` | the contact address SEC EDGAR requires, if you enable that source |

`criteria.md`, `feeds.yaml` and `attacks.yaml` may refer to any `.env` value
as `${NAME}`, or `${NAME:-default}` to fall back when it is unset. A real
environment variable of the same name wins over `.env`. The program reads
`.env` itself (it is never executed by a shell), so the launchd job sees it
too.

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

`launchd/news-digest.plist.template` holds the job with no paths or names in
it. `mise run launchd` (or `scripts/install-launchd.sh`) fills in this
machine's project and home paths plus `LAUNCHD_LABEL`, `LAUNCHD_HOUR` and
`LAUNCHD_MINUTE` from `.env`, writes `~/Library/LaunchAgents/<label>.plist`,
checks it with `plutil` and loads it. Rerun it after changing any of those.
`scripts/install-launchd.sh --print` shows the result without installing it.

The job uses `StartCalendarInterval` with **Hour 5 and Minute 35** by default,
absolute paths (launchd runs with almost no environment), and separate
stdout/stderr log files. It starts at 05:35 rather than 06:00 so the digest
*finishes* by about 06:00: a full day of ~360 candidates takes ~19 minutes,
leaving 25 minutes of slack. launchd interprets the time as local, so it
follows daylight saving on its own.

```bash
mise run launchd
```

Trigger a run immediately to confirm the agent works (use your
`LAUNCHD_LABEL`; `local.news-digest` is the default):

```bash
launchctl kickstart -p gui/$(id -u)/local.news-digest
```

Inspect and remove:

```bash
launchctl print gui/$(id -u)/local.news-digest    # state, last exit status
launchctl bootout gui/$(id -u)/local.news-digest  # unload
```

`bootout` then `bootstrap` is the modern replacement for `unload`/`load`; the
install script does both, so rerunning it is how to reload after a change.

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

## Analytics and the dashboard

### Seeing the dashboard

```bash
mise run dashboard            # or: digest dashboard
digest dashboard --port 9000  # another port
digest dashboard --no-open    # don't open the browser
```

This serves the dashboard at **http://localhost:8765** and opens it. It runs only
while the command runs: press **Ctrl-C** and it is gone. It reads the database
live, so it always shows the latest run without any rebuild. It binds to
127.0.0.1 only, opens the database read-only, and refuses requests whose `Host`
is not local. Charts are hand-drawn SVG with no CDN or external scripts, so the
page works offline.

**Controls, in one row at the top, apply to every view:**

- time range: 24h / 7d / 30d / 90d / 1y / All, or a custom from–to
- grain: day or week (auto switches to weeks past about two months)
- domain, severity, attack layer and source, plus an *Exploited only* switch
- *Search*: both, the digest feeds only, or the attack search only
- click any bar, heat-map cell, entity or label to add it as a filter chip;
  chips stack and each has a ✕

The filter state lives in the URL (`#days=7&severity=critical&label=attack_layers:supply_chain`),
so a view can be bookmarked. Add `&theme=light` or `&theme=dark` to force a
theme; the **Theme** button toggles it and remembers the choice.

| View | Answers |
|---|---|
| **Overview** | Headline counts against the previous period of the same length (articles, security share, critical, high, exploited, CVEs, affected organizations, distinct stories, cyber attack incidents, AI-involved attacks); articles per day by severity; cyber attacks per day by attack type; attack layers over time and against the previous period; the critical / high / exploited feed |
| **Cyber attacks** | The [attack tracker](#cyber-attack-tracker): incidents per day by attack type; AI involvement over time and how AI was involved; victim country, continent, sector, company-or-institution, impact level, entry vector, threat actors, attacker country, data taken; the documented list of AI-involved attacks with their evidence quotes; the incident register; CSV/JSON export of whatever is filtered |
| **Threats** | Attack layer × attacker action heat map; actions over time; impacts, actions and article types against the previous period; threat actors; malware |
| **Who's affected** | Affected organizations, vendors, products, reporters, sectors and regions, each with story count and worst severity |
| **Stories & CVEs** | Stories covered by several sources (embedding clusters, with total sightings); CVE tracker with CVSS, KEV status, ransomware use and date added |
| **Topics** | Domains over time (security / identity / AI agents / PQC / quantum); top topic tags; most-mentioned organizations; articles per source |
| **Search** | Keyword search over the full text (SQLite FTS5), or *similar meaning*: your query is embedded with Ollama and articles ranked by cosine similarity. Also an entity finder for companies, CVEs and actors |
| **SQL** | A read-only SQL console (one statement, 1,000 rows, 5 s) with saved queries |
| **Pipeline** | Runs with wall time and enrichment status; per-source volume and failures; what happened to every fetched item; CISA KEV refresh status; classification backlog |

Click any article to open a side panel with its summary, labels, entities, the
digest score, every source that carried it, the other articles in its story,
and the most similar articles overall.

### What happens after delivery

`digest run` sends the digest **first**, then any failure alert, and only then
enriches. Enrichment never delays the digest and never fails the run. Its steps
run in this order, and a failing step doesn't stop the later ones:

1. **CISA KEV refresh.** The Known Exploited Vulnerabilities catalog is downloaded
   and checked: valid JSON, a `vulnerabilities` list, well-formed CVE ids, and no
   fewer than 90% of the entries already stored. If anything fails (network, HTTP
   status, garbage, a truncated file) the refresh **stops and changes nothing**.
   The failure is recorded in `kev_refreshes` and shown on the Pipeline tab, and
   the next run tries again. Everything else works with the catalog already
   stored. Entries are only ever upserted, so a bad download can't delete
   anything.
2. **Embeddings.** Any article without a current embedding is embedded
   (`nomic-embed-text` with its `search_document:` task prefix).
3. **Classification.** This run's new articles, plus up to `backlog_per_run` (25)
   older unclassified ones, are classified into `config/taxonomy.yaml`. After 3
   consecutive failures (Ollama down, for example) the step stops and the next
   run resumes where it left off.
4. **Story clustering.** Each article joins the story of its most similar
   earlier article within 7 days when cosine similarity is at least 0.87. Below
   that it starts its own story.

Measured on this Mac: classification takes about **5 s for a headline-only
item and about 9 s with full text**. A typical run of ~130 new articles adds
about **15 minutes** after the digest has gone out. `digest run --skip-enrich`
skips it.

### Classifying the backlog

Articles stored before this feature, or skipped while Ollama was down, are
classified gradually by the daily run. To catch up in one go:

```bash
mise run backfill               # caffeinate -i digest enrich (all of it; ~7 s each)
digest enrich --limit 500       # the newest 500 unclassified
digest enrich --no-classify     # only KEV, embeddings and clusters
digest enrich --recluster       # rebuild every story after changing cluster_threshold
digest enrich --reclassify      # redo articles from an older taxonomy version
```

Everything is committed article by article, so Ctrl-C is safe and a rerun
continues. 8,000 articles take about 16 hours, so run it overnight. It shares
Ollama with the 05:35 run, so avoid running both at once.

### The classification schema

`config/taxonomy.yaml` defines closed vocabularies. The model is held to them
by Ollama structured output (a JSON schema), and anything else is folded into
`other` or dropped. The vocabulary borrows from VERIS (actor / action / asset /
attribute), MITRE ATT&CK tactics, STIX 2.1 entity types and the CVSS severity
bands.

| Facet | Values |
|---|---|
| `domain` | security, identity_iam, ai_agents, pqc, quantum, other |
| `article_type` | vuln_disclosure, active_exploitation, breach_incident, threat_research, advisory, patch_release, standard_spec, policy_regulation, research, product_vendor, business_funding, opinion |
| `attack_layers` (multi) | network, web_app, software, supply_chain, identity_auth, cloud_infra, endpoint_os, mobile, hardware_firmware, ai_ml, ot_iot, human_social, cryptography, data |
| `actions` (multi) | exploitation, initial_access, credential_theft, phishing_social, malware, ransomware, data_exfiltration, priv_escalation, persistence_backdoor, lateral_movement, ddos, supply_chain_compromise, prompt_injection, misconfiguration, espionage, fraud |
| `impacts` (multi) | rce, auth_bypass, data_breach, account_takeover, info_disclosure, dos, financial_loss, operational_disruption, privacy |
| `sectors` (multi) | government, finance, healthcare, technology, telecom, retail, education, energy_utilities, manufacturing, transportation, media, consumer |
| `severity` | critical, high, medium, low, info |
| `exploited_in_wild`, `patch_available` | yes, no, unknown |

The model also extracts entities: organizations with a role (affected, vendor,
attacker, reporter, regulator, mentioned), products, threat actors with a type
(nation_state, cybercrime, ransomware_group, hacktivist, insider), malware,
regions, and up to five free topic tags.

**CVE ids and CVSS scores come from regular expressions, not the model.** A
stated CVSS raises severity to its band (≥ 9.0 critical, ≥ 7.0 high), and
"exploited in the wild" means at least high. A CVE that is on the CISA KEV list
marks the article exploited and at least high, even for articles stored before
CISA added it, because the `article_facts` view joins KEV live.

Organization names are matched ignoring case, punctuation and suffixes like
Inc/Corp/Ltd. The `aliases:` block at the end of `taxonomy.yaml` folds real
aliases together (`MSRC` → Microsoft, `AWS` → Amazon Web Services).

Edit the taxonomy freely. When you change what a facet means, bump `version`
and run `digest enrich --reclassify`.

### Where the data lives, and why SQLite

Everything stays in the one SQLite file at
`~/.local/share/news-digest/digest.db`, now about 70 MB for 8,000 articles.
That projects to roughly 400 MB a year. The alternatives were considered and
rejected:

- **Elasticsearch / OpenSearch:** a permanent Java server with 1–2 GB of RAM,
  for scale this corpus will never reach. SQLite FTS5 covers keyword search.
- **A document store (MongoDB etc.):** no gain over SQLite's JSON support, and
  the "who's affected" views need joins.
- **A vector database (Chroma, LanceDB, Qdrant):** unnecessary below roughly a
  million vectors. Exact brute-force cosine over every 768-dimension vector
  takes a few milliseconds of numpy (`analytics/vectors.py`) and needs no index
  to keep in sync. `sqlite-vec` would be the next step past about 500k articles.
- **Grafana:** a resident server with a third-party SQLite plugin and JSON
  panel files, and it can't embed a search query, so semantic search would be
  impossible.

New tables from `migrations/003_analytics.sql`:

| Table | Holds |
|---|---|
| `sightings` | one row per (URL, source) **ever fetched**, with first/last seen, times seen, and what happened to it: stored, stale, duplicate_url, duplicate_title, near_duplicate, no_text, extract_error. Duplicates point at the article they duplicate, which is how cross-source coverage is counted. Articles stored before this table existed show as `backfilled` |
| `classifications` | single-valued facets, CVSS and the model's raw JSON |
| `article_labels` | multi-valued facets and topics, one row per value |
| `entities`, `article_entities` | organizations, products, actors, malware, regions and CVEs, with the role per article |
| `kev`, `kev_refreshes` | the CISA catalog and every refresh attempt |
| `article_clusters` | the story each article belongs to |
| `articles_fts` | the full-text index, kept in sync by triggers |
| `article_facts` (view) | one row per article with everything the dashboard filters on, KEV applied |

`articles.event_at` (UTC) is the article's published time, or its fetch time
when it has none or a future one. All time ranges use it.

## Cyber attack tracker

A separate search for cyber attacks around the world, independent of your
`criteria.md`: nothing it finds is scored or sent in the digest. Its articles
are stored with `stream = 'attacks'` and read into **incidents**, one per
real-world attack, however many articles report it.

### Where it searches

`config/attacks.yaml` has the same format as `feeds.yaml`. The shipped file
searches:

- **Incident-focused outlets with full text:** DataBreaches.net, Security
  Affairs, The Register, Infosecurity Magazine, HackRead, The Cyber Express.
- **ransomware.live:** ransomware leak-site claims. These are the attackers'
  word, so incidents from them are marked `claimed_by_attacker`.
- **Google News searches** for the last two days in English (US, UK, India,
  Australia), German, French, Spanish (Latin America), Portuguese (Brazil),
  Japanese and Italian, plus one search for AI-involved attacks. Headlines in
  any language are extracted into English.

Incident-shaped articles that the digest feeds already carry (BleepingComputer,
The Record, Krebs, ...) are read too (`include_digest_articles`): any security
article classified as a breach, active exploitation or threat research, or
labelled ransomware, data exfiltration, DDoS, fraud or espionage.

Each source accepts `max_items: N`, which keeps only the first N items of a
fetch; the Google News feeds return 100 otherwise. Cybernews is listed but
disabled: it answers automated fetches with HTTP 403. `digest sources test
--attacks` checks every source.

### When it runs

After the digest is delivered and enriched, `digest run` runs the sweep
(`attacks.run_with_digest`; `--skip-attacks` skips it). It is recorded as its
own run (`kind = 'attacks'` in `digest status` and on the Pipeline tab) and
never fails or delays the digest. Its steps:

1. **Search** every enabled source in `attacks.yaml`, dedupe against
   everything stored by either search, and store what is new within
   `attacks.lookback_hours` (72).
2. **Enrich** the new articles: embed, cluster, and (with `attacks.classify`)
   classify them into the taxonomy, so they count in the other tabs too. The
   *Search* filter separates the two streams there.
3. **Extract** incidents from the new articles first, then the backlog, up to
   `attacks.max_per_run` (250) articles. Each article is committed as it is
   read, so Ctrl-C is safe and the next sweep resumes.

Measured with `qwen3.6:35b-a3b`: **~2 s** for a headline that is not an attack,
**~9 s** for a headline that is, **~16 s** for a full article. A typical day of
~150 new attack-search articles adds roughly 25 minutes of extraction plus
15 minutes of classification after the digest has gone out. To make it cheaper,
lower the `max_items` caps, set `attacks.classify: false`, or move the sweep to
its own schedule with `run_with_digest: false` and a second launchd job running
`digest attacks run`.

### What an incident records

| Attribute | Values |
|---|---|
| `victim_name` | the company or institution as commonly named, or empty when unnamed |
| `victim_type` | company, government_agency, public_institution, nonprofit, individuals, multiple_organizations |
| `sector` | government, finance, healthcare, technology, telecom, retail, education, energy_utilities, manufacturing, transportation, media, legal_professional, hospitality, nonprofit, consumer |
| `country`, `continent`, `countries` | the victim's ISO 3166-1 country (the model is held to the codes), its continent, and every country affected |
| `attack_date`, `disclosed_date` | as precise as the article states: `YYYY`, `YYYY-MM` or `YYYY-MM-DD`; never after publication |
| `reported_at`, `last_reported_at` | first and latest article about it; the dashboard places incidents in time by `reported_at` |
| `attack_type`, `attack_types` | ransomware, data_breach, data_extortion, ddos, phishing_bec, account_takeover, supply_chain, espionage, wiper_destructive, malware, defacement, crypto_theft_fraud, insider, unauthorized_access, vulnerability_exploitation |
| `initial_vector` | phishing, stolen_credentials, vulnerability_exploitation, third_party_vendor, misconfiguration, social_engineering_helpdesk, brute_force, malicious_package, insider, physical |
| `threat_actor`, `actor_type`, `attribution`, `attacker_country` | the named group (generic phrases like "North Korean hackers" are not kept as names), nation_state / cybercrime / ransomware_group / hacktivist / insider, claimed / attributed / suspected, and the attributed country |
| `impact_level` | critical, high, medium, low. Raised automatically to high at 100k records or $1M lost, critical at 1M or $10M |
| `impacts` | data_stolen, data_encrypted, data_leaked_published, service_outage, operational_disruption, financial_loss, physical_safety, privacy_exposure, reputational |
| `data_types` | personal_info, financial, health, credentials, government_ids, intellectual_property, source_code, classified_government, customer_records, employee_records, communications |
| `records_affected`, `people_affected`, `downtime_days`, `financial_loss_usd`, `ransom_demand_usd`, `ransom_paid` | only when the article states them |
| `status`, `confirmation` | ongoing / contained / recovered; confirmed_by_victim / claimed_by_attacker / reported_by_third_party |
| `ai_involvement`, `ai_roles`, `ai_description`, `ai_evidence` | see below |
| `summary`, `impact_summary` | one sentence each, in English |

Anything not stated is `unknown` or empty rather than guessed.

### How AI involvement is documented

Every incident says whether AI was involved: **confirmed** (the article says AI
was used by the attackers, was the target, or leaked the data), **suspected**
(the article says it is likely), or **none**. When it is involved, the incident
records how (`ai_roles`): ai_generated_phishing, deepfake_voice_video,
ai_assisted_malware, ai_recon_exploitation, ai_agent_abuse,
attack_on_ai_system, prompt_injection, ai_tool_data_exposure, or
ai_used_unspecified; a one-sentence description; and **the shortest exact quote
from the article that shows it**, with a link to that article.

The model's claim is checked, not trusted:

- an article that never mentions AI (no "AI", "LLM", "deepfake", "ChatGPT",
  "machine learning", ... in any of several languages) cannot have AI
  involvement, whatever the model says;
- a quote that is not in the article word for word downgrades *confirmed* to
  *suspected*. Verified quotes carry a ✓ on the dashboard and
  `ai_evidence_verified = true` in the export;
- AI used only by the defenders (`ai_in_defense`) is recorded but does not
  count as involvement in the attack.

The *AI-involved attacks, documented* table on the Cyber attacks tab lists them
all with description and quote; `digest attacks list --ai` and
`digest attacks export --ai` do the same from the terminal.

### How reports become one incident

A report joins an existing incident when, within `merge_window_days` (45):

1. the victim name matches, ignoring case, punctuation, suffixes like Inc/Ltd
   and the `aliases:` in `taxonomy.yaml`; or
2. one name's words are all in the other ("Mistral" and "Mistral AI") and the
   countries do not conflict; or
3. for an unnamed victim ("more than 50 Chinese payment firms"), an unnamed
   incident of the same kind from the last 7 days has an overlapping summary.

The incident is then rebuilt from all its reports: the latest report that knows
a value wins, the largest reported count or amount wins (figures grow as an
investigation goes on), the earliest dates win, lists are merged, and AI
involvement is the strongest any report documents. Every report is kept in
`incident_reports` with the model's raw answer, so an incident can always be
traced to what each article said.

### Commands and data

| Command | Does |
|---|---|
| `digest attacks run` | search, enrich and extract (up to `max_per_run` articles) |
| `digest attacks run --no-fetch --limit -1` | read the whole stored backlog without searching (`mise run attacks-backfill`) |
| `digest attacks run --reextract` | redo articles read with an older `SCHEMA_VERSION` |
| `digest attacks list [-n 50] [--ai]` | the latest incidents in the terminal |
| `digest attacks export [--format json] [--days 30] [--ai] [--out file]` | every incident with every attribute and its source URLs |
| `digest sources test --attacks` | fetch each attack source once |

On the dashboard, **Export CSV / Export JSON** downloads exactly what the
current filters show.

Tables from `migrations/004_attacks.sql`: `incidents` (one row per incident),
`incident_reports` (what each article said), `incident_labels` (attack types,
impacts, data types, AI roles, countries), `incident_extractions` (every article
read, with or without an incident, or failed). `articles.stream` and
`runs.kind` tell the two searches apart.

Settings, all optional, under `attacks:` in `settings.yaml`:

```yaml
attacks:
  enabled: true
  run_with_digest: true         # sweep after the digest's enrichment each morning
  lookback_hours: 72
  # extract_model: qwen3.6:35b-a3b   # defaults to ollama.scoring_model
  extract_text_chars: 4000
  max_per_run: 250
  include_digest_articles: true
  classify: true
  merge_window_days: 45
```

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
| `digest run --skip-enrich` | deliver the digest but skip classification, KEV and clustering |
| `digest dashboard` | serve the dashboard on localhost:8765 until Ctrl-C |
| `digest enrich` | classify the whole backlog, refresh KEV, embeddings and clusters |
| `digest enrich --limit N` | only the newest N unclassified articles |
| `digest enrich --no-classify` | KEV, embeddings and clusters only |
| `digest enrich --recluster` / `--reclassify` | rebuild stories / redo old taxonomy versions |
| `digest run --skip-attacks` | deliver and enrich, but skip the cyber attack sweep |
| `digest attacks run` / `list` / `export` | the [cyber attack tracker](#cyber-attack-tracker) |
| `digest sources test --attacks` | test the sources in `attacks.yaml` |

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
.venv/bin/python -m pytest -q      # 434 tests, no network, Ollama mocked
.venv/bin/python -m ruff check .
```

Layout:

```
src/digest/
├── cli.py          # typer commands
├── config.py       # loading and validation of config/
├── envfile.py      # the gitignored .env and ${NAME} placeholders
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
├── pipeline.py     # one run, start to finish, plus the sightings log
├── taxonomy.py     # config/taxonomy.yaml: facets, aliases, entity keys
├── classify.py     # classification prompt, JSON schema, validation, CVE/CVSS regexes
├── analytics/      # after delivery: enrich.py (orchestration), kev.py, store.py,
│                   #   vectors.py (vector index, semantic search, story clusters)
├── attacks/        # cyber attack tracker: sweep.py (search + extraction), schema.py
│                   #   (vocabularies, prompt, validation, AI checks), store.py (merging),
│                   #   countries.py (ISO codes, continents), export.py (CSV/JSON)
├── dashboard/      # server.py (localhost JSON API), queries.py, attack_queries.py,
│                   #   static/ (HTML/JS/CSS)
└── notify/         # Notifier protocol: imessage, console, disabled
migrations/         # numbered .sql, applied on startup
launchd/            # news-digest.plist.template, rendered by scripts/install-launchd.sh
.env.example        # personal settings, copied to the gitignored .env
```

Schema changes go in a new `migrations/00N_description.sql`; applied migrations
are tracked in `schema_migrations` and never re-run.

# Paper Firehose

Being well read is a pillar of good science, but the volume of new papers makes it impossible to truly keep up to date. Paper-firehose is a way to filter the flood of new papers, so that it becomes a trickle, that one can go through in less than 5 minutes a day. It can check daily the RSS feeds of journals you are interested in and throw out results that are not relevant to your interests. The papers that remain get ranked by how relevant they are to keywords you specify. Our research group uses this to keep up to date with new papers that appear in our field.

Matched papers get stored in an SQLite database. Based on this one can generate HTML pages or an email digest. Optionally LLM summaries of the full text of arXiv preprints can also be generated. Have a look at a [demo](https://zrbyte.github.io/paper-firehose/results_perovskites_summary.html) of how the resulting list looks like, when we gather the daily new papers appearing in the field of 2D, van der Waals materials.

Documentation: [zrbyte.github.io/paper-firehose](https://zrbyte.github.io/paper-firehose/index.html)

## How to use:

### Install locally
- `pip install paper-firehose`
- CLI entrypoint: `paper-firehose`
- After install, run `paper-firehose --help` for available command line options.
- In Jupyter or a Python file: `import paper_firehose as pf`

Configuration is done using only YAML text files. On first run the default YAML configs are copied into your runtime data directory (defaults to `~/.paper_firehose`, override with `PAPER_FIREHOSE_DATA_DIR`) from `src/paper_firehose/system/config`. Edit those files to customize feeds and topics. To reuse the GitHub Actions config locally, run `python scripts/bootstrap_config.py` – it copies `github_actions_config/` into your data directory so you work with the same files as the scheduled GitHub Actions workflow.

Set up an `OPENAI_API_KEY` environment variable for full-text summarization to work.

### Automated run using GitHub Actions
- Fork the repo.
- Copy `github_actions_config/topics/topic-template.yaml` to create topic files, or tweak the existing ones. See `github_actions_config/README.md` for a guided walkthrough.
- Edit the `pages.yml` file in the `schedule.cron` part to set when the automated job runs.
- Set up GitHub Secrets under Secrets and Variables / Actions. You don't need this step if you're only running the `filter` and `rank` commands. If you want the summarization to work setup an `OPENAI_API_KEY` environment variable. For email alert functionality, you will need `MAILING_LISTS_YAML` and `SMTP_PASSWORD` env variables.
  - `OPENAI_API_KEY`. Only needed for the full-text summarization (`pqa_summary --summarize`) and the cross-paper synthesis (`synthesize`). Set up as a GitHub actions environment secret.
  - `MAILING_LISTS_YAML`. This contains the emails and other config that the email alert functionality needs. Just copy the contents of your `mailing_lists.yaml` file. This is a GitHub actions secret so you don't expose user info to the outside world in the repo.
  - `SMTP_PASSWORD`. The password for your email server. Set up as a GitHub actions secret.

The `html` command in GitHub Actions (see `pages.yml`), generates HTML files (name of which is set in the YAML config) with your results. The GitHub Actions runner then pushes these generated HTML files to `https://<your GH username>.github.io/paper-firehose/<your results>.html`, where they can be accessed on the open web.

## Quick Start

1) Seed and inspect config
```
paper-firehose status
```

2) Run the core pipeline for all topics
```
paper-firehose filter
paper-firehose rank
paper-firehose abstracts --mailto you@example.com --rps 1.0
paper-firehose html           # write HTML from DB
paper-firehose export-recent  # optional: create smaller DB for fast web loading
```
You can specify to run a specific topic, with the `--topic YOUR_TOPIC` option.

3) Optional: full‑text summaries of arXiv preprints
```
# Download arXiv PDFs for high‑ranked entries
paper-firehose pqa_summary
# ...and summarize each PDF with one OpenAI call (model set by the topic's paperqa.llm)
paper-firehose pqa_summary --summarize
```
The PDF text is extracted locally and sent to the model in a single request; the answer is stored as JSON with `summary` and `methods` fields. A typical arXiv paper is 7k–40k tokens, so a summary costs roughly 0.03 USD with `gpt-6.2-sol` and well under a cent with `gpt-6-luna`.

4) Optional: a synthesis across the papers of a topic
```
# What do this week's papers have in common? One OpenAI call per topic.
paper-firehose synthesize --topic YOUR_TOPIC --dry-run   # show which papers would be sent, call nothing
paper-firehose synthesize                                # every topic with `synthesis: {enabled: true}`
paper-firehose html                                      # the pages now start with the synthesis
```
`synthesize` reads the titles and abstracts of the papers a topic matched in the last days (from `matched_entries_history.db`, so the topic needs `output.archive: true`), and asks the model for a short overview and 2–5 themes, each naming the papers it rests on. The answer is stored in the history database; `html` and `email` show the latest one above the topic's papers while it is recent. With the defaults (7 days, at most 40 papers, 1500 characters of each abstract) one call sends about 15k tokens. Run it before `html` in a scheduled job, and let the job go on if it fails (`paper-firehose synthesize || true`): it exits with an error when `OPENAI_API_KEY` is missing or a call fails.

5) Email newsletter
```
# Send a ranked email digest (SMTP config required)
paper-firehose email
```

## CLI Reference

Global options
- `--config PATH` use a specific YAML config (defaults to `~/.paper_firehose/config/config.yaml`)
- `-v/--verbose` enable debug logging

Commands
- `filter [--topic TOPIC]`
  - Fetch RSS feeds, dedup by title, apply per‑topic regex, write matches to databases.
  - Backs up `all_feed_entries.db` and `matched_entries_history.db` (at most once per day), then clears current `papers.db` working table.
  - Feeds are fetched with a cookie-keeping HTTP session and a per-feed timeout (`defaults.feed_timeout_seconds`, default 30) that bounds each read and the whole download; bodies larger than 20 MB are rejected. Feeds that could not be read are logged and, with `--json`, listed under `failed_feeds`.

- `rank [--topic TOPIC]`
  - Compute `rank_score` using Sentence‑Transformers similarity to `ranking.query`. Each paper is scored twice: on its title, and on its title followed by its abstract (the feed's summary, or the abstract fetched by `abstracts` when there is one; texts under 100 characters are skipped). It keeps the higher of the two scores, so the abstract can lift a paper whose title does not name your topic but whose abstract does, and never pushes a paper down. Titles and abstracts are read as plain text (markup such as `<i>` or MathML removed).
  - Why the higher of the two: compared with a short list of keywords, a long text scores lower than a title, so a title that names the topic would lose part of its score in the longer text. On two real topics, judged blind with the abstracts, the chance that a wanted paper scored above an unwanted one rose from 0.87 to 0.92 and from 0.52 to 0.70.
  - Scores only go up compared with ranking on the title alone, so more papers reach a threshold that was set on title scores. Set `ranking.title_only: true` in a topic (or `defaults.ranking_title_only: true` for every topic) to rank on the title alone, as earlier versions did.
  - In the usual order (`filter`, `rank`, `abstracts`) the abstract part reads the feed's summary: `abstracts` fetches abstracts only for papers already above the threshold, so the summary is what can lift a paper over it. Running `rank` again after `abstracts` re-scores the same papers with the fetched abstracts.
  - Reading the abstracts takes longer: about five times as long as titles alone on one CPU thread (1500 papers: 24 s with titles alone, 2 minutes with abstracts). The peak memory hardly depends on the number of papers, since the texts are encoded in fixed-size batches (in one container: 520–650 MB with titles alone, 630–660 MB with abstracts).
  - Optional boosts: per‑topic `ranking.preferred_authors` (`priority_author_boost`) and global `priority_journals` (`priority_journal_boost`).
  - Models can be vendored under the data dir `models/`. The default alias `all-MiniLM-L6-v2` is supported.

- `abstracts [--topic TOPIC] [--mailto EMAIL] [--limit N] [--rps FLOAT]`
  - Fetch abstracts above a rank threshold (topic `abstract_fetch.rank_threshold` or global `defaults.rank_threshold`).
  - Uses polite rate limits; sets a descriptive arXiv/Crossref User‑Agent including your contact email.

- `html [--topic TOPIC]`
  - Generate HTML page(s) directly from `papers.db`. For a single topic, `output.filename` is used unless you override via the Python API (see below).

- `export-recent [--days N] [--output PATH]`
  - Export recent entries from `matched_entries_history.db` to a smaller database file for faster web loading.
  - Default: creates `matched_entries_history.recent.db` with last 60 days of entries.
  - Used by the history viewer HTML for fast initial page loads, with full archive accessible on demand.

- `pqa_summary [--topic TOPIC] [--rps FLOAT] [--limit N] [--arxiv ID|URL ...] [--entry-id ID ...] [--use-history] [--history-date YYYY-MM-DD] [--history-feed-like STR] [--summarize]`
  - Download arXiv PDFs for ranked entries (or explicit IDs/URLs) with polite rate limiting, archive them, optionally run paper‑qa, and write normalized JSON into DBs. Old PDFs are discarded from the archive. We don't do scraping.
  - Accepts `--arxiv` values like `2501.12345`, `2501.12345v2`, `https://arxiv.org/abs/2501.12345`, or `https://arxiv.org/pdf/2501.12345.pdf`.

- `synthesize [--topic TOPIC] [--days N] [--limit N] [--min-rank FLOAT] [--dry-run] [--json]`
  - Write a cross-paper synthesis (an overview and a few themes, each with its papers) of what a topic matched in the last `N` days and store it in `matched_entries_history.db` (table `syntheses`). One OpenAI call per topic; needs `OPENAI_API_KEY`.
  - Without `--topic`: every topic whose config has `synthesis.enabled: true`. With `--topic`: that topic, enabled or not.
  - `--days`, `--limit` (most papers sent, best rank score first) and `--min-rank` override the topic's `synthesis` section. Fewer than 3 papers: nothing is sent.
  - `--dry-run` lists the papers that would be sent and the size of the request; it makes no call and needs no key.
  - Exit code 1 when the key is missing or a topic's call failed; the other topics are still processed.

- `email [--topic TOPIC] [--mode auto|ranked] [--limit N] [--recipients PATH] [--dry-run]`
  - Send a compact HTML digest via SMTP (SSL). In dry‑run, writes a preview HTML to the data dir.
  - `--recipients` points to a YAML file with per‑recipient overrides (see Configuration).

- `purge (--days N | --all)`
  - Remove entries by date from databases, or clear all and reinitialize schemas (`--all`).

- `query [--history | --all-feeds] [--topic TOPIC] [--min-rank FLOAT] [--since DATE] [--until DATE] [--search TEXT] [--fuzzy TEXT] [--rerank QUERY] [--status STATUS] [--has-doi] [--has-abstract] [--sort rank|date|title] [--limit N] [--offset N] [--json] [--count] [--fields FIELDS]`
  - Query any of the three databases for entries. Defaults to `papers.db` (current run); `--history` queries the historical archive, `--all-feeds` queries all RSS entries ever seen.
  - On a slim all-feeds database (`database.all_feeds_slim: true`) `--search` and `--fuzzy` are not available, and the entries have no summary or authors.
  - `--fuzzy`: Typo-tolerant text search using FTS5 trigram matching (min 3 chars). Searches across title, summary, abstract, and authors. Mutually exclusive with `--search`.
  - `--rerank`: Re-score and re-sort results by semantic similarity to the given query using sentence-transformer embeddings (title + abstract). Adds a `rerank_score` column to output. Can be combined with any filter including `--fuzzy`.
  - Examples:
    ```bash
    # Top 10 highest-ranked entries from the current run
    paper-firehose query --limit 10

    # Search history for papers about graphene with rank >= 0.7
    paper-firehose query --history --search graphene --min-rank 0.7

    # Fuzzy search (tolerates typos/partial words)
    paper-firehose query --history --fuzzy "graphen"

    # Semantic reranking — find the most relevant papers to a research question
    paper-firehose query --history --rerank "perovskite solar cell efficiency"

    # Combine fuzzy + rerank: fuzzy narrows candidates, rerank scores by meaning
    paper-firehose query --history --fuzzy "perovsk" --rerank "halide perovskite photovoltaics"

    # Count entries matched in March 2026
    paper-firehose query --history --since 2026-03-01 --until 2026-03-31 --count

    # JSON output for a specific topic (useful for scripts and LLM agents)
    paper-firehose query --history --topic perovskites --json --limit 5

    # Browse all feeds by date, paginated
    paper-firehose query --all-feeds --sort date --limit 20 --offset 40
    ```

- `status [--json]`
  - Validate configuration, warn about unrecognised config keys, and list available topics, enabled feeds, and database paths.
  - Shows database freshness: entry counts, pipeline stage breakdown (`new`/`filtered`/`ranked`/`summarized`), file sizes, and latest timestamps.
  - `--json` outputs structured JSON for programmatic use (e.g., by LLM agents checking whether today's pipeline has run).

## Python API

Import functions directly from the package for programmatic workflows:

```python
from paper_firehose import (
    filter, rank, abstracts, pqa_summary, synthesize, email, purge, status, html, export_recent, query,
)

# Run steps
filter(topic="perovskites")
rank(topic="perovskites")
abstracts(topic="perovskites", mailto="you@example.com", rps=1.0)

# Generate HTML (single topic can override output path)
html(topic="perovskites")
html(topic="perovskites", output_path="results_perovskites.html")

# Export recent entries for fast web loading
export_recent(days=60)  # default
export_recent(days=30, output_name="matched_entries_history.recent.db")

# Download arXiv PDFs (+ summarize with summarize=True)
pqa_summary(topic="perovskites", rps=0.33, limit=10)
pqa_summary(arxiv=["2501.12345", "https://arxiv.org/abs/2501.12345v2"], summarize=True)

# Cross-paper synthesis of a topic's last 7 days (one OpenAI call; dry_run=True calls nothing)
result = synthesize(topic="perovskites", days=7, dry_run=True)
print(result["topics"]["perovskites"]["titles"])

# Email digest
email(limit=10, dry_run=True)

# Query databases
query(history=True, topic="perovskites", min_rank=0.5, json=True, limit=10)
query(history=True, search="graphene", count=True)
query(history=True, fuzzy="graphen")  # typo-tolerant search
query(history=True, rerank="perovskite solar cells", limit=10)  # semantic reranking

# Maintenance
purge(days=7)
info = status()
print(info["valid"], info["topics"])  # dict with config + paths
```

## Configuration

Runtime data dir
- Default: `~/.paper_firehose` on your home folder on macOS or Linux. On Windows it's: `C:\Users\<YourUser>\.paper_firehose`.
- Override with `PAPER_FIREHOSE_DATA_DIR` environment variable
- First run seeds `config/`, `templates/`, and optional `models/` from the bundled `system/` directory.

Files to edit
- `config/config.yaml`: global settings (DB paths, feeds, paper‑qa, defaults, optional email/SMTP)
- `config/topics/<topic>.yaml`: topic name/description, feeds, regex filter, ranking, abstract fetch and output filenames
- `config/secrets/`: secret material that should not be committed. These secrets can be either stored as `*.env` files or as environment variables.
  - `email_password.env`: SMTP password (referenced by `email.smtp.password_file`)
  - `mailing_lists.yaml`: optional per‑recipient overrides for `email`:
    ```yaml
    recipients:
      - to: person@example.com
        topics: [perovskites, batteries]   # subset of topics for this person
        mode: ranked                       # currently always renders ranked from DB
        limit: 10                          # per‑recipient cap
        min_rank_score: 0.3                # optional cutoff
    ```

Key config fields
- `filter.pattern`: This is the regular expression that does the heavy lifting of "casting a wide net" and trying to capture papers from the RSS feeds which are related to your topic of interest. The point of using regular expressions is that they can capture the many ways in which certain terms can be written. For example: the regexp `(scan[a-z]+ tunne[a-z]+ micr[a-z]+)` will match “scanning tunneling microscopy” as well as “scanned tunneling microscopies”, as well as the British and US English spellings of 'tunnelling' and 'tunneling'. The results of the regexp match can then be ranked by similarity to the keyword list under `ranking.query`. It takes a bit of thought to set this up, but it is powerful.
- `ranking.query`: List of keywords that are used by an embedding model to rank the results: each paper's title, and its title + abstract, are compared with it (see `rank`). Asking an LLM to generate regex patterns from your keywords might be an easy way to set up `filter.pattern`.
- `database.all_feeds_slim` (optional, default `false`): keep `all_feed_entries.db` slim. It then holds only what "was this entry seen before?" needs — ID, feed, title, link and dates, without summaries, authors or the two search indexes — about a tenth of the size (an example list: 132 MB → 11 MB). `query --all-feeds` can then browse it but not `--search` or `--fuzzy` it. An existing full database is converted the first time it is opened with the option on (it keeps every entry; the file shrinks right away); removing the option builds the search indexes again (entries saved while slim are then found by title only). Use it where disk space matters more than searching every entry ever fetched; matching is the same either way.
- `feeds`: mapping of feed keys to `{name, url, enabled}`. Feed keys are referenced in topic files; `name` is stored in DBs and used in HTML.
- `priority_journals` and `priority_journal_boost`: optional global score boost by feed key.
- Topic `ranking`: `query`, `model`, optional `negative_queries`, `preferred_authors`, `priority_author_boost`, `title_only` (default `false`: rank on the title and the abstract; `true`: the title alone; the global default is `defaults.ranking_title_only`).
- Topic `output`: `filename`, `filename_ranked`, `archive: true|false`.
- `synthesis` (cross-paper synthesis, optional): `enabled` (include the topic when `synthesize` runs without `--topic`), `days` (default 7), `max_papers` (default 40), optional `min_rank`, `model` (OpenAI model; default as for `paperqa.llm`), `reasoning_effort`, and `prompt` (`{ranking_query}` is substituted; output is always JSON with `overview` and `themes`).
- `paperqa` (full-text summaries; name kept for compatibility): `download_rank_threshold`, `rps` (≤ 0.33 recommended), `max_retries`, `llm` (OpenAI model), optional `reasoning_effort`, and `prompt` (`{ranking_query}` is substituted; output is always JSON with `summary` and `methods`).

Environment variables
- `PAPER_FIREHOSE_DATA_DIR` select/override the runtime data location
- `OPENAI_API_KEY` for `pqa_summary --summarize` and `synthesize`
- `MAILTO` used for polite arXiv/Crossref User‑Agent when not specified on CLI

## Data & Outputs

Databases (under the data dir unless absolute paths are used)
- `all_feed_entries.db` (table `feed_entries`): every fetched item for deduplication (with `database.all_feeds_slim: true` only its ID, feed, title, link and dates)
- `matched_entries_history.db` (table `matched_entries`): historical archive of matches, optional JSON summaries; (table `syntheses`): the cross-paper syntheses written by `synthesize`
- `matched_entries_history.recent.db` (table `matched_entries`): recent entries only (default: last 60 days), used for fast initial page loads
- `papers.db` (table `entries`): current‑run working set with `status`, `rank_score`, `paper_qa_summary`

HTML
- Generated by the `html` command from `papers.db` using templates in `templates/`. Ranked pages are produced when configured.
- When a topic has a recent synthesis (see `synthesize`), each of its pages starts with it. It is shown as long as it is not older than the period it covers plus one day.
- The history viewer HTML (`history_viewer_cards_pf.html`) loads the recent database by default for faster initial load, with a "Load Full Archive" button to access the complete history.

Email
- Requires `email.smtp` config: `host`, `port`, `username`, and either `password` or `password_file`. Uses SSL.

## Claude Code skill

The `claude-skills/` directory contains a [Claude Code](https://claude.ai/claude-code) slash command (`/paper-firehose`) that turns the CLI into an interactive research assistant.

### Install

Copy the skill file into a Claude Code commands directory. You can install it at project level, or globally so it works from any working directory:

```bash
# Option A: project-level (works when Claude Code is started from the repo)
mkdir -p .claude/commands
cp claude-skills/paper-firehose.md .claude/commands/

# Option B: global (works from any directory)
# Find your home-directory project key under ~/.claude/projects/
# It is typically: -Users-<username>
mkdir -p ~/.claude/projects/-Users-$(whoami)/commands
cp claude-skills/paper-firehose.md ~/.claude/projects/-Users-$(whoami)/commands/
```

You can install in both locations — Claude Code will pick up whichever matches the current session.

### Usage

Type `/paper-firehose` in a Claude Code session. With no arguments it shows a status summary and offers next actions. You can also pass a request directly:

```
/paper-firehose                              # status + offer next actions
/paper-firehose what papers came in today?   # show today's pipeline results
/paper-firehose papers about graphene STM    # search history DB with semantic ranking
/paper-firehose run the pipeline             # run filter -> rank -> abstracts
/paper-firehose summarize paper #3           # Full-text summary (arXiv only, needs OPENAI_API_KEY)
```

### What it does

- Checks pipeline freshness via `status --json`
- Offers to run `filter -> rank -> abstracts` if data is stale
- Searches the history database (25k+ matched entries) using keyword + semantic reranking
- Presents results with titles, scores, dates, journals, and links
- Supports drill-down ("tell me about #3"), pagination ("show more"), and Paper-QA summaries
- Falls back to the all-feeds database if history returns too few results

## Final notes

- Python 3.11+ recommended. See `pyproject.toml` for dependencies.
- Thank you to arXiv for use of its open access interoperability. This project links to arXiv/publisher pages and does not serve PDFs.

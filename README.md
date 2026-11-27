<div align="center">

<img src="docs/assets/banner.svg" alt="Xinyu — from Discord messages to training-ready datasets" width="100%">

<h3>Export Discord messages. Build context → reply pairs. Validate the dataset before training.</h3>

<p><strong>Xinyu</strong> is a zero-dependency Python CLI that takes Discord messages from export to a curated, reproducible training dataset.</p>

<p>
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&amp;logoColor=white">
  <img alt="Runtime dependencies: 0" src="https://img.shields.io/badge/runtime%20dependencies-0-brightgreen">
  <img alt="57 tests passing" src="https://img.shields.io/badge/tests-57%20passing-brightgreen">
  <img alt="Version 1.3.0" src="https://img.shields.io/badge/version-1.3.0-blue">
  <img alt="Discord API v10" src="https://img.shields.io/badge/Discord%20API-v10-5865F2?logo=discord&amp;logoColor=white">
  <img alt="Output: JSONL" src="https://img.shields.io/badge/output-JSONL-0F172A">
</p>

<p><strong>Jump to:</strong> <a href="#why-xinyu">Why Xinyu</a> · <a href="#at-a-glance">At a glance</a> · <a href="#quick-start">Quick start</a> · <a href="#commands">Commands</a> · <a href="#how-it-works">Pipeline</a> · <a href="#output-formats">Output</a> · <a href="#dataset-quality">Quality</a> · <a href="#privacy-and-security">Security</a> · <a href="#roadmap">Roadmap</a></p>

</div>

> [!WARNING]
> **Use responsibly.** Xinyu uses a Discord **user account token** (self-bot). Discord prohibits automating user accounts, and the account can be suspended. Read-only access is not an exception. Only export your own account or data you have explicit consent to use. Never commit `.env` or `data/`, and never publish raw messages or trained models without consent.

## Why Xinyu

Most scrapers stop at a JSON dump. Xinyu handles the unglamorous parts that decide whether a dataset is usable:

| Principle | What it means in practice |
|---|---|
| **Resumable by design** | JSONL exports survive interruptions, repair a truncated final line, and resume without duplicates. |
| **Group-aware splits** | Reply pairs are split by conversation or channel, so the same exchange does not silently leak into validation. |
| **Auditable datasets** | Every dataset gets a `manifest.json` with source SHA-256, options, split sizes, and summary statistics. |
| **Validated before training** | `stats` and `validate` catch empty rows, duplicate IDs, shared content, placeholder-only messages, and schema mistakes. |
| **Zero runtime dependencies** | Standard library only. No NumPy, pandas, or SDK required to export and prepare data. |
| **Privacy-first defaults** | URLs, invites, emails, mentions, French phone numbers, control characters, and placeholder-only messages are filtered. |

Xinyu **prepares data**; it does not train a model. The outputs are plain JSONL files that work with LoRA/fine-tuning scripts, TRL, Unsloth, Axolotl, or a custom pipeline.

## At a glance

| Metric | Value |
|---|---|
| Runtime dependencies | **0** |
| Python | **3.10+** |
| CLI commands | **8**, including offline `import` and `pairs` |
| Data sources | **Official Discord package (recommended)**; advanced live search and history |
| Live history scope | One guild, all accessible guilds, or DMs; optional all-author history |
| Pair split strategies | **4** — conversation, channel, time, hash |
| Offline tests | **57** |
| Output formats | JSONL + `manifest.json` |
| Current version | **1.3.0** |

## Quick start

### 1. Install

```powershell
git clone https://github.com/lucasskvn/Xinyu.git
cd Xinyu
python -m pip install -e .
```

Without installation, replace `xinyu` with `python -m xinyu` in every command.

### 2. Import your official data package (recommended)

Request your [Discord Data Package](https://support.discord.com/hc/en-us/articles/360004957991-Your-Discord-Data-Package) from Discord's privacy settings. Xinyu can read the ZIP directly or use the extracted directory. No token or network access is needed to import it.

```powershell
xinyu import --input package.zip --output data/messages.jsonl
xinyu validate --input data/messages.jsonl --kind messages
xinyu prepare --input data/messages.jsonl --output data/dataset
xinyu validate --input data/dataset --kind style --strict
```

The package contains **messages sent by your account**, including sent DMs present in the package. It does not include other people's turns. Use it directly for style training; building reply pairs requires a consented multi-author history. `pairs` cannot recover the missing turns from the package alone.

### 3. Build reply pairs offline when you already have multi-author history

```powershell
xinyu pairs --messages data/full-history.jsonl --author-id 123456789 --output data/replies
xinyu stats --input data/replies
xinyu validate --input data/replies --kind pairs --strict
```

Review masked examples before passing the resulting splits to an external trainer. Prefer `--split-by conversation` (the default) when you have at least two conversations. `--split-by hash` can split tiny datasets, but it does not keep conversations together.

### Advanced: live export

Only consider this path after reading the self-bot and consent warnings above. Prefer the official archive whenever it covers your use case. Never collect other participants' messages without their explicit consent.

```powershell
if (-not (Test-Path xinyu/.env)) { Copy-Item xinyu/.env.example xinyu/.env }
notepad xinyu/.env
```

```dotenv
DISCORD_USER_TOKEN=your_token
```

Xinyu looks for `.env` in `xinyu/`, then the current directory, then the project root. The token is never accepted as a command-line argument.

```powershell
xinyu guilds
xinyu export --dm --user-id 123456789 --output data/dms.jsonl
xinyu export --all-guilds --user-id 123456789 --output data/guilds.jsonl
xinyu export --guild-id 987654321 --user-id 123456789 --full-history --output data/full-history.jsonl
```

## Commands

| Command | What it does | Writes |
|---|---|---|
| `xinyu import` | Imports your official Discord data package offline | `data/messages.jsonl` |
| `xinyu export` | Advanced live export by guild scope or DMs | `data/messages.jsonl` |
| `xinyu prepare` | Cleans, deduplicates, and splits a style dataset | `data/dataset/{train,validation}.jsonl` + manifest |
| `xinyu pairs` | Builds context → reply pairs offline from local multi-author history (recommended) | `data/replies/{pairs,train,validation}.jsonl` + manifest |
| `xinyu contexts` | Builds context → reply pairs by re-fetching live Discord context | `data/replies/{pairs,train,validation}.jsonl` + manifest |
| `xinyu stats` | Reports counts, duplicates, lengths, dates, channels, and overlap | stdout |
| `xinyu validate` | Fails on schema errors, duplication, empty rows, or split leakage | stdout, exit code |
| `xinyu guilds` | Lists the account's guilds | stdout |

### `import`

`--input` takes a ZIP or an extracted folder. Xinyu reads CSV or JSON channel files and available metadata without extracting ZIP members. `--output` defaults to `data/messages.jsonl`. `--author-id` supplies your account ID when `account/user.json` is missing it. Unavailable channel or guild IDs use `import`; the channel folder can supply its ID. Use `--resume` on a compatible output to add unseen message IDs atomically.

### `export`

Exports the target account's text messages.

| Option | Purpose |
|---|---|
| `--guild-id`, `--all-guilds`, `--dm` | Choose exactly one: one guild, all accessible guilds, or direct/group DMs |
| `--user-id` | Account whose messages are kept in an author-filtered export |
| `--output` | JSONL file, defaults to `data/messages.jsonl` |
| `--method {search,history}` | A single guild defaults to `search`; DMs, all-guild exports, and full-history mode require `history` |
| `--full-history` | Keep text from all authors, plus `message_reference` when present; requires explicit participant consent |
| `--resume` | Extends an existing export without duplicates |
| `--from-oldest` | With `--resume --method search`: completes history **older than** the oldest known message in the guild |

Live DM rows use `guild_id: "dm"`. Messages without text are skipped. Resume with the same mode, scope, target and output. History resume continues **towards older messages** for existing cursors, not towards newly sent messages. After a complete scan, an author-filtered export can skip the verified older tail using `<output>.history-<guild_id>.json`. Remove the matching checkpoint if permissions changed and more older messages became visible. Full-history scans do not use this shortcut. Keep export files and their state private.

### `pairs`

Reads `--messages` locally (default `data/messages.jsonl`) and builds masked context → reply pairs for `--author-id` (alias `--user-id`). `--window-minutes` limits earlier context to the same channel and time window; `--max-context` limits the number of messages before consecutive turns from the same author are grouped. The default split keeps sessions together, including sessions crossing midnight. Use a fresh `--output` directory (default `data/replies`).

### `contexts`

Builds `context → reply` pairs from an export and the live Discord history.

| Option | Purpose |
|---|---|
| `--messages` | Source export, defaults to `data/messages.jsonl` |
| `--output` | Output directory, defaults to `data/replies` |
| `--user-id` | Account whose replies are collected |
| `--limit` | Number of messages to inspect |
| `--window-minutes` | Context window before the reply |
| `--max-context` | Number of context messages |
| `--min-reply-chars` | Minimum reply length |
| `--max-reply-chars` | Maximum reply length, `0` for no limit |
| `--max-line-chars` | Maximum characters per context line, default `200` |
| `--max-context-chars` | Maximum total context characters, `0` for no limit |
| `--min-context-messages` | Minimum number of context lines |
| `--dedupe {exact,none}` | Drop duplicate pairs by normalized context + reply, default `exact` |
| `--split-by {conversation,channel,time,hash}` | Split strategy, default `conversation` |
| `--validation-fraction` | Validation share, default `0.1` |
| `--seed` | Seed for deterministic grouping and hashing |
| `--references-only` | Keep only replies to a quoted message |
| `--resume` | Adds pairs without redoing previous ones |

System messages and bots are excluded from context. A target is skipped when its real author does not match `--user-id`; recent exports include `author_id`, so those rows are filtered before the API call.

### `prepare`

Masks PII, filters and deduplicates text, and writes a style dataset. Use an import or an author-filtered export for one person's style, not a multi-author history.

| Option | Purpose |
|---|---|
| `--input` | Source export, defaults to `data/messages.jsonl` |
| `--output` | Output directory, defaults to `data/dataset` |
| `--validation-fraction` | Validation share, default `0.1` |
| `--dedupe {exact,none}` | Drop duplicate texts, default `exact` when no cap is set |
| `--profile {strict,loose}` | `strict` preserves the existing placeholder filter; `loose` keeps all non-empty cleaned text, including placeholder-only rows. Short genuine text such as `mdr`, `ok` and `gg` is accepted in both. |
| `--max-repeats N` | Replace deduplication with a cap on normalized text. Identical texts stay in one split; the validation fraction applies to distinct texts. |
| `--split-by {time,hash}` | Split strategy, default `time` |
| `--seed` | Seed for deterministic hash splits |

### `stats`

```powershell
xinyu stats --input data/messages.jsonl
xinyu stats --input data/replies --json
```

Prints record counts, duplicate IDs/contents, empty and placeholder-only values, length percentiles, date range, channels, authors, top channels, and train/validation overlap. It accepts a single JSONL file or a dataset directory.

Example output from a synthetic export:

```text
Xinyu stats — data/messages.jsonl (messages)
[input]
  records: 4
  unique ids: 4 (duplicates: 0)
  duplicate contents: 1
  empty contents: 0
  placeholder-only: 1
  length: min=5 p50=7 p90=7 p99=7 max=7
  dates: 2024-01-01T00:00:00+00:00 -> 2024-01-04T00:00:00+00:00
  channels: 2; authors: 1
  top channels: 10=2, 20=2
```

### `validate`

```powershell
xinyu validate --input data/dataset --kind style
xinyu validate --input data/replies --kind pairs --strict
```

Checks required fields, types, duplicate IDs, duplicate content keys, empty values, placeholder-only values, empty splits, and content overlap between train and validation. `--strict` fails on warnings; `--json` prints the full report. The command exits with status `1` when validation fails.

Validate raw imported/exported JSONL as `messages`, then validate the prepared style splits as `style` or reply splits as `pairs`. For capped style datasets, validate the directory with its manifest so `validate` can check the configured per-text cap. `stats` still reports repetitions, and shared content across splits is still an error for style and pair datasets. The `loose` profile can produce placeholder-only rows, which remain warnings and fail `--strict`.

### `guilds`

```powershell
xinyu guilds
```

Lists the account's guilds with their IDs, to find a `--guild-id`.

## How it works

```mermaid
flowchart LR
    A["Official Discord package"] --> I["import (offline)"]
    I --> M[("messages.jsonl")]
    D["Discord API"] -->|"advanced live export"| E["export"]
    E --> M[("messages.jsonl")]
    M --> P["prepare"]
    M --> C["contexts (live alternative)"]
    E -->|"full history"| H[("local multi-author JSONL")]
    H --> O["pairs (offline)"]
    C -->|"around target"| D
    P --> S[("style dataset")]
    C --> R[("context → reply pairs")]
    O --> R
    S --> V{"stats / validate"}
    R --> V
    V -->|"OK"| T["LoRA / fine-tuning"]
    V -.->|"issues"| M
```

The source JSONL is not modified by `prepare`, `pairs`, or `contexts`. They produce new datasets with their own manifests. `stats` and `validate` only read.

## Output formats

### Export record

```json
{"id":"...","guild_id":"...","channel_id":"...","author_id":"...","created_at":"2024-01-01T12:00:00+00:00","content":"..."}
```

Older exports without `guild_id` or `author_id` remain readable by the existing pipeline. `contexts` can check the author through the API; offline `pairs` requires author IDs. Full-history rows may also contain a `message_reference` object.

### Style dataset

```json
{"text":"..."}
```

### Context → reply pair

```json
{"id":"...","channel_id":"...","conversation":"...","created_at":"...","context":"Moi : ...\nAmi : ...","reply":"..."}
```

### Dataset manifest

`prepare`, `pairs`, and `contexts` write `manifest.json` next to the splits:

```text
schema          manifest format version
tool            Xinyu name and version
generated_at    UTC timestamp
kind            style or pairs
source          file name, SHA-256, byte size
splits          train / validation sizes
options         dedupe, split strategy, filters, seed
stats           duplicate, length, date, channel, and author summaries
```

The manifest contains no raw messages.

## Dataset quality

| Check | `stats` | `validate` | Notes |
|---|---|---|---|
| Required fields and types | — | Yes | Fails on missing or non-string text fields |
| Duplicate IDs | Yes | Yes | IDs must be unique |
| Duplicate content | Yes | Yes | Exact after Unicode/whitespace normalization |
| Empty text | Yes | Yes | Empty replies/contexts are errors |
| Placeholder-only text | Yes | Yes | Warning; `--strict` makes it fatal |
| Train/validation overlap | Yes | Yes | Shared IDs and normalized content keys |
| Length distribution | Yes | — | min / p50 / p90 / p99 / max |
| Empty splits | — | Yes | A dataset with no validation rows fails |
| Source provenance | — | — | `manifest.json` stores source SHA-256 |

`--dedupe exact` is exact normalization (NFKC + collapsed whitespace), **not** near-duplicate detection. For semantic deduplication, add a separate MinHash/embedding pass.

## Split strategies

| Strategy | Groups | Best for |
|---|---|---|
| `time` | Chronological rows | Style datasets; future holdout |
| `conversation` | Channel + session (`pairs`) or channel + date (`contexts`) | Reply pairs; keeps a conversation in one split |
| `channel` | Channel ID | Strict separation by channel |
| `hash` | Per-record hash + seed | Tiny datasets; deterministic split |

`conversation` and `channel` require at least two groups. If a dataset has only one conversation, `contexts` stops with a clear message; rebuild with `--split-by hash` or add more conversations.

## Export methods

| | `search` | `history` |
|---|---|---|
| How it works | Discord search filtered by author | Walks every accessible channel and thread |
| Speed | Fast | Slow |
| Coverage | Indexed target messages only | Every accessible text message from the target account |
| Resume | `--resume`, optionally `--from-oldest` | `--resume` per channel cursor |
| Best for | Large guilds, quick iteration | Exhaustive exports, unindexed messages |

Search can lag while Discord indexes a guild. If search is unavailable, retry later or switch to `--method history`.

## Privacy and security

- **Token handling:** read from `.env` or the environment only; never from a command-line argument. `.env` is gitignored.
- **Local processing:** the only network calls are to the Discord API. No analytics, no upload, no LLM calls.
- **Masking:** URLs, Discord invites, emails, mentions, French phone numbers, zero-width characters, and control characters are replaced.
- **Not a guarantee:** masking is best-effort. Review outputs for names, addresses, foreign numbers, secrets, and quoted text before training or sharing.
- **Consent:** exporting other people's messages and training on them requires their consent and may be restricted by law.
- **Manifest hygiene:** manifests store source names and hashes, not message content.
- **Validation first:** run `xinyu validate --strict` before handing a dataset to a trainer.

**Discord terms:** self-bot automation is against Discord's terms, even for read-only access. The bot-token mode is not implemented yet. Prefer a compliant bot for production use, and treat this tool as a personal, consent-based export utility.

## Limits

- The official package includes only your own sent messages, not the other side of a conversation.
- Attachments and embeds without text are not exported as text.
- Deleted messages and inaccessible channels are missing; the REST API cannot recover past deletions.
- Search depends on Discord's message index and may lag.
- `contexts` re-fetches context from the live API; deleted context cannot be rebuilt from the target's export alone.
- `--full-history` covers only text Discord makes accessible to the account; no live mode can guarantee complete coverage.
- `--dedupe exact` does not detect paraphrases or near-duplicates.
- A user token can be revoked or lead to account sanctions.
- Xinyu does not train, evaluate, or host a model.

## Roadmap

- [x] Resumable JSONL export with tail repair
- [x] `search` and `history` export modes
- [x] Official package import, live DM and multi-guild history, offline pairs
- [x] Context → reply pair construction
- [x] PII masking and placeholder filtering
- [x] Dataset manifests with source SHA-256
- [x] `stats` and `validate` quality gate
- [x] Exact deduplication and four split strategies
- [x] Atomic dataset writes
- [x] English documentation and installable `xinyu` command
- [ ] Bot-token mode (`--auth bot`)
- [ ] `chat` / `sharegpt` export formats
- [ ] `xinyu doctor` token and permission checks
- [ ] Incremental `xinyu sync` with a state file
- [ ] Attachment and embed metadata
- [ ] Config file for repeatable runs
- [ ] CI matrix (Windows/Linux, Python 3.10–3.12)
- [ ] Pluggable redaction rules

## Development

```text
xinyu/
  api.py        minimal Discord HTTP client
  export.py     search/history export and resume
  import_package.py  official Discord package import
  contexts.py   live context -> reply pair construction
  pairs.py      offline context -> reply pair construction
  prepare.py    style dataset preparation
  dataset.py    stats, validation, dedupe, splits, manifests
  jsonl.py      robust JSONL and atomic JSON writes
  text.py       masking and text cleanup
  env.py        .env loading
  cli.py        argparse command line
  tests/
```

Run the suite from the repository root:

```powershell
python -m unittest discover -s xinyu/tests -t .
```

The tests use fake Discord API objects and temporary files; they need no token and make no network calls.

```powershell
python -m unittest discover -s xinyu/tests -t . -v
python -m xinyu --help
python -m xinyu stats --help
python -m xinyu validate --help
```

## FAQ

**Does Xinyu train the model?**
No. It exports, curates, and validates data. Training is external.

**Can I use a bot token?**
Not yet. The current implementation uses a user token. Bot-token mode is on the roadmap.

**Can it recover deleted messages?**
No. The REST API does not expose past deletions.

**Why two dataset formats?**
`prepare` produces one text sample per line for style adaptation. `pairs` and `contexts` produce prompt-like context → reply pairs for response fine-tuning.

**Why does `contexts` refuse a split?**
`conversation` and `channel` splits require at least two groups to keep train and validation separate. Use `--split-by hash` for tiny datasets.

**How do I know a dataset is safe to train on?**
Run `xinyu stats` for an overview and `xinyu validate --strict` for a blocking quality gate. Then review a sample manually; masking is not perfect.

**Why JSONL?**
It streams, appends, diffs, and survives interruptions better than a single large JSON array.

## Publishing

The repository is installable with `python -m pip install .` and exposes the `xinyu` command. Keep `pyproject.toml`, `README.md`, `docs/`, and the `xinyu/` package together. Keep `.env`, `data/`, and exported messages out of Git.

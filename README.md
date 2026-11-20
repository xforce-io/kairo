# kairo

English | [简体中文](README.zh-CN.md)

> A step-driven incremental knowledge-construction engine — register a Ref (事项包), run a `step`, and knowledge grows one notch.

Turns the manual chain of "recording → transcription → minutes → understanding/judgment" into a `step`-driven incremental knowledge-construction engine. It upholds engineering discipline (traceable; derivatives are regenerable) and is an incremental construction system that **orchestrates LLMs**.

## Core mental model

One `kairo step` topples the dominoes all the way down: `add` a file or directory as one Ref (matter package: several forms, at most one digest) → ASR/doc2text → Digest (dense memory minutes = this Ref's memory) → Compose (incrementally synthesize into `understanding.md`). Like `make`: it doesn't run commands, it **reconciles** toward the state declared in the constitution, running until convergence.

> **Readable full-text prose (optional, [#33](https://github.com/xforce-io/kairo/issues/33) / [#60](https://github.com/xforce-io/kairo/issues/60))**: raw ASR is noisy (no punctuation, colloquial, homophone errors) and hard to read through. A normalized readable full text `prose.md` can be produced as a **human-reading archive** — punctuation, paragraphing, fixes, less filler. It is **for human reading only and never enters the digest path** (digest always from raw `transcript`). Off by default; set `pipeline.normalize.enabled: true` for batch generation on `step`, or generate on demand via Web (“Generate readable prose”) / `kairo prose <ref_id>`. Only machine-derived transcriptions (`origin≠added`); human text and corpus are untouched.

## Installation

```bash
# Global CLI (requires uv, Python ≥ 3.11)
uv tool install git+https://github.com/xforce-io/kairo.git
# Web Console extra:
# uv tool install 'git+https://github.com/xforce-io/kairo.git[web]'

kairo doctor     # PATH / provider / ASR / skill
kairo connect    # hang the operator skill onto local Claude / Cursor / Codex / Pi
```

Developers working in a checkout: `uv tool install .` or `uv run kairo --help`.

### Production binary and PATH

Seat scripts, `run.sh`, and systemd units should pin the uv-tool binary. Do not rely on whichever `kairo` is first on `PATH`.

Recommended pin after `uv tool install` (verifiable absolute path):

```bash
$HOME/.local/bin/kairo
# typical Linux seat:
/home/you/.local/bin/kairo --help
/home/you/.local/bin/kairo run --help   # must list --ref
```

Anti-example: a thin or old `kairo` earlier on `PATH` (for example `/usr/local/bin/kairo` or a leftover Desktop wrapper) that has no `--ref`. Bare `kairo run` from that binary can start a full-topic mutation, overlap a live job, and look like a false failure. Do not change upstream Desktop to paper over this — pin `$HOME/.local/bin/kairo` (or the absolute path above) in the script.

Same serve root: only one mutating `kairo run` (`--ref` or `--all`) may run at a time. A second instance exits non-zero and prints occupancy (pid / started / target) on stderr; it does not kill the first.

Audio transcription depends on a local whisper — see "Local ASR configuration" below.

## Quick start

```bash
kairo init "My research topic"            # initialize the current directory as a Topic + default constitution
kairo add recording.m4a                   # register a path pointer (stream/observation by default)
kairo add recording.m4a --copy            # copy into Topic first, then register
kairo add ./meeting-folder                # directory → one multi-form Ref (audio/docs/images inside)
kairo add report.docx                     # binary sources (docx/pptx/xlsx/pdf) auto-convert to source_text
kairo add whitepaper.md --corpus          # register as corpus/baseline (authoritative reference material)
kairo step                                # reconcile to convergence: ASR/doc2text → Digest → Compose (prose alongside when normalize is on)
kairo status                              # see the fold status of each reference / document

# Register global Ref into Topic (Tag must exist first)
kairo tag create alpha                    # create Tag (same as Topic name)
kairo add meeting-audio.m4a --topic alpha --copy  # register as global Ref and add to Topic
cd alpha && kairo step                    # step in Topic directory

# Attach form to existing Ref
kairo add screenshot.png --to <ref_id> --copy    # append form to existing Ref
```

Produces `understanding.md` (neutral facts). An existing `assessment.md` on disk, if any, is frozen and no longer folded.

## Commands

| Command | Purpose |
| --- | --- |
| `init` | Initialize the **current directory** as a Topic + default constitution |
| `list` | List Topics under a serve root (`--json`; root defaults to `KAIRO_SERVE_ROOT` or cwd) [#95](https://github.com/xforce-io/kairo/issues/95) |
| `new` | Create a Topic directory under the serve root and `init` it (Web create parity; Tag must exist first) |
| `rm` | Delete a Topic under the serve root (`--yes` skips confirm; root glossary kept) |
| `add` | Register Ref: new Ref (optional `--topic <slug>` to join Topic) or `--to <id>` attach form (path pointer by default; `--copy` materializes; `--corpus` marks baseline; `--occurred YYYY-MM-DD` sets occurred date) |
| `tag create` | Create Tag (must create Tag before new Topic) |
| `tag add` | Add Tag to Ref (Topic includes Refs via include_tags) |
| `include set` | Set Topic's include rules (Ref becomes member if it matches any Tag) |
| `title` | Rename a reference's display title (id / directory unchanged) |
| `occurred` | Set or clear a reference's occurred date (`--clear`; does not change id or run step) |
| `timeline` | List fold observations across Topics by occurred date (`--day` / `--recent` list alias / `--json`) |
| `step` | Run the reconciliation loop to convergence (in Topic directory; material-capable auto provider; selection details below) |
| `run` | Process one material (`--ref`); refuse if another mutating `kairo run` occupies the same serve root |
| `re-step` | Force recompute (document-level = full re-synthesis, dropping manual edits) |
| `retry-ref` | Clear derived products for one reference and re-run |
| `rm-ref` | Permanently delete a reference |
| `prose` | Generate readable archive `prose.md` for one reference |
| `accept` | Accept manual edits, pin as the new baseline, clear `blocked: manual-edit` |
| `status` | List references / fold status of each document |
| `knowledge` | Knowledge `list` / `add` / `rm` (`--scope workspace\|global`) |
| `glossary` | Compatibility alias for `knowledge` |
| `index` | Regenerate the `references/MEETINGS.md` navigation index |
| `history` | List version snapshots |
| `rollback` | Roll a document back to a version |
| `diff` | Working-state vs versioned-document diff (built in, no git needed) |
| `serve` | Start the local Web Console |
| `doctor` | Machine check: provider / ASR / skill mount |
| `connect` | Install the operator skill into local coding agents |

## Core concepts

- **constitution.yaml**: this Topic's constitution — the mental model and protocol (stream/corpus, fold, extension→role, conversion declarations) are all declared here; the engine hardcodes none of it.
- **stream (observation) / corpus (baseline)**: the epistemic classification of a reference. A stream is folded into `understanding.md` one by one; a corpus is a read-only reference layer for the agent — not digested, not in the fold loop — and corrects proper nouns/terminology against the baseline when it conflicts with observations.
- **Synthesis output**: `understanding.md` (fact layer), capped at 20,000 Unicode characters, automatically compacted toward 12,000 during ordinary processing. New digests are processed in batches of up to 24,000 characters and 16 items (an oversized single digest gets its own batch). Each successful batch commits its fold progress; an oversized candidate gets at most one budget revision. Historical details remain in digests; failures preserve the last successful version. Digest/Compose grant reads through a materials catalog instead of putting source text in the prompt.
- **Convergence**: `step` is like `make` — it reconciles toward the state declared in the constitution, judging staleness by content hash, running until no further progress is made.
- **Binary ingestion** ([#15](https://github.com/xforce-io/kairo/issues/15)): `add file.docx` (docx/pptx/xlsx/pdf) goes through `doc2text` (in-process conversion via [markitdown](https://github.com/microsoft/markitdown)) to produce `source_text`, isomorphic to ASR (`audio→transcript` ↔ `binary→source_text`), with zero downstream changes; xlsx converts to GFM tables, preserving header semantics. No machine configuration needed (markitdown is a project dependency). Stream-type processing only; corpus binaries are not converted (the baseline is read directly, read-only, not derived).
- **blocked states**: source/conversion reasons (`no-asr`, `asr-failed`, `convert-failed`, `missing-source`), `manual-edit`, `provider-failed`, Compose protections (`compose-degraded`, `compose-provenance-invalid`, `compose-migration-required`, `compose-over-budget`), and the digest shrink guard (`digest-degraded`). Provider failures and understanding capacity failures can be retried with ordinary Run; legacy capacity blocks no longer require repeated manual re-step. Manual edits, invalid provenance and shrink protection still require review. Ordinary Run does not clear `digest-degraded`. Failed candidates preserve the previous document or digest. Oversized legacy `compose-degraded` is observed and recovered as `compose-migration-required`.

## Domain knowledge

`constitution.yaml` can declare `knowledge` entries that retain canonical naming while adding status, scope, tags and optional one-way sources. Only confirmed entries that exactly match current material are injected into Digest / Compose / Normalize, under a deterministic budget; they remain reference context and never replace material evidence. `glossary` remains a compatible CLI and file migration path, not a second authority.

```yaml
knowledge:
  version: 2
  entries:
    - id: ke-example
      title: 北港系统
      description: 本项目所研究的系统
      aliases: [{value: 北港, auto_match: true}]
      status: confirmed
      scope: workspace
      created_at: "2026-08-29T00:00:00+00:00"
      updated_at: "2026-08-29T00:00:00+00:00"
```

Knowledge context applies in the **normalize / digest / compose stages**; ASR transcription itself is unaffected. After editing knowledge for an already-generated reference, run `kairo re-step <id>` to regenerate the digest. Global entries live in `<serve-root>/glossary.yaml` as a v2 document and are managed at `/knowledge`; a workspace may override a title locally. Machine `~/.config/kairo/glossary.yaml` is not part of the effective knowledge set.

`glossary` remains a v1-compatible CLI/file projection; `knowledge` is its equivalent v2-facing command. Reads never migrate files. A write or explicit migration converts legacy entries atomically into the single v2 authority, and a confirmed workspace entry can be submitted for global review while preserving its stable `ke-*` id and all optional one-way sources.

## Local ASR configuration

The audio-transcription command is **machine-specific** and is not written into the shared `constitution.yaml` (which only declares `backend: whisper`). Configure it once on the local machine, after which any workspace's `kairo add audio && kairo step` transcribes automatically (Issue [#26](https://github.com/xforce-io/kairo/issues/26)).

`~/.config/kairo/config.toml`, sectioned by the transform's `backend` name (`[asr.<backend>]`):

```toml
[asr.whisper]
cmd = "mlx_whisper {input} --model mlx-community/whisper-large-v3-turbo --language zh -f srt -o {outdir} --output-name {stem}"
origin = "whisper:large-v3-turbo"
```

Listen-read synchronization needs an SRT timeline. Existing `-f txt` configurations still transcribe, but show text without playback highlighting. After switching to `-f srt`, run `kairo re-step <reference-id>` to regenerate an existing transcript.

`kairo step` looks up the matching section by the transform's `backend` in `constitution.yaml` (default `whisper`) — so one machine can host multiple backends (`[asr.whisper]`, `[asr.xxx]`), routed by the workspace's declared backend. Placeholders: `{input}` audio path, `{outdir}` temp output dir, `{stem}` output name, `{output}`=`{outdir}/{stem}.txt`. If the template contains any output placeholder → kairo reads the transcription from the output file; otherwise it captures stdout. Environment variables `KAIRO_ASR_CMD` (and `KAIRO_ASR_ORIGIN`) override globally. Command failure → `blocked: asr-failed` (a fake transcription is never written); no matching config → `blocked: no-asr`.

## Local LLM endpoint configuration

Kairo can use a machine-local OpenAI-compatible Chat Completions endpoint as the default real provider. This stays outside `constitution.yaml`; credentials are read from the environment.

`~/.config/kairo/config.toml`:

```toml
[provider.openai]
base_url_env = "OPENAI_API_BASE"
model_env = "OPENAI_MODEL"
api_key_env = "OPENAI_API_KEY"

[provider.codex]
model = "gpt-5.6-terra"
reasoning_effort = "medium"

[provider.droid]
# omit model / reasoning_effort to follow Droid's own defaults
model = "custom:deepseek-v4-flash-0"
reasoning_effort = "low"

[agent]
timeout_s = 1800
https_proxy = "http://127.0.0.1:6478"
no_proxy = "localhost,127.0.0.1,::1"
```

`[provider.codex] model` is passed to `codex exec -m`, so kairo run/step uses that model instead of the default in `~/.codex/config.toml`. Omit it to leave `-m` unset. `reasoning_effort` is passed as `codex exec -c model_reasoning_effort=…`. `[provider.droid] model` / `reasoning_effort` are passed as `droid exec -m` / `-r`; omit both to leave them unset so digest / compose follow Droid's own defaults (`sessionDefaultSettings` in `~/.factory/settings.json`, `custom:deepseek-v4-flash-0` on this machine). Droid runs with `--auto medium` (`--auto low` was rejected even for writing artifacts) plus `--disable-builtin-skills` so Factory builtin skills do not dilute the artifact contract. `[agent] timeout_s` is the default CLI-agent timeout for digest / compose / other agent calls that do not pass an explicit timeout; omit it to keep 600s. Machine notes after `kairo run --ref` always use `droid` with its own default model (no `-m` / `-r`) and `[agent] note_timeout_s` (default 120s); they do not follow auto/Codex or the digest timeout. `[agent] https_proxy` / `no_proxy` are injected into CLI-agent children (grok/droid/codex/claude) even if the parent serve process has unset proxy variables.

Provider selection order is: `KAIRO_STUB` → explicit `KAIRO_PROVIDER` → auto candidates `codex` CLI → `grok` CLI → `claude` CLI → `droid` CLI → configured `[provider.openai]` → stub. Material-reading commands skip candidates that cannot read the granted catalog, so their effective auto order is Codex → Grok → Claude → Droid → stub; other commands keep the full preference order. Grok reads the staged cwd workset (`--allow Read`); it does not grant extra-cwd directories. A selected provider failure does not trigger cross-provider retry. Set `KAIRO_PROVIDER=openai` / `claude-code` / `grok` / `codex` / `droid` to force a backend (see [#61](https://github.com/xforce-io/kairo/issues/61) / [#153](https://github.com/xforce-io/kairo/issues/153) / [#160](https://github.com/xforce-io/kairo/issues/160) / [#350](https://github.com/xforce-io/kairo/issues/350)).

## Tech stack

Python + uv; an `AgentProvider` seam (`run(config)→artifacts`, backends: stub / grok / droid / openai-compatible / claude-code / codex), no audit. See Issue [#4](https://github.com/xforce-io/kairo/issues/4), [#54](https://github.com/xforce-io/kairo/issues/54), and [#61](https://github.com/xforce-io/kairo/issues/61) for details.

## Web Console (optional)

    uv tool install 'git+https://github.com/xforce-io/kairo.git[web]'
    kairo serve <root directory containing multiple Topics> [--port 8787]

In the browser (default `http://127.0.0.1:8787`, local only), manage the multiple Topics under `root`. The UI is bilingual (English by default; switch to Chinese with the `EN | 中` toggle in the top bar, or via your browser's `Accept-Language`):

- **Dashboard**: lists each Topic (observation/baseline counts, to-step / blocked status); supports **single-field Topic creation** — type a topic to create a directory under `root` and `init` it.
- **Detail page**: the left column splits into `Targets / References (observations) / Corpus`; selecting an item → a persistent metadata column on the right (per-form optional preview, one-click path copy), with a preview canvas in the middle. Forms like transcript / digest preview on click (including `.txt` transcriptions outside the workspace — `.md` is rendered, plain text keeps line breaks); the top bar returns to the dashboard.
- **Run**: trigger `step` from the UI and watch the progress log live.

## Agent skill (optional)

The operator skill lives at [`skills/kairo/SKILL.md`](skills/kairo/SKILL.md) (same file the wheel ships). After installing the CLI:

```bash
kairo connect
# or, if you already use skills.sh:
npx skills add xforce-io/kairo --skill kairo -g
```

`kairo connect` writes `~/.agents/skills/kairo/` and links it into detected Claude / Cursor / Codex / Pi skill dirs. The skill is **read-first** — pure "what's the status / summarize conclusions" intents must not trigger `step` / `re-step` / `accept` / etc.; raw transcripts are never treated as final conclusions.

## Design & decision trail

The CLI tools are usable (`init`/`add`/`step`/… all ready, 105+ tests). Each feature's design doc is stored by issue number under [`docs/design/`](docs/design) and is the single source of truth for that decision: MVP [#1](https://github.com/xforce-io/kairo/issues/1), AgentProvider [#4](https://github.com/xforce-io/kairo/issues/4), source layering [#13](https://github.com/xforce-io/kairo/issues/13), Web Console i18n [#41](https://github.com/xforce-io/kairo/issues/41), Grok provider [#61](https://github.com/xforce-io/kairo/issues/61), etc.

### 自动 note 诊断与补齐

单条、整 Topic、日历批量和材料重试在有效 stream digest 就绪后确保一条 `generated` note，保留已有 notes 与置顶。失败记录在实际 Ref 目录的 `generated-note.json`，同 digest 不自动反复尝试；运行失败以非零退出，digest 仍保留。

```bash
kairo notes status --topic <topic> --root <serve-root> --json
kairo notes generate <ref-id> --home global --root <serve-root>
kairo notes backfill --topic <topic> --root <serve-root> --json
kairo notes backfill --topic <topic> --root <serve-root> --apply --json
```

backfill 默认只读预览，`--apply` 才补齐；corpus、缺失/空/blocked digest 和已有自动 note 跳过。单项失败继续其它 Ref，并以非零退出。`generate` 只补 note，不重做转写、digest 或理解文档。Topic 左侧逐 Ref 判断：有 notes 展开原预览与有效置顶，无 notes 展示 digest；读取错误仍显示错误。

# adaptive-skill-selector

**Your agent has 500 skills installed and sees almost none of them.**
This Claude Code skill finds the 1–3 that fit the task — in one read-only call, in about a second.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/benchmark-dark.png">
  <img alt="Benchmark: precision@10 0.35 → 0.54, irrelevant entries 87 → 36, ~500 tokens per call" src="assets/benchmark-light.png">
</picture>

## The problem

Install a few plugin marketplaces and Claude Code ends up with hundreds of skills. To keep the context
small, most of them show up as a bare name — `postgresql`, `architecture-patterns`, `e2e-testing-patterns` —
with little or no description. So the agent either:

- guesses from names (and misses the skill that would have helped), or
- never notices that a skill for the task exists at all.

## What it does

```text
$ python3 scripts/index_and_match.py "FastAPI API with PostgreSQL and Playwright tests"

find: "FastAPI API with PostgreSQL and Playwright tests" | testing-qa, coding-backend, database-data | 492 skills | 1.04 s
READY — invoke with the Skill tool (name as below):
  developer-essentials:e2e-testing-patterns — Master end-to-end testing with Playwright and Cypress ...
  backend-development:api-design-principles — Master REST and GraphQL API design principles ...
  python-development:python-testing-patterns — Implement comprehensive testing strategies with pytest ...
  agent-skills:test-driven-development — Drives development with tests using the red-green-refactor loop ...
TO INSTALL — --install <name> (a new skill may only become visible in a new session;
  for one-off use, just read its SKILL.md):
  fastapi-app [plugins] — Bootstrap a new FastAPI backend with async SQLAlchemy 2.0, asyncpg, Alembic ...
    SKILL.md: ~/.claude/plugins/marketplaces/.../skills/fastapi-app/SKILL.md
MCP:
  playwright — available — load: ToolSearch "playwright"
```

- **Indexes everything you have:** `~/.claude/skills`, project `.claude/skills`, every installed plugin
  (newest version only — old plugin caches are deduplicated), an optional `~/skills-vault`, optional GitHub repos.
- **Ranks by meaning, not by name:** BM25 over name + description + body, rarity-weighted direct hits,
  a category gate (12 categories) and a PL↔EN synonym map, so `"testami"` still finds `pytest`.
- **Tells the agent how to use each hit:** exact `plugin:skill` name for the Skill tool if it's already
  loaded, a `SKILL.md` path if it isn't, `ToolSearch` hint for MCP servers.
- **Says "nothing fits" when nothing fits** instead of padding the list with loose matches.
- **No dependencies.** Python 3.9+ standard library. The index is cached and refreshes when a `SKILL.md` changes.

## Install

```bash
git clone https://github.com/<you>/adaptive-skill-selector ~/.claude/skills/adaptive-skill-selector
```

Start a new Claude Code session. That's it — the skill's description tells Claude when to call it
(big skill library, new project or phase, unsure whether a skill exists).

Try it by hand:

```bash
python3 ~/.claude/skills/adaptive-skill-selector/scripts/index_and_match.py "docker compose deploy on a VPS"
```

(Windows: `py -3 %USERPROFILE%\.claude\skills\adaptive-skill-selector\scripts\index_and_match.py "..."`)

## Benchmark

8 real tasks (6 in English, 2 in Polish) on a real library of **~490 skills** from ~40 plugins.
Relevance rule fixed before running: a skill counts as relevant if its name or description explicitly
names a key technology of the task. Everything below is reproduced by `python3 bench/bench.py`.

| Variant | P@10 ↑ | Coverage ↑ | Irrelevant entries ↓ | Duplicates ↓ | Tokens / call ↓ | Time |
|---|---|---|---|---|---|---|
| Names only (no skill) | 0.35 | 0.50 | 87 | 0 | 0 | – |
| `--briefing` (long catalog) | **0.57** | **0.64** | 106 | 0 | ~1,040 | 1.6 s |
| **`find` (default)** | 0.54 | 0.46 | **36** | **0** | **~500** | 1.7 s |

Honest reading:

- `find` is tuned for **precision**: P@10 goes from 0.35 to 0.54 (+54%) with 2.4× fewer irrelevant
  entries, for ~500 tokens per call. It returns a short list on purpose, so its coverage is about the
  same as the names-only baseline.
- When you want *everything* related (planning a whole project), use `--briefing`: best precision and
  coverage, but a longer list.
- Where it loses: on one task (Next.js + Tailwind) names alone did slightly better (0.60 vs 0.50),
  because those skills are literally named after the technology.
- An earlier version of this skill dumped ~2,200 tokens per call with 40 duplicate plugin versions on
  the same library; that is why the current one deduplicates plugin versions and gates by category.

**Run it on your own library** (read-only):

```bash
python3 bench/bench.py              # summary table
python3 bench/bench.py --json       # per-task details
```

Edit `bench/tasks.json` to use your own tasks and key terms.

## Beyond `find`

| Command | What it does |
|---|---|
| `--briefing "task"` | Longer catalog grouped by category, with ready `--swap` templates |
| `--install a b` | Copy skills into the project's `.claude/skills` |
| `--swap a b` | Replace the previous managed set (transactional — rolls back on failure) |
| `--cleanup` | Remove only the skills this tool installed |
| `mcp_manager.py --mcp-install / --mcp-swap / --mcp-cleanup` | Same for project MCP servers in `./.mcp.json` |
| `--update-vault` | Pull newer versions of vault skills that have a GitHub/plugin source |
| `--dry-run` | Preview any of the above without writing anything |

Safety guarantees:

- `find`, `--briefing` and `--list-categories` never write anything.
- Every write command validates **all** names first. A typo changes nothing and gets a
  *Did you mean …?* suggestion.
- Hand-made project skills and hand-written `.mcp.json` entries are never overwritten without `--force`.
- `./.mcp.json` is added to `.gitignore` automatically (it may hold secrets); secrets are never printed.
- `~/.claude.json` is only changed by the explicit `--prune-global-mcp`, after writing a `.bak` copy.

## FAQ

**Does it keep my skills up to date?**
Plugin skills are updated by Claude Code's plugin system; the index notices new versions on the next call
(it re-reads any `SKILL.md` whose modification time changed) and always prefers the active plugin version.
Skills you keep in `~/skills-vault` are updated with `--update-vault` if they came from GitHub or a plugin;
hand-made skills have no upstream to update from.

**Does it send anything over the network?**
No. Only the optional `github_repos` in `config.json` (disabled by default) and `--update-vault` fetch from GitHub.

**Why not just a vector database?**
For a few hundred short documents, BM25 + synonyms + category gating is instant, dependency-free and
explainable, with no model download or API key. Embeddings could be added later as an optional re-ranker.

## Configuration

`config.json`: library locations (`local_vaults`), optional GitHub repos, categories, list sizes and
quality thresholds, and the whitelist of skills `--sync` must never move.

## License

MIT — see [LICENSE](LICENSE).

# Known issues and open work

Everything that is left, skipped, not verified, or known to be weak. Fixed items move to the bottom.

## Gaps

- **Plugins synced from claude.ai are invisible.** Plugins that Claude Code gets from the claude.ai account
  (e.g. `ci-optimizer`) are not on disk under `~/.claude/plugins` and are not listed in
  `installed_plugins.json`, so the index never sees them and `find` cannot suggest them. Found 2026-12-04.
  Possible fix: read the session's own skill list when the agent passes it in (e.g. `--known-skills <file>`),
  or whatever local cache Claude Code keeps for synced plugins, if any.
- **No "updates available" signal.** `--update-vault` only updates vault skills that have a GitHub/plugin
  source, and only when run by hand. Skills imported locally have no upstream. `find` does not say when a
  newer version exists.
- **First run is slow.** Building the index takes ~15 s on ~500 skills (then ~1 s). After a plugin update of
  this skill itself, the cache lives in the new plugin folder and is rebuilt.

## Quality

- **Coverage of `find` ≈ names-only baseline** (0.46 vs 0.50 in the benchmark). It is precision-first by design;
  `--briefing` is the high-coverage mode.
- **Names win on literally-named skills.** Next.js + Tailwind task: names-only P@10 0.60 vs `find` 0.50.
- **Loose matches can score high.** E.g. `constraint-driven-development` ranked 3rd for an English FastAPI
  query. Since 1.0.0 explicit matches are listed before loose ones, but the scoring cause is not fixed.

## Benchmark limits

- Relevance is a keyword rule (name/description mentions a key term), not human judgement.
- Only 8 tasks, measured on one person's library (~490 skills). Other libraries will give other numbers.
- The "v1" numbers mentioned in the README come from an older version on a different task set and are not
  reproducible with `bench/bench.py`.

## Not verified

- macOS / Linux: never run there (developed and tested on Windows 11, Python 3.12).
- Manual install commands from the README (macOS/Linux, Windows PowerShell) were not executed; only the plugin
  install (`claude plugin marketplace add` + `install`, from a local path and from GitHub) was tested, in an
  isolated config dir.
- That Claude actually picks the skill on its own in a real session after a plugin install (description
  triggering) was not tested.
- Not exercised live in the 1.0.0 round: `--sync`, `--update-vault`, GitHub repo indexing (`github_repos`),
  `--prune-global-mcp` without `--dry-run`.

## Engineering

- No automated tests and no CI in this repo.
- The plugin installs the whole repo (`source: "./"`), so `bench/` and `assets/` are copied too (~250 KB).
- The author's personal copy prints Polish output and is a separate fork; fixes have to be applied to both.

## Fixed

- 2026-12-03 — `find` lists explicit matches before loose ones (P@10 0.51 → 0.54).

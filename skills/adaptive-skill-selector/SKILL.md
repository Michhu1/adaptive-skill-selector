---
name: adaptive-skill-selector
description: >-
  Fast (1 call, ~1 s, read-only) lookup of which skills and MCP servers from a large library fit the
  current task, with the exact name to pass to the Skill tool. Use when the available-skills list shows
  mostly bare names (hundreds of plugin skills), when starting a new project or a big phase, or when
  unsure whether a skill exists for the topic. Do not use for small questions or when the right skill
  is obvious from its name.
allowed-tools: Bash, Read
---

# Adaptive Skill Selector

## Main use — `find` (enough 90% of the time)

```bash
python3 "<SKILL_DIR>/scripts/index_and_match.py" "task description"
```

- `SKILL_DIR` = the directory from the "Base directory for this skill" header. On Windows use `py -3`
  (or `python`).
- Run it in the project directory (project skills in `.claude/skills` are included).
- Read-only: writes nothing, moves nothing. Safe to call at any time.
- The task description can be in English or Polish. If results are weak, rephrase with English keywords.

Output:
- **READY** — skills already loaded in this session. Invoke them with the Skill tool using exactly the
  printed name (e.g. `database-design:postgresql`). Do not install them.
- **TO INSTALL** — skills from the vault or from plugins that are not enabled. For one-off use just `Read`
  the printed `SKILL.md` and follow it. Install (`--install`) only when the project will need it long-term.
- **MCP** — "available / from an enabled plugin" means the tools already exist: load them with
  `ToolSearch "<name>"`. "In vault" needs `--mcp-install` and a session reload (tell the user).
- `(loose)` next to an entry = the skill does not explicitly cover the topic. A **NOTE** line = the library
  has no skill for this topic — work without one; don't stretch loose matches.
- Pick the 1–3 best entries, not all of them.

Options: `--top N` (default 8 ready), `--json` (machine output), `--min-quality 0` (include very short
skills), `--no-cache` (rebuild the index).

## When the user wants a skill set in the project

Copies skills into the project's `.claude/skills/`. Add `--dry-run` to any command to preview.

```bash
# Add (safe for parallel sub-agents too)
python3 "<SKILL_DIR>/scripts/index_and_match.py" --install fastapi-postgres-backend --target .claude/skills
# Replace the previous managed set (phase change; main agent only, never a sub-agent)
python3 "<SKILL_DIR>/scripts/index_and_match.py" --swap fastapi-postgres-backend e2e-testing-patterns --target .claude/skills
# Remove all managed skills
python3 "<SKILL_DIR>/scripts/index_and_match.py" --cleanup --target .claude/skills
```

- All names are validated first. A bad name = nothing changes, and the error suggests "Did you mean: …?".
- If `--swap` fails halfway, the previous set is restored. Hand-made project skills are untouched
  unless you pass `--force`.
- Accepted specs: a name, `source/name`, a folder path, or `github:owner/repo/path`.

## Project MCP servers (`./.mcp.json`)

```bash
python3 "<SKILL_DIR>/scripts/mcp_manager.py" --mcp-install <name> --target .claude/skills   # add
python3 "<SKILL_DIR>/scripts/mcp_manager.py" --mcp-swap <n1> <n2> --target .claude/skills   # replace managed
python3 "<SKILL_DIR>/scripts/mcp_manager.py" --mcp-cleanup --target .claude/skills          # remove managed
python3 "<SKILL_DIR>/scripts/mcp_manager.py" --export-mcp                                   # refresh ~/mcp-vault.json
```

- Same guarantees as for skills (validate first, suggestions, `--dry-run`). Other vault: `--vault <file>`.
- `~/mcp-vault.json` is created automatically on the first `--mcp-install`, `--mcp-swap` or `--briefing`.
  It reads `~/.claude.json` and plugins; secrets are never printed.
- Don't add servers from enabled plugins to `./.mcp.json` — they already work.
- After changing `./.mcp.json`, tell the user new servers appear after a session reload.
- `--prune-global-mcp` edits `~/.claude.json` (a `.bak` copy is written first). Only on the user's explicit
  request, and run it with `--dry-run` first.

## Rarely needed

- `--briefing "task"` — a longer catalog (up to 25 entries, grouped by category) with ready-made
  `--swap` / `--mcp-swap` templates. Useful when planning a whole project. `--list-categories` shows the map.
- `--sync` (with `--briefing` / `--list-categories`) **moves** skills from `~/.claude/skills/` (except
  `whitelist_global_skills` in `config.json`) to `~/skills-vault/`, so they stop loading globally.
  Only on the user's explicit request.
- `--update-vault` — pulls newer versions of skills listed in `~/skills-vault/.vault-registry.json`
  that have a remote source (GitHub / plugin); old versions are archived.

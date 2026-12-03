#!/usr/bin/env python3
"""
adaptive-skill-selector: mcp_manager.py
3-layer MCP server manager:
  - Global (~/.claude.json): universal whitelisted MCP servers
  - Project (./.mcp.json): milestone-specific MCP servers managed via .adaptive-manifest.json["managed_mcp"]
  - Vault (~/mcp-vault.json): categorized cold storage of remaining MCP servers

Never prints `env` secrets to stdout/stderr.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
DEFAULT_CONFIG_PATH = SKILL_ROOT / "config.json"
DEFAULT_CLAUDE_JSON = Path(os.path.expanduser("~/.claude.json")).resolve()
DEFAULT_MCP_VAULT = Path(os.path.expanduser("~/mcp-vault.json")).resolve()

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import index_and_match as iam  # type: ignore


RELOAD_REMINDER = (
    "NOTE: ./.mcp.json was modified — newly added/removed MCP servers require "
    "reloading the Claude Code session (or delegating the task to a sub-agent) for their tools to become visible."
)


LOCAL_RUNTIMES = {"uv", "uvx", "npx", "node", "python", "python3", "py", "deno", "bun"}


def redact_secrets(text: str) -> str:
    """Mask URI credentials, query-string secrets, and token/password CLI flags."""
    masked = re.sub(r"://([^:/@\s]+):([^/@\s]+)@", "://***:***@", text)
    masked = re.sub(
        r"(?i)\b(api_key|apikey|token|secret|password|passwd|auth|key)=([^&\s\"']+)",
        r"\1=***",
        masked,
    )
    masked = re.sub(
        r"(?i)(--?(?:api[-_]?key|token|secret|password|passwd|auth|key))\s+([^\s\"']+)",
        r"\1 ***",
        masked,
    )
    return masked


def describe_mcp_transport(server_cfg: dict[str, Any]) -> str:
    """Return a secret-free summary of server type/command/url (never inspects `env` values)."""
    if "url" in server_cfg and server_cfg["url"]:
        srv_type = str(server_cfg.get("type") or "http").strip()
        return redact_secrets(f"{srv_type}: {server_cfg['url']}")
    cmd = str(server_cfg.get("command") or "").strip()
    args = server_cfg.get("args") or []
    if isinstance(args, list) and args:
        arg_preview = " ".join(str(a) for a in args[:4])
        if len(args) > 4:
            arg_preview += " ..."
        return redact_secrets(f"stdio: {cmd} {arg_preview}".strip())
    return redact_secrets(f"stdio: {cmd}" if cmd else str(server_cfg.get("type") or "unknown"))


def categorize_mcp_server(name: str, server_cfg: dict[str, Any]) -> list[str]:
    """Assign 1-3 categories from the 12-category taxonomy without reading `env` values."""
    cmd = str(server_cfg.get("command") or "")
    args = server_cfg.get("args") or []
    args_str = " ".join(str(a) for a in args) if isinstance(args, list) else str(args)
    url = str(server_cfg.get("url") or "")
    env_keys = " ".join(server_cfg.get("env", {}).keys()) if isinstance(server_cfg.get("env"), dict) else ""
    synthetic_desc = f"{cmd} {args_str} {url} {env_keys}".strip()
    cats = iam.classify_categories(name, synthetic_desc, synthetic_desc)
    if cats == ["lifestyle-other"]:
        cmd_stem = Path(cmd).stem.lower() if cmd else ""
        if cmd_stem in LOCAL_RUNTIMES:
            return ["coding-backend"]
    return cats


def load_mcp_vault(vault_path: Path) -> dict[str, Any]:
    if not vault_path.is_file():
        return {"servers": {}, "updated_at": None}
    try:
        data = json.loads(iam.read_text_safe(vault_path))
        if isinstance(data, dict) and isinstance(data.get("servers"), dict):
            return data
    except Exception:
        pass
    return {"servers": {}, "updated_at": None}


def save_mcp_vault(vault_path: Path, vault_data: dict[str, Any]) -> None:
    vault_data["updated_at"] = datetime.now(timezone.utc).isoformat()
    iam.atomic_write_json(vault_path, vault_data)


def load_mcp_json_file(path: Path) -> dict[str, Any]:
    """Load .mcp.json or .claude.json. Raises ValueError on non-empty invalid JSON/JSONC."""
    if not path.is_file() or path.stat().st_size == 0:
        return {"mcpServers": {}}
    try:
        data = json.loads(iam.read_text_safe(path))
    except Exception as exc:
        raise ValueError(f"Corrupt or invalid JSON (or JSONC) in file: {path} ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Invalid JSON structure in file (expected an object): {path}")
    if not isinstance(data.get("mcpServers"), dict):
        data["mcpServers"] = {}
    return data


def ensure_mcp_gitignored(mcp_file_path: Path) -> str | None:
    """If mcp_file_path is inside a Git repo and not ignored, append its name to local .gitignore."""
    project_dir = mcp_file_path.parent.resolve()
    has_git = any((p / ".git").exists() for p in (project_dir, *project_dir.parents))
    if not has_git:
        return None

    git_bin = shutil.which("gh") and shutil.which("git") or shutil.which("git")
    target_name = mcp_file_path.name
    if git_bin:
        try:
            chk = subprocess.run(
                [git_bin, "-C", str(project_dir), "check-ignore", "-q", target_name],
                capture_output=True,
                timeout=5,
            )
            if chk.returncode == 0:
                return None
        except Exception:
            pass

    gitignore_path = project_dir / ".gitignore"
    existing_lines: list[str] = []
    raw_text = ""
    if gitignore_path.is_file():
        raw_text = iam.read_text_safe(gitignore_path)
        existing_lines = [line.strip() for line in raw_text.splitlines()]
        if target_name in existing_lines or f"/{target_name}" in existing_lines:
            return None

    prefix = "" if (not raw_text or raw_text.endswith("\n")) else "\n"
    new_text = f"{raw_text}{prefix}{target_name}\n"
    gitignore_path.write_text(new_text, encoding="utf-8")
    return f"Added {target_name} to the local .gitignore ({gitignore_path}) to protect secrets."


def _substitute_plugin_root(value: Any, plugin_root: str) -> Any:
    """Replace ${CLAUDE_PLUGIN_ROOT} so a plugin server also works when copied into ./.mcp.json."""
    if isinstance(value, str):
        return value.replace("${CLAUDE_PLUGIN_ROOT}", plugin_root)
    if isinstance(value, list):
        return [_substitute_plugin_root(v, plugin_root) for v in value]
    if isinstance(value, dict):
        return {k: _substitute_plugin_root(v, plugin_root) for k, v in value.items()}
    return value


def _servers_from_json_file(path: Path) -> dict[str, Any]:
    """Plugin .mcp.json files come in two shapes: {"mcpServers": {...}} or the servers at top level."""
    try:
        raw = json.loads(iam.read_text_safe(path))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("mcpServers"), dict):
        return raw["mcpServers"]
    return {k: v for k, v in raw.items() if isinstance(v, dict) and ("command" in v or "url" in v)}


def scan_plugin_mcp_servers(installed_plugins_file: Path | None = None) -> list[dict[str, Any]]:
    """
    MCP servers shipped by installed plugins: <installPath>/.mcp.json and the "mcpServers"
    field of <installPath>/.claude-plugin/plugin.json (inline object or path to a JSON file).
    Only the version Claude Code actually uses (installed_plugins.json) is read.
    """
    path = installed_plugins_file or iam.INSTALLED_PLUGINS_FILE
    try:
        data = json.loads(iam.read_text_safe(path))
    except Exception:
        return []
    plugins = data.get("plugins", data) if isinstance(data, dict) else {}
    found: list[dict[str, Any]] = []
    if not isinstance(plugins, dict):
        return found
    for plugin_id, entries in plugins.items():
        for entry in entries if isinstance(entries, list) else [entries]:
            if not isinstance(entry, dict) or not entry.get("installPath"):
                continue
            root = Path(entry["installPath"])
            if not root.is_dir():
                continue
            servers: dict[str, Any] = {}
            mcp_file = root / ".mcp.json"
            if mcp_file.is_file():
                servers.update(_servers_from_json_file(mcp_file))
            manifest_file = root / ".claude-plugin" / "plugin.json"
            if manifest_file.is_file():
                try:
                    manifest = json.loads(iam.read_text_safe(manifest_file))
                except Exception:
                    manifest = {}
                field_val = manifest.get("mcpServers") if isinstance(manifest, dict) else None
                if isinstance(field_val, dict):
                    servers.update(field_val)
                elif isinstance(field_val, str):
                    ref = (root / field_val.replace("${CLAUDE_PLUGIN_ROOT}", "").lstrip("/\\")).resolve()
                    if ref.is_file():
                        servers.update(_servers_from_json_file(ref))
            plugin_name = str(plugin_id).split("@", 1)[0]
            for srv_name, srv_cfg in servers.items():
                if isinstance(srv_cfg, dict):
                    found.append(
                        {
                            "name": srv_name,
                            "plugin": plugin_name,
                            "plugin_id": str(plugin_id),
                            "config": _substitute_plugin_root(srv_cfg, str(root)),
                        }
                    )
    return found


def export_mcp_servers(
    claude_json_path: Path = DEFAULT_CLAUDE_JSON,
    project_mcp_path: Path | None = None,
    vault_path: Path = DEFAULT_MCP_VAULT,
    write: bool = True,
    include_plugins: bool = True,
) -> dict[str, Any]:
    """
    Read MCP servers from ~/.claude.json, optional ./.mcp.json and installed plugins, categorize
    each one and save the full definitions into ~/mcp-vault.json. Only reads ~/.claude.json.
    Never prints `env` values. write=False builds the result in memory only (dry run).
    """
    vault_data = load_mcp_vault(vault_path)
    servers = vault_data.setdefault("servers", {})
    now = datetime.now(timezone.utc).isoformat()

    sources: list[tuple[str, Path]] = [("global_claude_json", claude_json_path)]
    if project_mcp_path and project_mcp_path.is_file():
        sources.append(("project_mcp_json", project_mcp_path))

    exported_summary: list[dict[str, Any]] = []
    category_counts: Counter[str] = Counter()
    skipped_duplicates: list[str] = []

    for src_label, src_path in sources:
        if not src_path.is_file():
            continue
        raw = load_mcp_json_file(src_path)
        for srv_name, srv_cfg in raw.get("mcpServers", {}).items():
            if not isinstance(srv_cfg, dict):
                continue
            cats = categorize_mcp_server(srv_name, srv_cfg)
            servers[srv_name] = {
                "name": srv_name,
                "categories": cats,
                "origin": src_label,
                "transport_summary": describe_mcp_transport(srv_cfg),
                "config": srv_cfg,
                "updated_at": now,
            }

    if include_plugins:
        own_origins = {"global_claude_json", "project_mcp_json"}
        for item in scan_plugin_mcp_servers():
            origin = f"plugin:{item['plugin']}"
            srv_name, srv_cfg = item["name"], item["config"]
            existing = servers.get(srv_name)
            if existing and existing.get("origin") != origin:
                if existing.get("config") == srv_cfg or existing.get("origin") in own_origins:
                    # Same server already known (e.g. playwright both global and from a plugin).
                    skipped_duplicates.append(f"{srv_name} ({origin})")
                    continue
                srv_name = f"{item['plugin']}__{srv_name}"
            cats = categorize_mcp_server(f"{item['name']} {item['plugin']}", srv_cfg)
            servers[srv_name] = {
                "name": srv_name,
                "categories": cats,
                "origin": origin,
                "plugin_id": item["plugin_id"],
                "transport_summary": describe_mcp_transport(srv_cfg),
                "config": srv_cfg,
                "updated_at": now,
            }

    for srv_name, entry in sorted(servers.items()):
        cats = entry.get("categories", ["lifestyle-other"])
        for c in cats:
            category_counts[c] += 1
        exported_summary.append(
            {
                "name": srv_name,
                "categories": cats,
                "origin": entry.get("origin"),
                "transport": entry.get("transport_summary") or describe_mcp_transport(entry.get("config", {})),
            }
        )

    if write:
        save_mcp_vault(vault_path, vault_data)
    return {
        "status": "exported" if write else "dry_run",
        "vault_path": str(vault_path),
        "total_servers": len(servers),
        "category_distribution": dict(sorted(category_counts.items())),
        "skipped_duplicates": skipped_duplicates,
        "servers": exported_summary,
        "_vault_data": vault_data,
    }


def ensure_mcp_vault(
    vault_path: Path = DEFAULT_MCP_VAULT,
    claude_json_path: Path = DEFAULT_CLAUDE_JSON,
    dry_run: bool = False,
) -> str | None:
    """Create the vault from ~/.claude.json + plugins when it does not exist yet. Returns a note."""
    if vault_path.is_file():
        return None
    res = export_mcp_servers(claude_json_path=claude_json_path, vault_path=vault_path, write=not dry_run)
    verb = "Preview (nothing written): would create" if dry_run else "Created"
    return (
        f"{verb} MCP vault {vault_path} from ~/.claude.json and plugins: {res['total_servers']} servers "
        "(secrets are not printed)."
    )


def _load_vault_for_use(vault_path: Path, dry_run: bool) -> tuple[dict[str, Any], str | None]:
    if vault_path.is_file():
        return load_mcp_vault(vault_path), None
    note = ensure_mcp_vault(vault_path=vault_path, dry_run=dry_run)
    if dry_run:
        return export_mcp_servers(vault_path=vault_path, write=False)["_vault_data"], note
    return load_mcp_vault(vault_path), note


def _strip_internal(res: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in res.items() if not k.startswith("_")}


def prune_global_mcp(
    claude_json_path: Path = DEFAULT_CLAUDE_JSON,
    vault_path: Path = DEFAULT_MCP_VAULT,
    config_path: Path = DEFAULT_CONFIG_PATH,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Create mandatory backup <claude_json>.bak, export all servers to mcp-vault.json,
    and remove non-whitelisted servers from ~/.claude.json atomically.
    dry_run=True only reports what would be kept/moved and writes nothing.
    """
    if not claude_json_path.is_file():
        raise FileNotFoundError(f"File not found: {claude_json_path}")

    cfg = iam.load_config(config_path)
    whitelist = {str(x).strip() for x in cfg.get("whitelist_global_mcp", [])}

    if dry_run:
        current = load_mcp_json_file(claude_json_path).get("mcpServers", {})
        return {
            "status": "dry_run",
            "action": "prune_global_mcp",
            "claude_json": str(claude_json_path),
            "would_keep": sorted(n for n in current if n in whitelist),
            "would_move_to_vault": sorted(n for n in current if n not in whitelist),
            "vault_path": str(vault_path),
        }

    # 1. Export first so nothing is lost (validates JSON via load_mcp_json_file)
    export_mcp_servers(claude_json_path=claude_json_path, project_mcp_path=None, vault_path=vault_path)

    # 2. Mandatory timestamped backup + integrity verification
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = claude_json_path.with_name(f"{claude_json_path.name}.bak.{stamp}")
    shutil.copy2(claude_json_path, backup_path)
    try:
        json.loads(iam.read_text_safe(backup_path))
    except Exception as exc:
        raise ValueError(f"Backup verification of {backup_path} failed: {exc}") from exc

    # 3. Prune non-whitelisted
    raw = json.loads(iam.read_text_safe(claude_json_path))
    mcp_servers = raw.get("mcpServers", {})
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}

    kept: list[str] = []
    pruned: list[str] = []
    new_mcp: dict[str, Any] = {}
    for name, val in mcp_servers.items():
        if name in whitelist:
            new_mcp[name] = val
            kept.append(name)
        else:
            pruned.append(name)

    raw["mcpServers"] = new_mcp
    iam.atomic_write_json(claude_json_path, raw)

    return {
        "status": "pruned_global_mcp",
        "claude_json": str(claude_json_path),
        "backup_path": str(backup_path),
        "vault_path": str(vault_path),
        "kept_whitelisted": kept,
        "pruned_to_vault": pruned,
    }


def _managed_mcp(manifest: dict[str, Any]) -> dict[str, Any]:
    managed = manifest.get("managed_mcp", {})
    return managed if isinstance(managed, dict) else {}


def plan_mcp_names(
    names: list[str],
    vault_servers: dict[str, Any],
    active_servers: dict[str, Any],
    managed_mcp: dict[str, Any],
    vault_path: Path,
    mcp_file_path: Path,
    force: bool,
) -> list[str]:
    """Check every requested server before anything is written. Collects ALL problems."""
    errors: list[str] = []
    clean: list[str] = []
    for raw_name in names:
        name = raw_name.strip()
        if not name or name in clean:
            continue
        if name not in vault_servers:
            if not vault_servers:
                msg = (
                    f"MCP vault {vault_path} is empty or missing — run --export-mcp first "
                    "(or --briefing, which creates it automatically)."
                )
            else:
                msg = f"MCP server '{name}' does not exist in vault {vault_path}."
                hints = difflib.get_close_matches(name, list(vault_servers.keys()), n=3, cutoff=0.5)
                if hints:
                    msg += " Did you mean: " + ", ".join(hints) + "?"
                else:
                    msg += " Available: " + ", ".join(sorted(vault_servers)[:15])
            errors.append(msg)
            continue
        if name in active_servers and name not in managed_mcp and not force:
            errors.append(
                f"MCP server '{name}' is already in {mcp_file_path} as a manual entry. "
                "Add --force if you really want to overwrite it."
            )
            continue
        clean.append(name)
    if errors:
        raise iam.SpecValidationError(
            "Nothing changed — fix the names and run again:\n- " + "\n- ".join(errors)
        )
    return clean


def _apply_mcp_change(
    names: list[str],
    vault_path: Path,
    target_root: Path,
    mcp_file_path: Path,
    replace_managed: bool,
    force: bool,
    dry_run: bool,
) -> dict[str, Any]:
    """
    Shared core of --mcp-swap (replace_managed=True) and --mcp-install.
    Order: load everything -> validate all names -> compute the final file -> write once.
    A typo therefore never removes the servers that are already active.
    """
    vault_data, init_note = _load_vault_for_use(vault_path, dry_run)
    vault_servers = vault_data.get("servers", {})

    def compute() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]], list[str]]:
        manifest = iam.load_manifest(target_root) if target_root.exists() else {"managed": {}}
        managed_mcp = dict(_managed_mcp(manifest))
        mcp_data = load_mcp_json_file(mcp_file_path)
        active = dict(mcp_data.get("mcpServers", {}))
        clean = plan_mcp_names(names, vault_servers, active, managed_mcp, vault_path, mcp_file_path, force)

        removed: list[str] = []
        if replace_managed:
            for old in list(managed_mcp):
                if old not in clean and old in active:
                    del active[old]
                    removed.append(old)
                if old not in clean:
                    managed_mcp.pop(old, None)

        added: list[dict[str, Any]] = []
        now = datetime.now(timezone.utc).isoformat()
        for name in clean:
            entry = vault_servers[name]
            active[name] = entry["config"]
            managed_mcp[name] = {"categories": entry.get("categories", ["lifestyle-other"]), "installed_at": now}
            added.append(
                {
                    "name": name,
                    "origin": entry.get("origin"),
                    "categories": entry.get("categories", []),
                    "transport": entry.get("transport_summary") or describe_mcp_transport(entry.get("config", {})),
                }
            )
        mcp_data["mcpServers"] = active
        manifest["managed_mcp"] = managed_mcp
        return manifest, mcp_data, active, added, removed

    if dry_run:
        _, _, active, added, removed = compute()
        res: dict[str, Any] = {
            "status": "dry_run",
            "action": "mcp_swap" if replace_managed else "mcp_install",
            "mcp_file": str(mcp_file_path),
            "would_add_or_refresh": added,
            "would_remove": removed,
            "result_servers": sorted(active),
        }
        if init_note:
            res["vault_note"] = init_note
        return res

    with iam.target_lock(target_root):
        manifest, mcp_data, active, added, removed = compute()
        gitignore_note = ensure_mcp_gitignored(mcp_file_path)
        iam.atomic_write_json(mcp_file_path, mcp_data)
        iam.save_manifest(target_root, manifest)

    res = {
        "status": "mcp_swapped" if replace_managed else "mcp_installed",
        "mcp_file": str(mcp_file_path),
        "installed": added,
        "removed": removed,
        "active_servers": sorted(active),
        "note": RELOAD_REMINDER,
    }
    if gitignore_note:
        res["gitignore_security"] = gitignore_note
    if init_note:
        res["vault_note"] = init_note
    return res


def mcp_cleanup(target_root: Path, mcp_file_path: Path, dry_run: bool = False) -> dict[str, Any]:
    manifest = iam.load_manifest(target_root) if target_root.exists() else {"managed": {}}
    managed_mcp = _managed_mcp(manifest)
    mcp_data = load_mcp_json_file(mcp_file_path)
    servers = mcp_data.get("mcpServers", {})
    to_remove = [n for n in managed_mcp if n in servers]
    if dry_run:
        return {
            "status": "dry_run",
            "action": "mcp_cleanup",
            "mcp_file": str(mcp_file_path),
            "would_remove": to_remove,
            "preserved_manual": sorted(n for n in servers if n not in managed_mcp),
        }
    with iam.target_lock(target_root):
        manifest = iam.load_manifest(target_root)
        managed_mcp = _managed_mcp(manifest)
        mcp_data = load_mcp_json_file(mcp_file_path)
        servers = mcp_data.get("mcpServers", {})
        removed = [n for n in list(managed_mcp) if servers.pop(n, None) is not None]
        mcp_data["mcpServers"] = servers
        if mcp_file_path.exists():
            iam.atomic_write_json(mcp_file_path, mcp_data)
        manifest["managed_mcp"] = {}
        iam.save_manifest(target_root, manifest)
    return {
        "status": "mcp_cleaned",
        "mcp_file": str(mcp_file_path),
        "removed": removed,
        "preserved_manual": sorted(servers.keys()),
        "note": RELOAD_REMINDER,
    }


def mcp_install(
    names: list[str],
    vault_path: Path,
    target_root: Path,
    mcp_file_path: Path,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    return _apply_mcp_change(names, vault_path, target_root, mcp_file_path, False, force, dry_run)


def mcp_swap(
    names: list[str],
    vault_path: Path,
    target_root: Path,
    mcp_file_path: Path,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    return _apply_mcp_change(names, vault_path, target_root, mcp_file_path, True, force, dry_run)


def format_mcp_briefing_section(
    open_categories: list[str],
    vault_path: Path,
    mcp_file_path: Path,
    script_path: Path,
    target_root: Path,
    vault_arg: Path | None = None,
) -> list[str]:
    """Build secret-free MCP briefing section for all servers matching open_categories."""
    if not vault_path.is_file():
        return []

    vault_data = load_mcp_vault(vault_path)
    vault_servers = vault_data.get("servers", {})
    if not vault_servers:
        return []

    active_mcp = load_mcp_json_file(mcp_file_path).get("mcpServers", {})
    open_set = {c.lower() for c in open_categories}

    matching: list[tuple[str, dict[str, Any]]] = []
    for srv_name, entry in sorted(vault_servers.items()):
        cats = [str(c).lower() for c in entry.get("categories", [])]
        if not open_set or (open_set & set(cats)):
            matching.append((srv_name, entry))

    if not matching:
        return []

    lines: list[str] = [
        "",
        "=== AVAILABLE MCP SERVERS FOR OPEN CATEGORIES ===",
    ]
    for srv_name, entry in matching:
        cats_str = ", ".join(entry.get("categories", ["lifestyle-other"]))
        transport = entry.get("transport_summary") or describe_mcp_transport(entry.get("config", {}))
        status_tag = "active in project" if srv_name in active_mcp else "in vault"
        origin = str(entry.get("origin") or "")
        if origin.startswith("plugin:"):
            status_tag += f"; from plugin {origin[7:]} — already works when the plugin is enabled"
        lines.append(f"- {srv_name} [{cats_str}] — {transport} [{status_tag}]")

    vault_part = f' --vault "{vault_arg}"' if vault_arg else ""
    lines.append("")
    lines.append("--mcp-swap template (substitute the chosen MCP servers; --dry-run = preview only):")
    lines.append(f'py -3 "{script_path}" --mcp-swap <mcp1> <mcp2> ...{vault_part} --target "{target_root}"')
    return lines


def main() -> int:
    iam.configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="3-layer MCP server manager (global, project ./.mcp.json, ~/mcp-vault.json).")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.json")
    parser.add_argument("--claude-json", default=str(DEFAULT_CLAUDE_JSON), help="Path to ~/.claude.json")
    parser.add_argument(
        "--vault", "--mcp-vault", dest="vault", default=None,
        help="Path to mcp-vault.json (default ~/mcp-vault.json); --mcp-vault is an alias",
    )
    parser.add_argument("--mcp-file", default=".mcp.json", help="Path to the project ./.mcp.json")
    parser.add_argument("--target", default=".claude/skills", help="Manifest directory (.adaptive-manifest.json)")
    parser.add_argument("--force", action="store_true", help="Allow overwriting a manual entry in ./.mcp.json")
    parser.add_argument("--dry-run", action="store_true", help="Only show what would change; writes nothing")

    parser.add_argument("--export-mcp", action="store_true", help="Build/refresh mcp-vault.json from ~/.claude.json, ./.mcp.json and plugins")
    parser.add_argument("--no-plugins", action="store_true", help="With --export-mcp, skip MCP servers from plugins")
    parser.add_argument("--prune-global-mcp", action="store_true", help="Slim ~/.claude.json down to whitelist_global_mcp (with a .bak backup)")
    parser.add_argument("--mcp-swap", nargs="+", metavar="MCP_NAME", help="Replace managed MCP servers in ./.mcp.json")
    parser.add_argument("--mcp-install", nargs="+", metavar="MCP_NAME", help="Add extra MCP servers to ./.mcp.json")
    parser.add_argument("--mcp-cleanup", action="store_true", help="Remove only managed_mcp servers from ./.mcp.json")

    args = parser.parse_args()
    cfg_path = Path(os.path.expanduser(args.config)).resolve()
    cfg = iam.load_config(cfg_path)

    vault_path = Path(os.path.expanduser(args.vault or cfg.get("mcp_vault_path", "~/mcp-vault.json"))).resolve()
    claude_json_path = Path(os.path.expanduser(args.claude_json)).resolve()
    mcp_file_path = Path(os.path.expanduser(args.mcp_file)).resolve()
    target_root = Path(os.path.expanduser(args.target)).resolve()

    try:
        if args.export_mcp:
            res = export_mcp_servers(
                claude_json_path, mcp_file_path, vault_path, write=not args.dry_run, include_plugins=not args.no_plugins
            )
        elif args.prune_global_mcp:
            res = prune_global_mcp(claude_json_path, vault_path, cfg_path, dry_run=args.dry_run)
        elif args.mcp_cleanup:
            res = mcp_cleanup(target_root, mcp_file_path, dry_run=args.dry_run)
        elif args.mcp_install:
            res = mcp_install(args.mcp_install, vault_path, target_root, mcp_file_path, force=args.force, dry_run=args.dry_run)
        elif args.mcp_swap:
            res = mcp_swap(args.mcp_swap, vault_path, target_root, mcp_file_path, force=args.force, dry_run=args.dry_run)
        else:
            parser.print_help()
            return 0
        print(json.dumps(_strip_internal(res), ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

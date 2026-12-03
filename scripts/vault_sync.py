#!/usr/bin/env python3
"""
adaptive-skill-selector: vault_sync.py
Scans ~/.claude/skills/ and (when not in --fast mode) ~/.claude/plugins/.
Moves non-whitelisted skills from ~/.claude/skills/ into ~/skills-vault/
(archiving older versions to .backups/<timestamp>/), records origin metadata
atomically in .vault-registry.json, and supports --update-vault.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import requests  # type: ignore
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False


SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
DEFAULT_CONFIG_PATH = SKILL_ROOT / "config.json"
CACHE_DIR = SKILL_ROOT / ".cache"
LOCAL_CACHE_FILE = CACHE_DIR / "local_index.json"
GLOBAL_SKILLS_DIR = Path(os.path.expanduser("~/.claude/skills")).resolve()
PLUGINS_DIR = Path(os.path.expanduser("~/.claude/plugins")).resolve()
REGISTRY_FILENAME = ".vault-registry.json"


def configure_utf8_stdio() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


def read_text_safe(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1250"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON atomically using a sibling .tmp file and os.replace()."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(str(tmp_path), str(path))
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _handle_remove_readonly(func: Any, path_str: str, exc: Any) -> None:
    """Clear read-only bit on Windows (e.g. .git/objects) and retry removal."""
    try:
        os.chmod(path_str, stat.S_IWRITE | stat.S_IREAD)
        func(path_str)
    except Exception:
        pass


def rmtree_safe(path: Path) -> None:
    """Remove directory tree safely on Windows with read-only clearing and 3 retries."""
    for attempt in range(3):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_handle_remove_readonly)
            else:
                shutil.rmtree(path, onerror=_handle_remove_readonly)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.1)


def move_safe(src: Path, dst: Path) -> None:
    """Move directory/file with retry on transient Windows Defender locks."""
    for attempt in range(3):
        try:
            shutil.move(str(src), str(dst))
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.1)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "vault_target": "~/skills-vault",
        "whitelist_global_skills": ["adaptive-skill-selector", "context-hygiene"],
        "local_vaults": ["~/skills-vault", "~/.claude/skills-archive", "~/.claude/plugins"],
        "exclude_dirs": [
            ".git", "node_modules", "__pycache__", ".venv", "venv", ".cache",
            "tests", "test", "fixtures", "templates", "examples", "__tests__",
        ],
    }
    if not config_path.exists():
        return defaults
    try:
        user_cfg = json.loads(read_text_safe(config_path))
        return {**defaults, **user_cfg}
    except Exception:
        return defaults


def parse_skill_name(skill_md: Path, fallback: str) -> str:
    text = read_text_safe(skill_md).lstrip("\ufeff")
    if text.startswith("---"):
        lines = text.splitlines()
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                for fm_line in lines[1:idx]:
                    m = re.match(r"^name\s*:\s*(.+)$", fm_line)
                    if m:
                        return m.group(1).strip().strip("'\"") or fallback
                break
    return fallback


def sanitize_name(raw_name: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9._-]", "-", raw_name).strip(".-")
    if not safe or safe in (".", ".."):
        raise ValueError(f"Invalid skill name: {raw_name!r}")
    return safe


def load_registry(vault_root: Path) -> dict[str, Any]:
    reg_path = vault_root / REGISTRY_FILENAME
    if not reg_path.exists():
        return {"skills": {}, "plugins_observed": {}, "last_sync": None}
    try:
        data = json.loads(read_text_safe(reg_path))
        if isinstance(data, dict):
            data.setdefault("skills", {})
            data.setdefault("plugins_observed", {})
            return data
    except Exception:
        pass
    return {"skills": {}, "plugins_observed": {}, "last_sync": None}


def save_registry(vault_root: Path, registry: dict[str, Any]) -> None:
    atomic_write_json(vault_root / REGISTRY_FILENAME, registry)


def invalidate_local_cache() -> None:
    if LOCAL_CACHE_FILE.exists():
        try:
            LOCAL_CACHE_FILE.unlink()
        except OSError:
            pass


def detect_git_remote(skill_dir: Path) -> dict[str, str] | None:
    git_dir = skill_dir / ".git"
    if not git_dir.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(skill_dir), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        remote_url = proc.stdout.strip()
        if not remote_url:
            return None
        m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", remote_url)
        if m:
            return {
                "source_type": "github",
                "repo": m.group(1),
                "branch": "main",
                "skill_path": "",
                "remote_url": remote_url,
            }
        return {"source_type": "git", "remote_url": remote_url}
    except Exception:
        return None


def load_marketplace_repos(plugins_dir: Path) -> dict[str, str]:
    km_path = plugins_dir / "known_marketplaces.json"
    if not km_path.is_file():
        return {}
    try:
        data = json.loads(read_text_safe(km_path))
    except Exception:
        return {}
    mapping: dict[str, str] = {}
    if isinstance(data, dict):
        for m_name, m_info in data.items():
            if not isinstance(m_info, dict):
                continue
            src = m_info.get("source", {})
            if isinstance(src, dict):
                repo = src.get("repo") or src.get("url") or ""
                if repo:
                    mapping[m_name] = str(repo)
    return mapping


def extract_plugin_namespace(skill_dir: Path, plugins_dir: Path) -> str:
    try:
        rel = skill_dir.relative_to(plugins_dir)
        parts = rel.parts
        if len(parts) >= 3 and parts[0] in ("cache", "marketplaces"):
            return f"{parts[1]}/{parts[2]}"
        return parts[0] if parts else "plugins"
    except Exception:
        return "plugins"


def scan_plugins_catalog(plugins_dir: Path, exclude_dirs: set[str]) -> dict[str, dict[str, Any]]:
    """
    Index SKILL.md files inside ~/.claude/plugins/ keyed by unique <namespace>/<name>@<hash8>
    so skills with identical names from different plugins do not overwrite each other.
    """
    catalog: dict[str, dict[str, Any]] = {}
    if not plugins_dir.exists() or not plugins_dir.is_dir():
        return catalog

    marketplaces = load_marketplace_repos(plugins_dir)
    now_iso = datetime.now(timezone.utc).isoformat()

    for root, dirs, files in os.walk(plugins_dir):
        dirs[:] = [d for d in dirs if d not in exclude_dirs and not d.startswith(".git")]
        if "SKILL.md" not in files:
            continue
        skill_dir = Path(root).resolve()
        skill_md = skill_dir / "SKILL.md"
        try:
            name = sanitize_name(parse_skill_name(skill_md, skill_dir.name))
            digest = sha256_file(skill_md)
        except Exception:
            continue

        github_repo = ""
        for part in skill_dir.parts:
            if part in marketplaces:
                github_repo = marketplaces[part]
                break

        ns = extract_plugin_namespace(skill_dir, plugins_dir)
        unique_key = f"{ns}/{name}@{digest[:8]}"
        catalog[unique_key] = {
            "name": name,
            "namespace": ns,
            "plugin_skill_dir": str(skill_dir),
            "skill_md": str(skill_md),
            "github_repo": github_repo,
            "sha256": digest,
            "updated_at": now_iso,
        }
    return catalog


def backup_existing_vault_skill(vault_root: Path, existing_dir: Path, safe_name: str) -> Path:
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    backup_root = vault_root / ".backups" / stamp
    backup_root.mkdir(parents=True, exist_ok=True)
    backup_dest = backup_root / safe_name
    counter = 1
    while backup_dest.exists():
        backup_dest = backup_root / f"{safe_name}_{counter}"
        counter += 1
    move_safe(existing_dir, backup_dest)
    return backup_dest


def sync_vault(
    config_path: Path = DEFAULT_CONFIG_PATH,
    global_skills_dir: Path = GLOBAL_SKILLS_DIR,
    plugins_dir: Path = PLUGINS_DIR,
    quiet: bool = False,
    fast: bool = False,
) -> dict[str, Any]:
    """
    In --fast mode (for PostToolUse hooks): only checks 1st level of ~/.claude/skills/ (<1ms)
    and skips ~/.claude/plugins/ completely.
    In full mode (SessionStart / manual): also scans ~/.claude/plugins/ and updates plugins_observed.
    """
    cfg = load_config(config_path)
    raw_wl = cfg.get("whitelist_global_skills") or cfg.get("global_skills_whitelist") or []
    whitelist = {str(x).strip().lower() for x in raw_wl}
    whitelist.update({"adaptive-skill-selector", "context-hygiene"})

    incoming_dirs: list[Path] = []
    skipped_whitelist: list[str] = []
    if global_skills_dir.exists() and global_skills_dir.is_dir():
        for entry in sorted(global_skills_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if entry.name.lower() in whitelist:
                skipped_whitelist.append(entry.name)
                continue
            if (entry / "SKILL.md").is_file():
                incoming_dirs.append(entry)

    if fast and not incoming_dirs:
        return {
            "status": "fast_noop",
            "moved_count": 0,
            "moved": [],
            "skipped_whitelist": skipped_whitelist,
        }

    vault_root = Path(os.path.expanduser(cfg.get("vault_target", "~/skills-vault"))).resolve()
    vault_root.mkdir(parents=True, exist_ok=True)
    exclude_dirs = set(cfg.get("exclude_dirs", []))
    registry = load_registry(vault_root)

    plugins_catalog: dict[str, dict[str, Any]] = {}
    if not fast:
        plugins_catalog = scan_plugins_catalog(plugins_dir, exclude_dirs)
        registry["plugins_observed"] = {
            k: {
                "name": v["name"],
                "namespace": v["namespace"],
                "plugin_skill_dir": v["plugin_skill_dir"],
                "github_repo": v.get("github_repo", ""),
                "sha256": v["sha256"],
                "updated_at": v.get("updated_at"),
            }
            for k, v in plugins_catalog.items()
        }

    plugins_by_name: dict[str, dict[str, Any]] = {}
    for p_info in plugins_catalog.values():
        plugins_by_name.setdefault(p_info["name"], p_info)

    moved: list[dict[str, Any]] = []
    for entry in incoming_dirs:
        skill_md = entry / "SKILL.md"
        raw_name = parse_skill_name(skill_md, entry.name)
        safe_name = sanitize_name(raw_name)
        if safe_name.lower() in whitelist:
            skipped_whitelist.append(entry.name)
            continue

        digest = sha256_file(skill_md)
        git_meta = detect_git_remote(entry)
        if git_meta:
            source_meta = git_meta
        elif safe_name in plugins_by_name:
            source_meta = {
                "source_type": "plugin",
                "plugin_skill_dir": plugins_by_name[safe_name]["plugin_skill_dir"],
            }
        else:
            source_meta = {"source_type": "local-import", "original_path": str(entry)}

        dest_dir = vault_root / safe_name
        backup_path: str | None = None
        if dest_dir.exists() or dest_dir.is_symlink():
            backup_dest = backup_existing_vault_skill(vault_root, dest_dir, safe_name)
            backup_path = str(backup_dest)

        move_safe(entry, dest_dir)
        registry["skills"][safe_name] = {
            "name": raw_name,
            "vault_path": str(dest_dir),
            "sha256": digest,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            **source_meta,
        }
        moved.append(
            {
                "name": safe_name,
                "from": str(entry),
                "to": str(dest_dir),
                "backup": backup_path,
                "source_type": source_meta.get("source_type"),
            }
        )

    registry["last_sync"] = datetime.now(timezone.utc).isoformat()
    save_registry(vault_root, registry)

    if moved:
        invalidate_local_cache()

    result = {
        "status": "synced",
        "vault_root": str(vault_root),
        "moved_count": len(moved),
        "moved": moved,
        "skipped_whitelist": skipped_whitelist,
        "plugins_indexed": len(plugins_catalog),
    }
    if not quiet:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


class GitHubAuthOrRateLimitError(RuntimeError):
    """Raised on HTTP 401/403 or GitHub API rate-limit errors to trip circuit breaker."""


def _is_auth_or_rate_limit(msg: str, status_code: int | None = None) -> bool:
    if status_code in (401, 403):
        return True
    low = msg.lower()
    return "401" in low or "403" in low or "rate limit" in low or "bad credentials" in low


def fetch_github_file(repo: str, branch: str, path: str) -> str:
    gh_bin = shutil.which("gh")
    if gh_bin:
        try:
            proc = subprocess.run(
                [gh_bin, "api", f"repos/{repo}/contents/{path}?ref={branch}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=True,
            )
            data = json.loads(proc.stdout)
            if isinstance(data, dict) and data.get("encoding") == "base64" and "content" in data:
                return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        except subprocess.CalledProcessError as exc:
            err_msg = f"{exc.stderr or ''} {exc.stdout or ''}"
            if _is_auth_or_rate_limit(err_msg):
                raise GitHubAuthOrRateLimitError(f"GitHub auth/rate-limit (gh api): {err_msg.strip()[:200]}")
        except Exception:
            pass

    raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{path}"
    headers: dict[str, str] = {"User-Agent": "adaptive-skill-selector/3.0"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    if HAS_REQUESTS:
        resp = requests.get(raw_url, headers=headers, timeout=15)
        if _is_auth_or_rate_limit(resp.text[:200], resp.status_code):
            raise GitHubAuthOrRateLimitError(f"GitHub HTTP {resp.status_code}: {resp.reason}")
        resp.raise_for_status()
        return resp.text

    req = urllib.request.Request(raw_url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if _is_auth_or_rate_limit(str(exc), exc.code):
            raise GitHubAuthOrRateLimitError(f"GitHub HTTP {exc.code}: {exc.reason}") from exc
        raise


def update_vault_from_registry(
    config_path: Path = DEFAULT_CONFIG_PATH,
    plugins_dir: Path = PLUGINS_DIR,
) -> dict[str, Any]:
    cfg = load_config(config_path)
    vault_root = Path(os.path.expanduser(cfg.get("vault_target", "~/skills-vault"))).resolve()
    exclude_dirs = set(cfg.get("exclude_dirs", []))
    registry = load_registry(vault_root)
    plugins_catalog = scan_plugins_catalog(plugins_dir, exclude_dirs)

    plugins_by_dir: dict[str, dict[str, Any]] = {
        v["plugin_skill_dir"]: v for v in plugins_catalog.values()
    }
    plugins_by_name: dict[str, dict[str, Any]] = {}
    for v in plugins_catalog.values():
        plugins_by_name.setdefault(v["name"], v)

    checked = 0
    updated: list[dict[str, Any]] = []
    up_to_date: list[str] = []
    errors: list[dict[str, str]] = []
    circuit_breaker_reason: str | None = None

    for safe_name, meta in list(registry.get("skills", {}).items()):
        source_type = meta.get("source_type")
        vault_dir = Path(meta.get("vault_path") or (vault_root / safe_name))
        current_skill_md = vault_dir / "SKILL.md"
        current_hash = sha256_file(current_skill_md) if current_skill_md.is_file() else meta.get("sha256", "")

        if source_type == "plugin":
            checked += 1
            plugin_info = plugins_by_dir.get(meta.get("plugin_skill_dir", "")) or plugins_by_name.get(safe_name)
            if not plugin_info:
                errors.append({"skill": safe_name, "error": "No source in ~/.claude/plugins/"})
                continue

            if plugin_info["sha256"] == current_hash:
                up_to_date.append(safe_name)
                continue

            src_dir = Path(plugin_info["plugin_skill_dir"])
            staging = Path(tempfile.mkdtemp(prefix=".tmp_vault_upd_", dir=str(vault_root)))
            try:
                staged_skill = staging / safe_name
                shutil.copytree(
                    src_dir,
                    staged_skill,
                    ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
                )
                if not (staged_skill / "SKILL.md").is_file():
                    raise FileNotFoundError("Missing SKILL.md in the new plugin version")
                backup_path = None
                if vault_dir.exists():
                    backup_path = str(backup_existing_vault_skill(vault_root, vault_dir, safe_name))
                move_safe(staged_skill, vault_dir)
                meta["sha256"] = plugin_info["sha256"]
                meta["updated_at"] = datetime.now(timezone.utc).isoformat()
                updated.append({"skill": safe_name, "source_type": "plugin", "backup": backup_path})
            except Exception as exc:
                errors.append({"skill": safe_name, "error": str(exc)})
            finally:
                if staging.exists():
                    rmtree_safe(staging)

        elif source_type == "github" and meta.get("repo"):
            checked += 1
            repo = meta["repo"]
            branch = meta.get("branch", "main")
            rel_folder = meta.get("skill_path", "").strip("/")
            md_rel = f"{rel_folder}/SKILL.md" if rel_folder else "SKILL.md"
            try:
                remote_content = fetch_github_file(repo, branch, md_rel)
                remote_hash = sha256_text(remote_content)
                if remote_hash == current_hash:
                    up_to_date.append(safe_name)
                    continue

                staging = Path(tempfile.mkdtemp(prefix=".tmp_vault_upd_", dir=str(vault_root)))
                try:
                    staged_skill = staging / safe_name
                    if vault_dir.exists():
                        shutil.copytree(vault_dir, staged_skill)
                    else:
                        staged_skill.mkdir(parents=True, exist_ok=True)
                    (staged_skill / "SKILL.md").write_text(remote_content, encoding="utf-8")

                    backup_path = None
                    if vault_dir.exists():
                        backup_path = str(backup_existing_vault_skill(vault_root, vault_dir, safe_name))
                    move_safe(staged_skill, vault_dir)
                    meta["sha256"] = remote_hash
                    meta["updated_at"] = datetime.now(timezone.utc).isoformat()
                    updated.append({"skill": safe_name, "source_type": "github", "backup": backup_path})
                finally:
                    if staging.exists():
                        rmtree_safe(staging)
            except GitHubAuthOrRateLimitError as exc:
                circuit_breaker_reason = str(exc)
                errors.append({"skill": safe_name, "error": circuit_breaker_reason})
                print(
                    json.dumps(
                        {"warning": f"GitHub circuit breaker: {circuit_breaker_reason}. Further requests aborted."},
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                break
            except Exception as exc:
                errors.append({"skill": safe_name, "error": str(exc)})

    save_registry(vault_root, registry)
    if updated:
        invalidate_local_cache()

    return {
        "status": "aborted_rate_limit" if circuit_breaker_reason else "vault_updated",
        "vault_root": str(vault_root),
        "checked": checked,
        "updated_count": len(updated),
        "updated": updated,
        "up_to_date": up_to_date,
        "circuit_breaker_triggered": bool(circuit_breaker_reason),
        "circuit_breaker_reason": circuit_breaker_reason,
        "errors": errors,
    }


def main() -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Sync newly installed global skills into ~/skills-vault/ and update vault.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.json")
    parser.add_argument("--quiet", action="store_true", help="Quiet mode for Claude Code hooks")
    parser.add_argument("--fast", action="store_true", help="Fast mode for PostToolUse (<1ms, skips scanning ~/.claude/plugins/)")
    parser.add_argument("--update-vault", action="store_true", help="Check for updates to skills listed in .vault-registry.json")
    args = parser.parse_args()

    cfg_path = Path(os.path.expanduser(args.config))
    if args.update_vault:
        res = update_vault_from_registry(cfg_path)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    sync_vault(cfg_path, quiet=args.quiet, fast=args.fast)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

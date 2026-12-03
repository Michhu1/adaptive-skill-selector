#!/usr/bin/env python3
"""
adaptive-skill-selector: index_and_match.py
Fast local/GitHub skill filter, 12-category Category Gate, BM25 + PL/EN sorter,
atomic install, Context Swap (--swap), and manifest-based --cleanup.
"""

from __future__ import annotations

import argparse
import base64
import difflib
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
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
CACHE_SCHEMA_VERSION = 4
INSTALLED_PLUGINS_FILE = Path(os.path.expanduser("~/.claude/plugins/installed_plugins.json"))
DEFAULT_SKILLS_VAULT_HINT = "~/skills-vault"
MAX_INDEX_CHARS = 262144
MANIFEST_FILENAME = ".adaptive-manifest.json"
LOCK_FILENAME = ".adaptive.lock"

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have",
    "in", "is", "it", "its", "of", "on", "or", "that", "the", "to", "use", "using",
    "was", "were", "will", "with", "when", "this", "these", "those", "you", "your",
    "i", "w", "z", "na", "do", "od", "po", "za", "lub", "oraz", "aby", "jak", "ten",
    "ta", "to", "sie", "się", "jest", "dla", "przez", "przy", "nie", "tak", "czy",
}

GENERIC_FLUFF_PHRASES = [
    "best practices",
    "follow industry standards",
    "write clean code",
    "ensure high quality",
    "as needed",
    "etc.",
    "various tasks",
    "general purpose",
    "anything you need",
    "do your best",
]

# Bidirectional PL <-> EN IT & general synonym groups
SYNONYM_GROUPS: list[set[str]] = [
    {"migracje", "migracja", "migracji", "migrations", "migration", "alembic"},
    {"baza", "bazy", "bazodanowych", "database", "databases", "db"},
    {"postgres", "postgresql", "psql", "asyncpg"},
    {"uwierzytelnianie", "autoryzacja", "auth", "authentication", "authorization", "jwt", "oauth", "rbac"},
    {"testy", "test", "testami", "testów", "testow", "testach", "testowanie", "testing", "pytest", "vitest", "jest", "playwright", "e2e", "qa"},
    {"diagramy", "diagram", "diagrams", "mermaid", "flowchart", "erd", "architektura", "architecture"},
    {"wdrożenie", "wdrozenie", "wdrażanie", "deployment", "deploy", "ci", "cd", "docker", "kubernetes", "k8s"},
    {"wydajność", "wydajnosc", "optymalizacja", "performance", "optimization", "benchmark", "profiling"},
    {"frontend", "ui", "interfejs", "komponenty", "components", "nextjs", "react", "tailwind", "css", "a11y"},
    {"backend", "api", "rest", "graphql", "serwer", "server", "fastapi", "endpoint", "endpointy"},
    {"agenci", "agent", "agents", "ai", "llm", "mcp", "prompt", "prompts", "rag"},
    {"bezpieczeństwo", "bezpieczenstwo", "security", "owasp", "xss", "csrf"},
    {"workflow", "workflows", "n8n", "zapier", "automation", "automatyzacja", "webhook", "webhooks"},
    {"remote", "zdalny", "ssh", "rdp", "vnc", "tunnel", "tunelowanie", "tailscale", "wireguard"},
    {"wideo", "video", "montaż", "montaz", "ffmpeg", "audio", "napisy", "subtitles", "lektor"},
    {"marketing", "seo", "copywriting", "ecommerce", "e-commerce", "finanse", "finance"},
    {"sekret", "sekrety", "sekretów", "secret", "secrets", "credentials", "vault", "hasła", "hasla"},
    {"przegląd", "przeglad", "review", "audit", "audyt"},
    {"monitoring", "monitorowanie", "observability", "prometheus", "grafana", "alerting", "logi", "logs"},
    {"vps", "hosting", "self-hosting", "self-hosted", "serwerze"},
    {"dostępność", "dostepnosc", "accessibility", "a11y", "wcag"},
]

# Polish inflection: "bezpieczeństwa", "monitoringiem", "webhookiem" should reach the same
# synonym group as their base form. Matched by a shared prefix (see expand_query_terms).
_ALL_SYNONYM_TERMS: list[str] = sorted({t for g in SYNONYM_GROUPS for t in g}, key=len, reverse=True)


def stem_lookup(token: str) -> str | None:
    """Return a known synonym term that `token` is an inflected form of, or None."""
    if token in SYNONYM_MAP or len(token) < 5:
        return None
    for term in _ALL_SYNONYM_TERMS:
        if len(term) < 5:
            continue
        common = 0
        for a, b in zip(token, term):
            if a != b:
                break
            common += 1
        if (token.startswith(term) and len(token) - len(term) <= 4) or common >= max(6, len(term) - 2):
            return term
    return None

SYNONYM_MAP: dict[str, set[str]] = {}
for _group in SYNONYM_GROUPS:
    for _term in _group:
        SYNONYM_MAP.setdefault(_term, set()).update(_group)

# Clean keywords without poisoning single words ("make", "model", "access", "audit", "pipeline", "integration")
CATEGORY_KEYWORDS: dict[str, set[str]] = {
    "ai-agents-llm": {
        "ai", "llm", "llms", "agent", "agents", "agenci", "mcp", "langchain", "langgraph",
        "rag", "embedding", "embeddings", "vector", "prompt", "prompts", "openai",
        "anthropic", "claude", "gemini", "huggingface", "eval", "evals",
    },
    "automation-workflows": {
        "n8n", "zapier", "integromat", "workflow", "workflows", "webhook", "webhooks",
        "automation", "automatyzacja", "queue", "kolejki", "cron", "trigger", "triggers",
    },
    "coding-backend": {
        "backend", "api", "rest", "graphql", "fastapi", "django", "flask", "express",
        "nestjs", "node", "nodejs", "python", "endpoint", "endpointy", "grpc",
        "microservice", "microservices", "pydantic", "middleware", "server", "serwer",
        "rust", "cargo", "golang", "c++", "cmake", "csharp", ".net",
    },
    "coding-frontend": {
        "frontend", "ui", "ux", "react", "nextjs", "next", "vue", "svelte", "angular",
        "tailwind", "css", "html", "tsx", "jsx", "wcag", "a11y", "dostępność",
        "komponenty", "components", "layout", "responsive", "formularze", "forms",
        "expo", "react-native", "flutter", "ios", "android", "swift", "kotlin",
    },
    "database-data": {
        "database", "baza", "bazy", "bazodanowych", "sql", "postgres", "postgresql",
        "mysql", "sqlite", "mongodb", "redis", "sqlalchemy", "prisma", "drizzle",
        "alembic", "migrations", "migracje", "orm", "query", "schema", "schematy",
    },
    "infra-remote-devops": {
        "ssh", "remote", "zdalny", "rdp", "vnc", "tunnel", "tunelowanie", "tailscale",
        "wireguard", "vpn", "devops", "docker", "kubernetes", "k8s", "helm",
        "terraform", "ansible", "ci", "cd", "nginx", "deployment", "deploy",
        "linux", "network", "sieci", "siec", "monitoring", "prometheus", "grafana",
    },
    "security-auth": {
        "security", "bezpieczeństwo", "bezpieczenstwo", "auth", "authentication",
        "authorization", "uwierzytelnianie", "autoryzacja", "oauth", "jwt", "rbac",
        "uprawnienia", "permissions", "encryption", "szyfrowanie", "owasp",
        "xss", "csrf", "secrets", "pentest", "vulnerability",
    },
    "testing-qa": {
        "test", "tests", "testing", "testy", "testowanie", "pytest", "unittest",
        "jest", "vitest", "playwright", "cypress", "e2e", "integration", "integracyjne",
        "debug", "debugging", "debugowanie", "mock", "coverage", "qa", "assertion",
    },
    "architecture-diagrams": {
        "diagram", "diagrams", "diagramy", "mermaid", "plantuml", "erd", "flowchart",
        "sequence", "architecture", "architektura", "c4", "uml", "wireframe",
    },
    "media-video-audio": {
        "video", "wideo", "montaż", "montaz", "ffmpeg", "audio", "napisy", "subtitles",
        "lektor", "tts", "whisper", "transcribe", "podcast", "render",
    },
    "business-marketing": {
        "marketing", "seo", "copywriting", "ecommerce", "e-commerce", "finanse",
        "finance", "sales", "sprzedaż", "crm", "ads", "conversion",
    },
}

CATEGORY_PHRASES: dict[str, tuple[str, ...]] = {
    "ai-agents-llm": ("llm model", "ai model", "ai agent", "mcp server"),
    "automation-workflows": ("data pipeline", "ci/cd pipeline", "workflow automation", "n8n workflow", "make.com"),
    "infra-remote-devops": ("remote access", "zdalny dostęp", "zdalny dostep", "ci/cd"),
    "security-auth": ("remote access", "security audit", "access control", "kontrola dostępu"),
    "media-video-audio": ("montaż wideo", "montaz wideo", "video editing"),
}

IT_CORE_CATEGORIES: list[str] = [
    "ai-agents-llm",
    "automation-workflows",
    "coding-backend",
    "coding-frontend",
    "database-data",
    "infra-remote-devops",
    "security-auth",
    "testing-qa",
    "architecture-diagrams",
]


@dataclass
class SkillRecord:
    name: str
    description: str
    source: str  # "local" or "github"
    source_tier: str  # "skills-vault", "skills-archive", "plugins", "local", "github"
    source_namespace: str
    location: str
    skill_md_path: str
    body: str
    content_hash: str
    has_scripts: bool = False
    has_references: bool = False
    domains: list[str] = field(default_factory=lambda: ["lifestyle-other"])
    quality_score: float = 1.0
    quality_breakdown: dict[str, Any] = field(default_factory=dict)
    match_score: float = 0.0
    combined_score: float = 0.0
    matched_terms: list[str] = field(default_factory=list)
    github_meta: dict[str, str] = field(default_factory=dict)
    mtime: float = 0.0
    plugin_key: str = ""  # "<marketplace>/<plugin>" for plugin skills, "" otherwise
    plugin_rank: int = 0  # 3 = active install, 2 = marketplace source, 1 = stale cache version
    direct_hits: int = 0  # query words found literally in name/description (no synonyms)
    meta_overlap: float = 0.0  # share of query words (incl. synonyms) present in name/description


def configure_utf8_stdio() -> None:
    """Ensure UTF-8 output on Windows terminals."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


def read_text_safe(path: Path) -> str:
    """Read file safely: try utf-8-sig, fallback to cp1250, then utf-8 with errors='replace'."""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1250"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON atomically via sibling .tmp file and os.replace() with 5x WinError 5/32 retry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        for attempt in range(5):
            try:
                os.replace(str(tmp_path), str(path))
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.15)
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


def remove_path_any(path: Path) -> None:
    for attempt in range(3):
        try:
            if path.is_symlink():
                # Never touch the link target (the vault original); on Windows a directory
                # symlink must be removed with rmdir, not unlink.
                try:
                    path.unlink()
                except (IsADirectoryError, PermissionError, OSError):
                    os.rmdir(str(path))
            elif path.is_file():
                try:
                    os.chmod(str(path), stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
                path.unlink()
            elif path.exists():
                rmtree_safe(path)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.1)


def move_safe(src: Path, dst: Path) -> None:
    for attempt in range(3):
        try:
            shutil.move(str(src), str(dst))
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.1)


def load_config(config_path: Path) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "local_vaults": ["~/skills-vault", "~/.claude/skills-archive", "~/.claude/plugins"],
        "github_repos": [],
        "source_priority": ["skills-vault", "skills-archive", "plugins", "github"],
        "cache_ttl_hours": 24,
        "max_results": 10,
        "min_quality_score": 1.0,
        "exclude_dirs": [
            ".git", "node_modules", "__pycache__", ".venv", "venv", ".cache",
            "tests", "test", "fixtures", "templates", "examples", "__tests__",
        ],
    }
    if not config_path.exists():
        return defaults
    user_cfg = json.loads(read_text_safe(config_path))
    return {**defaults, **user_cfg}


def parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    text = content.lstrip("\ufeff")
    if not text.startswith("---"):
        return {}, content

    lines = text.splitlines()
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break

    if end_idx is None:
        return {}, content

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :]).strip()
    data: dict[str, Any] = {}

    i = 0
    while i < len(fm_lines):
        raw_line = fm_lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue

        match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", raw_line)
        if not match:
            i += 1
            continue

        key = match.group(1).strip()
        val = match.group(2).strip()

        if val in (">-", ">", "|-", "|"):
            block_lines: list[str] = []
            i += 1
            while i < len(fm_lines):
                next_line = fm_lines[i]
                if next_line and not next_line[0].isspace() and re.match(r"^[A-Za-z0-9_-]+\s*:", next_line):
                    break
                block_lines.append(next_line.strip())
                i += 1
            joiner = "\n" if val.startswith("|") else " "
            data[key] = joiner.join(part for part in block_lines if part).strip()
            continue

        if val == "":
            items: list[str] = []
            i += 1
            while i < len(fm_lines):
                next_line = fm_lines[i]
                list_match = re.match(r"^\s*-\s+(.*)$", next_line)
                if list_match:
                    items.append(list_match.group(1).strip().strip("'\""))
                    i += 1
                elif next_line.strip() == "":
                    i += 1
                else:
                    break
            data[key] = items if items else ""
            continue

        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            data[key] = [x.strip().strip("'\"") for x in inner.split(",") if x.strip()]
        else:
            data[key] = val.strip("'\"")
        i += 1

    return data, body


def tokenize(text: str) -> list[str]:
    raw_tokens = re.findall(r"[a-zA-Z0-9ąćęłńóśźżĄĆĘŁŃÓŚŹŻ][a-zA-Z0-9ąćęłńóśźżĄĆĘŁŃÓŚŹŻ_+#.-]*", text.lower())
    tokens: list[str] = []
    for tok in raw_tokens:
        cleaned = tok.strip(".-")
        if len(cleaned) < 2 or cleaned in STOPWORDS:
            continue
        tokens.append(cleaned)
        if "." in cleaned or "-" in cleaned:
            for sub in re.split(r"[.-]+", cleaned):
                if len(sub) >= 2 and sub not in STOPWORDS and sub != cleaned:
                    tokens.append(sub)
    return tokens


def classify_categories(name: str, description: str, body: str) -> list[str]:
    """
    Assign 1-3 categories from the 12-category taxonomy.
    Lowers threshold to >= 1 when matched in name or description so short concrete skills
    (e.g. ffmpeg) are not pushed into lifestyle-other.
    """
    name_tokens = set(tokenize(name))
    desc_tokens = set(tokenize(description))
    body_tokens = set(tokenize(body))
    lower_all = f"{name} {description} {body}".lower()

    lower_meta = f"{name} {description}".lower()

    # Name/description decide the category. The body only breaks ties or helps skills
    # whose metadata says nothing, so a long body full of generic words ("schema",
    # "query", "server") no longer drags e.g. nextjs-app into database-data.
    meta_scored: list[tuple[float, str]] = []
    body_only: list[tuple[float, str]] = []
    for cat, keywords in CATEGORY_KEYWORDS.items():
        meta_hits = len(name_tokens & keywords) * 4 + len(desc_tokens & keywords) * 2
        meta_hits += sum(3 for phrase in CATEGORY_PHRASES.get(cat, ()) if phrase in lower_meta)
        body_hits = len(body_tokens & keywords) + sum(
            2 for phrase in CATEGORY_PHRASES.get(cat, ()) if phrase in lower_all
        )
        if meta_hits >= 2:
            meta_scored.append((meta_hits + min(body_hits, 6) * 0.25, cat))
        elif body_hits >= 4:
            body_only.append((float(body_hits), cat))

    if meta_scored:
        meta_scored.sort(reverse=True)
        top_weight = meta_scored[0][0]
        return [c for w, c in meta_scored[:3] if w >= top_weight * 0.5]
    if body_only:
        body_only.sort(reverse=True)
        return [body_only[0][1]]
    return ["lifestyle-other"]


def classify_domains(name: str, description: str, body: str) -> list[str]:
    return classify_categories(name, description, body)


def detect_query_categories(query: str) -> list[str]:
    """Detect matching categories for a query using PL<->EN synonyms and phrases."""
    q_tokens = tokenize(query)
    expanded_tokens: set[str] = set(q_tokens)
    for tok in q_tokens:
        base = stem_lookup(tok) or tok
        expanded_tokens.add(base)
        expanded_tokens.update(SYNONYM_MAP.get(base, ()))

    q_lower = query.lower()
    matched: list[tuple[int, str]] = []
    for cat, keywords in CATEGORY_KEYWORDS.items():
        hits = len(expanded_tokens & keywords)
        for phrase in CATEGORY_PHRASES.get(cat, ()):
            if phrase in q_lower:
                hits += 2
        if hits >= 1:
            matched.append((hits, cat))

    matched.sort(reverse=True)
    return [c for _, c in matched]


def evaluate_quality(
    name: str,
    description: str,
    body: str,
    has_scripts: bool,
    has_references: bool,
) -> tuple[float, dict[str, Any]]:
    words = re.findall(r"\b\w+\b", body)
    word_count = len(words)

    numbered_steps = len(re.findall(r"(?m)^\s*(?:\d+\.|###?\s+Step|###?\s+Krok)", body))
    bullet_items = len(re.findall(r"(?m)^\s*[-*]\s+", body))
    code_blocks = len(re.findall(r"```", body)) // 2
    headings = len(re.findall(r"(?m)^#{1,4}\s+\S+", body))
    inline_cmds = len(re.findall(r"`[^`\n]{3,}`", body))

    lower_body = body.lower()
    fluff_hits = sum(1 for phrase in GENERIC_FLUFF_PHRASES if phrase in lower_body)

    score = 1.0
    desc_words = len(description.split())
    if desc_words >= 12:
        score += 1.5
    elif desc_words >= 5:
        score += 0.8

    if word_count >= 250:
        score += 2.5
    elif word_count >= 120:
        score += 1.8
    elif word_count >= 50:
        score += 1.0
    elif word_count >= 20:
        score += 0.4

    if numbered_steps >= 3:
        score += 1.3
    elif numbered_steps >= 1 or bullet_items >= 4:
        score += 0.7

    if headings >= 2:
        score += 0.6
    if code_blocks >= 1 or inline_cmds >= 3:
        score += 0.6

    if has_scripts:
        score += 2.0
    if has_references:
        score += 0.5

    if word_count < 15:
        score = min(score, 2.0)
    score -= min(1.5, fluff_hits * 0.5)

    final_score = round(max(1.0, min(10.0, score)), 2)
    breakdown = {
        "word_count": word_count,
        "numbered_steps": numbered_steps,
        "code_blocks": code_blocks,
        "headings": headings,
        "has_scripts": has_scripts,
        "has_references": has_references,
        "fluff_hits": fluff_hits,
    }
    return final_score, breakdown


def detect_source_tier(vault_path: Path) -> str:
    parts_lower = [p.lower() for p in vault_path.parts]
    if "skills-vault" in parts_lower:
        return "skills-vault"
    if "skills-archive" in parts_lower:
        return "skills-archive"
    if "plugins" in parts_lower:
        return "plugins"
    return "local"


def derive_source_namespace(skill_dir: Path, vault_path: Path, tier: str) -> str:
    try:
        rel = skill_dir.relative_to(vault_path)
        parts = rel.parts
        if tier == "plugins" and len(parts) >= 3 and parts[0] in ("cache", "marketplaces"):
            return f"plugins:{parts[1]}/{parts[2]}"
        if tier == "plugins" and parts:
            return f"plugins:{parts[0]}"
        if len(parts) >= 2:
            return f"{tier}:{parts[-2]}"
    except Exception:
        pass
    return tier


def load_active_plugin_paths() -> list[str]:
    """Install paths of the plugin versions Claude Code actually uses (installed_plugins.json)."""
    try:
        data = json.loads(read_text_safe(INSTALLED_PLUGINS_FILE))
    except Exception:
        return []
    plugins = data.get("plugins", data) if isinstance(data, dict) else {}
    paths: list[str] = []
    if isinstance(plugins, dict):
        for entries in plugins.values():
            for entry in entries if isinstance(entries, list) else [entries]:
                if isinstance(entry, dict) and entry.get("installPath"):
                    paths.append(os.path.normcase(str(Path(entry["installPath"]).resolve())))
    return paths


def derive_plugin_identity(skill_dir: Path, vault_path: Path, active_paths: list[str]) -> tuple[str, int]:
    """
    Return ("<marketplace>/<plugin>", rank) for a skill inside ~/.claude/plugins.
    rank: 3 = active installed version, 2 = marketplace source copy, 1 = stale cached version.
    """
    try:
        parts = skill_dir.relative_to(vault_path).parts
    except ValueError:
        return "", 0
    if not parts:
        return "", 0
    norm_dir = os.path.normcase(str(skill_dir))
    is_active = any(norm_dir == p or norm_dir.startswith(p + os.sep) for p in active_paths)
    if parts[0] == "cache" and len(parts) >= 3:
        return f"{parts[1]}/{parts[2]}", 3 if is_active else 1
    if parts[0] == "marketplaces" and len(parts) >= 2:
        plugin = ""
        for marker in ("plugins", "external_plugins"):
            if marker in parts[2:]:
                idx = parts.index(marker, 2)
                if idx + 1 < len(parts):
                    plugin = parts[idx + 1]
                    break
        return f"{parts[1]}/{plugin or parts[1]}", 2
    return f"{parts[0]}", 1


def load_local_cache(use_cache: bool) -> dict[str, dict[str, Any]]:
    if not use_cache or not LOCAL_CACHE_FILE.exists():
        return {}
    try:
        data = json.loads(read_text_safe(LOCAL_CACHE_FILE))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_local_cache(cache_data: dict[str, dict[str, Any]]) -> None:
    try:
        atomic_write_json(LOCAL_CACHE_FILE, cache_data)
    except OSError:
        pass


def scan_local_vaults(vaults: list[str], exclude_dirs: set[str], use_cache: bool = True) -> list[SkillRecord]:
    """Recursively scan local directories for SKILL.md using mtime cache and pruning dead paths."""
    records: list[SkillRecord] = []
    seen_dirs: set[Path] = set()
    cache = load_local_cache(use_cache)
    new_cache: dict[str, dict[str, Any]] = {}
    cache_dirty = False
    live_keys: set[str] = set()
    active_plugin_paths = load_active_plugin_paths()

    for raw_vault in vaults:
        vault_path = Path(os.path.expanduser(raw_vault)).resolve()
        if not vault_path.exists() or not vault_path.is_dir():
            continue

        vault_tier = detect_source_tier(vault_path)

        for root, dirs, files in os.walk(vault_path):
            dirs[:] = [d for d in dirs if d not in exclude_dirs and not d.startswith(".git")]
            if "SKILL.md" not in files:
                continue

            skill_dir = Path(root).resolve()
            if skill_dir in seen_dirs:
                continue
            seen_dirs.add(skill_dir)

            skill_md = skill_dir / "SKILL.md"
            try:
                mtime = skill_md.stat().st_mtime
            except OSError:
                continue

            cache_key = str(skill_md)
            live_keys.add(cache_key)
            cached = cache.get(cache_key)
            scripts_dir = skill_dir / "scripts"
            has_scripts = scripts_dir.is_dir() and any(scripts_dir.iterdir())
            has_references = (skill_dir / "references").is_dir() or (skill_dir / "examples").is_dir()
            src_ns = derive_source_namespace(skill_dir, vault_path, vault_tier)
            plugin_key, plugin_rank = (
                derive_plugin_identity(skill_dir, vault_path, active_plugin_paths)
                if vault_tier == "plugins"
                else ("", 0)
            )
            extra = {"mtime": mtime, "plugin_key": plugin_key, "plugin_rank": plugin_rank}

            if (
                cached
                and cached.get("schema_version") == CACHE_SCHEMA_VERSION
                and cached.get("mtime") == mtime
                and cached.get("has_scripts") == has_scripts
                and cached.get("has_references") == has_references
                and "content_hash" in cached
            ):
                new_cache[cache_key] = cached
                records.append(
                    SkillRecord(
                        name=cached["name"],
                        description=cached["description"],
                        source="local",
                        source_tier=vault_tier,
                        source_namespace=src_ns,
                        location=str(skill_dir),
                        skill_md_path=cache_key,
                        body=cached["body"],
                        content_hash=cached["content_hash"],
                        has_scripts=has_scripts,
                        has_references=has_references,
                        domains=cached.get("domains", ["lifestyle-other"]),
                        quality_score=cached["quality_score"],
                        quality_breakdown=cached["quality_breakdown"],
                        **extra,
                    )
                )
                continue

            try:
                content = read_text_safe(skill_md)[:MAX_INDEX_CHARS]
            except OSError:
                continue

            content_hash = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
            fm, body = parse_frontmatter(content)
            name = str(fm.get("name") or skill_dir.name).strip()
            description = str(fm.get("description") or "").strip()
            domains = classify_categories(name, description, body)
            q_score, q_breakdown = evaluate_quality(name, description, body, has_scripts, has_references)

            entry = {
                "schema_version": CACHE_SCHEMA_VERSION,
                "mtime": mtime,
                "name": name,
                "description": description,
                "body": body,
                "content_hash": content_hash,
                "has_scripts": has_scripts,
                "has_references": has_references,
                "domains": domains,
                "quality_score": q_score,
                "quality_breakdown": q_breakdown,
            }
            new_cache[cache_key] = entry
            cache_dirty = True

            records.append(
                SkillRecord(
                    name=name,
                    description=description,
                    source="local",
                    source_tier=vault_tier,
                    source_namespace=src_ns,
                    location=str(skill_dir),
                    skill_md_path=cache_key,
                    body=body,
                    content_hash=content_hash,
                    has_scripts=has_scripts,
                    has_references=has_references,
                    domains=domains,
                    quality_score=q_score,
                    quality_breakdown=q_breakdown,
                    **extra,
                )
            )

    # Prune dead cache entries (paths no longer on disk)
    if set(cache.keys()) - live_keys:
        cache_dirty = True

    if cache_dirty:
        save_local_cache(new_cache)
    return records


def http_get_json(url: str, headers: dict[str, str] | None = None, timeout: int = 15) -> Any:
    req_headers = {"User-Agent": "adaptive-skill-selector/3.0", **(headers or {})}
    if HAS_REQUESTS:
        resp = requests.get(url, headers=req_headers, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_get_text(url: str, headers: dict[str, str] | None = None, timeout: int = 15) -> str:
    req_headers = {"User-Agent": "adaptive-skill-selector/3.0", **(headers or {})}
    if HAS_REQUESTS:
        resp = requests.get(url, headers=req_headers, timeout=timeout)
        resp.raise_for_status()
        return resp.text
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def gh_api_json(endpoint: str) -> Any | None:
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return None
    try:
        proc = subprocess.run(
            [gh_bin, "api", endpoint],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=True,
        )
        return json.loads(proc.stdout)
    except Exception:
        return None


def fetch_github_repo_tree(repo: str, branch: str) -> list[dict[str, Any]]:
    endpoint = f"repos/{repo}/git/trees/{branch}?recursive=1"
    data = gh_api_json(endpoint)
    if data is None:
        api_url = f"https://api.github.com/{endpoint}"
        headers: dict[str, str] = {"Accept": "application/vnd.github+json"}
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = http_get_json(api_url, headers=headers)
    return data.get("tree", []) if isinstance(data, dict) else []


def fetch_github_file_text(repo: str, branch: str, path: str) -> str:
    gh_data = gh_api_json(f"repos/{repo}/contents/{path}?ref={branch}")
    if isinstance(gh_data, dict) and gh_data.get("encoding") == "base64" and "content" in gh_data:
        return base64.b64decode(gh_data["content"]).decode("utf-8", errors="replace")
    raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{path}"
    headers: dict[str, str] = {}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return http_get_text(raw_url, headers=headers)


def load_github_skills(
    github_repos: list[dict[str, Any]],
    cache_ttl_hours: float,
    use_cache: bool = True,
) -> list[SkillRecord]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    records: list[SkillRecord] = []

    for entry in github_repos:
        if not entry.get("enabled", True):
            continue
        repo = entry.get("repo", "").strip()
        if not repo or "/" not in repo:
            continue
        branch = entry.get("branch", "main").strip() or "main"
        skills_prefix = entry.get("skills_path", "").strip("/")

        cache_key = hashlib.sha256(f"{repo}@{branch}/{skills_prefix}".encode("utf-8")).hexdigest()[:16]
        cache_file = CACHE_DIR / f"gh_{cache_key}.json"

        cached_items: list[dict[str, Any]] | None = None
        if use_cache and cache_file.exists():
            age_hours = (time.time() - cache_file.stat().st_mtime) / 3600.0
            if age_hours <= cache_ttl_hours:
                try:
                    cached_items = json.loads(read_text_safe(cache_file))
                except Exception:
                    cached_items = None

        if cached_items is None:
            try:
                tree = fetch_github_repo_tree(repo, branch)
            except Exception as exc:
                print(
                    json.dumps({"warning": f"Failed to fetch the GitHub tree for {repo}: {exc}"}),
                    file=sys.stderr,
                )
                continue

            all_paths = {item.get("path", "") for item in tree if item.get("type") == "blob"}
            skill_md_paths = [
                p
                for p in sorted(all_paths)
                if (p.endswith("/SKILL.md") or p == "SKILL.md")
                and (not skills_prefix or p.startswith(f"{skills_prefix}/") or p == f"{skills_prefix}/SKILL.md")
            ]

            cached_items = []
            for md_path in skill_md_paths:
                skill_folder = md_path.rsplit("/", 1)[0] if "/" in md_path else ""
                try:
                    content = fetch_github_file_text(repo, branch, md_path)[:MAX_INDEX_CHARS]
                except Exception:
                    continue

                scripts_prefix = f"{skill_folder}/scripts/" if skill_folder else "scripts/"
                refs_prefix = f"{skill_folder}/references/" if skill_folder else "references/"
                cached_items.append(
                    {
                        "repo": repo,
                        "branch": branch,
                        "skill_folder": skill_folder,
                        "md_path": md_path,
                        "content": content,
                        "has_scripts": any(p.startswith(scripts_prefix) for p in all_paths),
                        "has_references": any(p.startswith(refs_prefix) for p in all_paths),
                    }
                )

            try:
                atomic_write_json(cache_file, cached_items)
            except OSError:
                pass

        for item in cached_items:
            content = item.get("content", "")[:MAX_INDEX_CHARS]
            content_hash = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
            fm, body = parse_frontmatter(content)
            skill_folder = item.get("skill_folder", "")
            fallback_name = skill_folder.rsplit("/", 1)[-1] if skill_folder else repo.split("/")[-1]
            name = str(fm.get("name") or fallback_name).strip()
            description = str(fm.get("description") or "").strip()
            has_scripts = bool(item.get("has_scripts", False))
            has_references = bool(item.get("has_references", False))

            domains = classify_categories(name, description, body)
            q_score, q_breakdown = evaluate_quality(name, description, body, has_scripts, has_references)
            gh_uri = f"github:{repo}@{branch}/{skill_folder}".rstrip("/")
            web_url = f"https://github.com/{repo}/tree/{branch}/{skill_folder}".rstrip("/")
            records.append(
                SkillRecord(
                    name=name,
                    description=description,
                    source="github",
                    source_tier="github",
                    source_namespace=f"github:{repo}",
                    location=gh_uri,
                    skill_md_path=web_url,
                    body=body,
                    content_hash=content_hash,
                    has_scripts=has_scripts,
                    has_references=has_references,
                    domains=domains,
                    quality_score=q_score,
                    quality_breakdown=q_breakdown,
                    github_meta={"repo": repo, "branch": branch, "folder": skill_folder},
                )
            )
    return records


def normalize_skill_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or name.lower()


def deduplicate_skills(skills: list[SkillRecord], priority_order: list[str]) -> list[SkillRecord]:
    """
    Collapse copies of the same skill to one entry, preferring (in order): source priority,
    the plugin version Claude Code actually has installed, the newest file, higher quality.

    A copy counts as the same skill when it has
      1. the same name and identical content, or
      2. the same name inside the same plugin (other cached versions / marketplace copy), or
      3. the same name and the same description (forks and mirrors of one skill).
    Different tools that only share a name (different description) both survive.
    """
    rank_map = {tier: idx for idx, tier in enumerate(priority_order)}

    def preference(s: SkillRecord) -> tuple[int, int, float, float]:
        return (rank_map.get(s.source_tier, len(rank_map)), -s.plugin_rank, -s.mtime, -s.quality_score)

    def collapse(items: list[SkillRecord], key_fn) -> list[SkillRecord]:
        best: dict[Any, SkillRecord] = {}
        passthrough: list[SkillRecord] = []
        for s in items:
            key = key_fn(s)
            if key is None:
                passthrough.append(s)
                continue
            if key not in best or preference(s) < preference(best[key]):
                best[key] = s
        return list(best.values()) + passthrough

    result = collapse(skills, lambda s: (normalize_skill_name(s.name), s.content_hash))
    result = collapse(
        result,
        lambda s: (s.plugin_key, normalize_skill_name(s.name)) if s.plugin_key else None,
    )
    result = collapse(
        result,
        lambda s: (normalize_skill_name(s.name), " ".join(s.description.lower().split())[:300])
        if s.description.strip()
        else None,
    )
    return result


def expand_query_terms(query_tokens: list[str]) -> list[tuple[str, float]]:
    weighted: dict[str, float] = {}
    for tok in query_tokens:
        weighted[tok] = max(weighted.get(tok, 0.0), 1.0)
        base = stem_lookup(tok)
        if base:
            weighted[base] = max(weighted.get(base, 0.0), 0.9)
            tok = base
        for alias in SYNONYM_MAP.get(tok, ()):
            if alias != tok:
                weighted[alias] = max(weighted.get(alias, 0.0), 0.5)
    return list(weighted.items())


def rank_skills_bm25(skills: list[SkillRecord], query: str, k1: float = 1.5, b: float = 0.75) -> list[SkillRecord]:
    if not skills:
        return []

    query_tokens = tokenize(query)
    if not query_tokens:
        for s in skills:
            s.match_score = 0.0
            s.combined_score = round(s.quality_score / 10.0, 4)
        return sorted(skills, key=lambda x: x.combined_score, reverse=True)

    docs_tokens: list[list[str]] = []
    docs_tf: list[Counter[str]] = []
    for s in skills:
        weighted_text = f"{s.name} {s.name} {s.name} {s.description} {s.description} {s.body}"
        toks = tokenize(weighted_text)
        docs_tokens.append(toks)
        docs_tf.append(Counter(toks))

    num_docs = len(docs_tokens)
    avgdl = sum(len(t) for t in docs_tokens) / max(1, num_docs)

    df: Counter[str] = Counter()
    for tf_counter in docs_tf:
        for term in tf_counter:
            df[term] += 1

    expanded_query = expand_query_terms(query_tokens)
    expanded_set = {term for term, _ in expanded_query}
    query_set = set(query_tokens)

    def idf_of(term: str) -> float:
        doc_freq = df.get(term, 0)
        return math.log((num_docs - doc_freq + 0.5) / (doc_freq + 0.5) + 1.0)

    max_idf = math.log(num_docs + 1.0) or 1.0
    term_rarity = {t: idf_of(t) / max_idf for t in query_set}

    raw_scores: list[float] = []
    matched_terms_list: list[list[str]] = []
    for s, toks, tf_counter in zip(skills, docs_tokens, docs_tf):
        dl = len(toks)
        bm25 = 0.0
        hits: list[str] = []
        for term, q_weight in expanded_query:
            tf = tf_counter.get(term, 0)
            if tf == 0:
                continue
            hits.append(term)
            doc_freq = df.get(term, 0)
            idf = math.log((num_docs - doc_freq + 0.5) / (doc_freq + 0.5) + 1.0)
            denom = tf + k1 * (1.0 - b + b * (dl / max(1.0, avgdl)))
            bm25 += q_weight * idf * ((tf * (k1 + 1.0)) / denom)

        name_tokens = set(tokenize(s.name))
        desc_tokens = set(tokenize(s.description))
        meta_tokens = name_tokens | desc_tokens
        overlap = len(expanded_set & meta_tokens) / max(1, len(set(query_tokens)))
        # Literal query words (no synonyms) in the name/description weigh most:
        # "playwright" in the query must lift skills that say "Playwright" themselves.
        # Weighted by rarity: "playwright" or "fastapi" count fully, a word found in half of
        # all skills ("api", "test") counts little, so it cannot carry an unrelated skill.
        name_hit_terms = query_set & name_tokens
        desc_hit_terms = (query_set - name_tokens) & desc_tokens
        direct_weight = sum(4.0 * term_rarity[t] for t in name_hit_terms) + sum(
            2.0 * term_rarity[t] for t in desc_hit_terms
        )
        s.direct_hits = sum(1 for t in name_hit_terms | desc_hit_terms if term_rarity[t] >= 0.35)
        s.meta_overlap = round(overlap, 3)
        raw_scores.append(bm25 + overlap * 1.0 + direct_weight)
        matched_terms_list.append(sorted(set(hits)))

    max_raw = max(raw_scores) if raw_scores else 0.0
    for s, raw, hits in zip(skills, raw_scores, matched_terms_list):
        if raw <= 0.0 or max_raw <= 0.0:
            match_score = 0.0
            combined = (s.quality_score / 10.0) * 0.1
        else:
            norm_rel = raw / max_raw
            norm_sat = raw / (raw + 3.0)
            match_score = min(1.0, 0.55 * norm_rel + 0.45 * norm_sat)
            combined = match_score * 0.75 + (s.quality_score / 10.0) * 0.25

        s.match_score = round(match_score, 4)
        s.combined_score = round(combined, 4)
        s.matched_terms = hits

    return sorted(skills, key=lambda x: (x.combined_score, x.quality_score), reverse=True)


def load_manifest(target_root: Path) -> dict[str, Any]:
    manifest_path = target_root / MANIFEST_FILENAME
    if not manifest_path.exists():
        return {"managed": {}}
    try:
        data = json.loads(read_text_safe(manifest_path))
        if isinstance(data, dict) and isinstance(data.get("managed"), dict):
            return data
    except Exception:
        pass
    return {"managed": {}}


def save_manifest(target_root: Path, manifest: dict[str, Any]) -> None:
    atomic_write_json(target_root / MANIFEST_FILENAME, manifest)


@contextmanager
def target_lock(target_root: Path, timeout_sec: float = 5.0, stale_sec: float = 30.0):
    """Cross-process file lock (.adaptive.lock) in target_root with stale lock recovery."""
    target_root.mkdir(parents=True, exist_ok=True)
    lock_path = target_root / LOCK_FILENAME
    deadline = time.monotonic() + timeout_sec
    acquired = False

    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()}:{time.time()}\n".encode("ascii"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > stale_sec:
                    try:
                        lock_path.unlink()
                    except OSError:
                        pass
                    continue
            except OSError:
                continue

            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Could not acquire lock {lock_path} within {timeout_sec}s."
                )
            time.sleep(0.05)

    try:
        yield
    finally:
        if acquired and lock_path.exists():
            try:
                lock_path.unlink()
            except OSError:
                pass


def sanitize_skill_name(raw_name: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9._-]", "-", raw_name).strip(".-")
    if not safe or safe in (".", ".."):
        raise ValueError(f"Invalid skill name: {raw_name!r}")
    return safe


def parse_github_target(spec: str) -> tuple[str, str, str] | None:
    if spec.startswith("github:"):
        rest = spec[len("github:") :]
        if "@" in rest:
            repo, branch_and_path = rest.split("@", 1)
            branch, folder = branch_and_path.split("/", 1) if "/" in branch_and_path else (branch_and_path, "")
        else:
            parts = rest.split("/", 2)
            repo = "/".join(parts[:2])
            branch = "main"
            folder = parts[2] if len(parts) > 2 else ""
        return repo, branch, folder.strip("/")

    m = re.match(r"^https?://github\.com/([^/]+/[^/]+)/tree/([^/]+)(?:/(.*))?$", spec)
    if m:
        return m.group(1), m.group(2), (m.group(3) or "").strip("/")
    return None


def install_skill_atomic(
    spec: str,
    target_root: Path,
    use_symlink: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    target_root.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(target_root)
    managed = manifest.get("managed", {})

    is_github = spec.startswith("github:") or spec.startswith("http://") or spec.startswith("https://")
    staging_parent = Path(tempfile.mkdtemp(prefix=".tmp_skill_install_", dir=str(target_root)))

    try:
        mode = "copied"
        if is_github:
            parsed = parse_github_target(spec)
            if not parsed:
                raise ValueError(f"Invalid GitHub skill address: {spec}")
            repo, branch, folder = parsed
            tree = fetch_github_repo_tree(repo, branch)
            prefix = f"{folder}/" if folder else ""
            blobs = [
                item["path"]
                for item in tree
                if item.get("type") == "blob" and (not prefix or item.get("path", "").startswith(prefix))
            ]
            if not blobs:
                raise FileNotFoundError(f"No files found in {spec}")

            raw_folder_name = folder.rsplit("/", 1)[-1] if folder else repo.split("/")[-1]
            staged_dir = staging_parent / sanitize_skill_name(raw_folder_name)
            staged_dir.mkdir(parents=True, exist_ok=True)

            for blob_path in blobs:
                rel_path = blob_path[len(prefix) :] if prefix else blob_path
                out_file = staged_dir / rel_path
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(fetch_github_file_text(repo, branch, blob_path), encoding="utf-8")

            skill_md = staged_dir / "SKILL.md"
            if not skill_md.is_file():
                raise FileNotFoundError(f"The folder downloaded from {spec} does not contain SKILL.md")
            fm, body = parse_frontmatter(read_text_safe(skill_md))
            skill_name = str(fm.get("name") or raw_folder_name).strip()
            description = str(fm.get("description") or "").strip()
            domains = classify_categories(skill_name, description, body)
            safe_name = sanitize_skill_name(skill_name)
            mode = "copied_from_github"
        else:
            src_dir = Path(os.path.expanduser(spec)).resolve()
            if not src_dir.exists() or not src_dir.is_dir():
                raise FileNotFoundError(f"Skill directory does not exist: {src_dir}")
            src_skill_md = src_dir / "SKILL.md"
            if not src_skill_md.is_file():
                raise FileNotFoundError(f"Missing SKILL.md in: {src_dir}")

            fm, body = parse_frontmatter(read_text_safe(src_skill_md))
            skill_name = str(fm.get("name") or src_dir.name).strip()
            description = str(fm.get("description") or "").strip()
            domains = classify_categories(skill_name, description, body)
            safe_name = sanitize_skill_name(skill_name)
            staged_dir = staging_parent / safe_name

            if use_symlink:
                try:
                    staged_dir.symlink_to(src_dir, target_is_directory=True)
                    mode = "symlinked"
                except OSError as exc:
                    print(
                        json.dumps({"warning": f"Symlink failed ({exc}), safely falling back to copying."}),
                        file=sys.stderr,
                    )
                    shutil.copytree(
                        src_dir,
                        staged_dir,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".DS_Store"),
                    )
                    mode = "copied_fallback"
            else:
                shutil.copytree(
                    src_dir,
                    staged_dir,
                    ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".DS_Store"),
                )

            if not (staged_dir / "SKILL.md").is_file():
                raise FileNotFoundError(f"SKILL.md verification after staging failed for: {safe_name}")

        dest = (target_root / safe_name).resolve()
        if dest.parent != target_root.resolve():
            raise ValueError(f"Disallowed target path: {dest}")

        if (dest.exists() or dest.is_symlink()) and safe_name not in managed and not force:
            raise PermissionError(
                f"Directory '{safe_name}' already exists in {target_root} and is not managed by "
                f"{MANIFEST_FILENAME}. Use --force to overwrite it."
            )

        if dest.exists() or dest.is_symlink():
            remove_path_any(dest)

        move_safe(staged_dir, dest)

        managed[safe_name] = {
            "name": skill_name,
            "source": spec,
            "domains": domains,
            "mode": mode,
            "installed_at": datetime.now(timezone.utc).isoformat(),
        }
        manifest["managed"] = managed
        save_manifest(target_root, manifest)

        return {
            "status": "installed",
            "name": skill_name,
            "safe_name": safe_name,
            "domains": domains,
            "mode": mode,
            "source": spec,
            "installed_path": str(dest),
        }
    finally:
        if staging_parent.exists():
            rmtree_safe(staging_parent)


def cleanup_managed_skills(target_root: Path) -> dict[str, Any]:
    if not target_root.exists():
        return {"status": "cleaned", "target": str(target_root), "removed": [], "preserved_unmanaged": []}

    manifest = load_manifest(target_root)
    managed = manifest.get("managed", {})
    removed: list[str] = []

    for safe_name in list(managed.keys()):
        candidate = (target_root / safe_name).resolve()
        if candidate.parent == target_root.resolve() and (candidate.exists() or candidate.is_symlink()):
            remove_path_any(candidate)
            removed.append(safe_name)
        managed.pop(safe_name, None)

    manifest["managed"] = managed
    save_manifest(target_root, manifest)

    preserved = [
        p.name
        for p in sorted(target_root.iterdir())
        if p.name != MANIFEST_FILENAME and not p.name.startswith(".tmp_skill_install_")
    ]
    return {
        "status": "cleaned",
        "target": str(target_root),
        "removed": removed,
        "preserved_unmanaged": preserved,
    }


def get_active_project_skills(target_root: Path) -> list[dict[str, Any]]:
    if not target_root.exists():
        return []
    manifest = load_manifest(target_root)
    managed = manifest.get("managed", {})
    active: list[dict[str, Any]] = []
    for p in sorted(target_root.iterdir()):
        if p.name == MANIFEST_FILENAME or p.name.startswith(".tmp_skill_install_"):
            continue
        if not (p.is_dir() or p.is_symlink()):
            continue
        is_managed = p.name in managed
        entry_meta = managed.get(p.name, {})
        active.append(
            {
                "name": p.name,
                "status": "managed" if is_managed else "manual",
                "domains": entry_meta.get("domains", []),
                "installed_at": entry_meta.get("installed_at"),
            }
        )
    return active


def build_local_index(
    cfg: dict[str, Any],
    use_cache: bool = True,
    include_github: bool = True,
    extra_dirs: list[str] | None = None,
) -> tuple[list[SkillRecord], list[SkillRecord]]:
    """Build raw and deduplicated skill lists once per invocation."""
    exclude_dirs = set(cfg.get("exclude_dirs", []))
    priority_order = cfg.get("source_priority", ["skills-vault", "skills-archive", "plugins", "github"])
    skills = scan_local_vaults(list(cfg.get("local_vaults", [])) + list(extra_dirs or []), exclude_dirs, use_cache=use_cache)
    if include_github:
        skills.extend(
            load_github_skills(
                cfg.get("github_repos", []),
                cache_ttl_hours=float(cfg.get("cache_ttl_hours", 24)),
                use_cache=use_cache,
            )
        )
    return skills, deduplicate_skills(skills, priority_order)


def is_remote_spec(spec: str) -> bool:
    return spec.startswith(("github:", "http://", "https://"))


def resolve_skill_spec_from_index(spec: str, deduped_index: list[SkillRecord]) -> str | None:
    """
    Resolve a skill name, qualified <source_namespace>/<name>, local path or GitHub spec.
    Returns None when nothing matches (the caller reports it with name suggestions).
    """
    if is_remote_spec(spec) or Path(os.path.expanduser(spec)).exists():
        return spec

    spec_lower = spec.lower()
    for s in deduped_index:
        if spec_lower == f"{s.source_namespace}/{s.name}".lower():
            return s.location

    target_norm = normalize_skill_name(spec)
    matches = [
        s for s in deduped_index if s.name.lower() == spec_lower or normalize_skill_name(s.name) == target_norm
    ]
    if not matches:
        return None
    tier_order = {"skills-vault": 0, "skills-archive": 1, "local": 2, "plugins": 3, "github": 4}
    matches.sort(key=lambda s: (tier_order.get(s.source_tier, 9), -s.plugin_rank, -s.mtime, -s.quality_score))
    return matches[0].location


def suggest_skill_names(spec: str, deduped_index: list[SkillRecord], n: int = 3) -> list[str]:
    """
    "Did you mean" for a mistyped skill: compares the whole name, and also each word of the
    request with the words of every skill's name and description, so "playwrite-tests"
    points to the skill whose description says "Playwright ... tests".
    """
    spec_l = spec.lower()
    words = [w for w in re.split(r"[^a-z0-9ąćęłńóśźż]+", spec_l) if len(w) >= 4]
    best: dict[str, tuple[float, float]] = {}
    for s in deduped_index:
        name_l = s.name.lower()
        ratio = difflib.SequenceMatcher(None, spec_l, name_l).ratio()
        name_score = ratio if ratio >= 0.6 else 0.0
        text_words = set(re.split(r"[^a-z0-9ąćęłńóśźż]+", f"{name_l} {s.description.lower()[:400]}"))
        hit_words = [w for w in words if difflib.get_close_matches(w, text_words, n=1, cutoff=0.8)]
        # A request word that is rare among skills (e.g. "playwrite") counts more than "tests".
        score = name_score * 2 + len(hit_words) * 0.5
        if score > 0 and (s.name not in best or (score, s.quality_score) > best[s.name]):
            best[s.name] = (score, s.quality_score)
    ranked = sorted(best.items(), key=lambda kv: kv[1], reverse=True)
    if words and ranked:
        # Prefer skills matching every word of the request when such skills exist.
        top_score = ranked[0][1][0]
        ranked = [kv for kv in ranked if kv[1][0] >= top_score * 0.75]
    return [name for name, _ in ranked[:n]]


class SpecValidationError(ValueError):
    """Raised before any file is touched when one or more requested names are invalid."""


def _unmanaged_entries(target_root: Path, managed: dict[str, Any]) -> list[str]:
    if not target_root.exists():
        return []
    return [
        p.name
        for p in sorted(target_root.iterdir())
        if p.name not in (MANIFEST_FILENAME, LOCK_FILENAME)
        and not p.name.startswith((".tmp_skill_install_", ".tmp_swap_backup_"))
        and p.name not in managed
    ]


def plan_skill_specs(
    specs: list[str],
    deduped_index: list[SkillRecord],
    target_root: Path,
    managed: dict[str, Any],
    force: bool,
    vault_hint: str,
) -> list[dict[str, Any]]:
    """Resolve and check every requested skill. Collects ALL problems, raises before any change."""
    errors: list[str] = []
    plans: list[dict[str, Any]] = []
    seen_safe: dict[str, str] = {}

    for raw in specs:
        spec = raw.strip()
        if not spec:
            continue
        resolved = resolve_skill_spec_from_index(spec, deduped_index)
        if resolved is None:
            msg = (
                f"Skill '{spec}' not found (searched in vault {vault_hint}, "
                f"~/.claude/skills-archive and ~/.claude/plugins)."
            )
            hints = suggest_skill_names(spec, deduped_index)
            if hints:
                msg += " Did you mean: " + ", ".join(hints) + "?"
            errors.append(msg)
            continue

        if is_remote_spec(resolved):
            plans.append({"spec": spec, "source": resolved, "name": None, "safe_name": None, "action": "install-from-github"})
            continue

        src = Path(os.path.expanduser(resolved)).resolve()
        if not (src / "SKILL.md").is_file():
            errors.append(f"'{spec}': missing SKILL.md in {src}")
            continue
        fm, _ = parse_frontmatter(read_text_safe(src / "SKILL.md"))
        name = str(fm.get("name") or src.name).strip()
        try:
            safe = sanitize_skill_name(name)
        except ValueError as exc:
            errors.append(f"'{spec}': {exc}")
            continue
        if safe in seen_safe:
            errors.append(f"'{spec}' and '{seen_safe[safe]}' resolve to the same directory '{safe}' — pick one.")
            continue
        seen_safe[safe] = spec

        dest = target_root / safe
        exists = dest.exists() or dest.is_symlink()
        if exists and safe not in managed and not force:
            errors.append(
                f"'{spec}': directory '{safe}' already exists in {target_root} as a manual project skill "
                f"(not from {MANIFEST_FILENAME}). Add --force if you really want to overwrite it."
            )
            continue
        action = "new" if not exists else ("replace-managed" if safe in managed else "overwrite-manual (--force)")
        plans.append({"spec": spec, "source": str(src), "name": name, "safe_name": safe, "action": action})

    if errors:
        raise SpecValidationError(
            "Nothing changed — fix the names and run again:\n- " + "\n- ".join(errors)
        )
    return plans


def install_skills(
    specs: list[str],
    target_root: Path,
    deduped_index: list[SkillRecord],
    vault_hint: str,
    use_symlink: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """--install: add skills next to the existing set (safe for parallel sub-agents)."""
    managed = load_manifest(target_root).get("managed", {}) if target_root.exists() else {}
    plans = plan_skill_specs(specs, deduped_index, target_root, managed, force, vault_hint)
    if dry_run:
        return {"status": "dry_run", "action": "install", "target": str(target_root), "would_install": plans}

    installed: list[dict[str, Any]] = []
    with target_lock(target_root):
        try:
            for p in plans:
                installed.append(install_skill_atomic(p["source"], target_root, use_symlink=use_symlink, force=force))
        except Exception:
            manifest = load_manifest(target_root)
            for res in installed:
                remove_path_any(Path(res["installed_path"]))
                manifest.get("managed", {}).pop(res["safe_name"], None)
            save_manifest(target_root, manifest)
            raise
    return {"status": "installed", "target": str(target_root), "installed": installed}


def swap_skills(
    specs: list[str],
    target_root: Path,
    deduped_index: list[SkillRecord],
    vault_hint: str,
    use_symlink: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    --swap as a transaction: validate every name first, then move the old managed set aside,
    install the new one, and put the old set back if anything fails.
    """
    manifest = load_manifest(target_root) if target_root.exists() else {"managed": {}}
    managed = manifest.get("managed", {})
    plans = plan_skill_specs(specs, deduped_index, target_root, managed, force, vault_hint)
    new_names = {p["safe_name"] for p in plans if p["safe_name"]}
    currently_managed = [n for n in managed if (target_root / n).exists() or (target_root / n).is_symlink()]

    if dry_run:
        return {
            "status": "dry_run",
            "action": "swap",
            "target": str(target_root),
            "would_remove": [n for n in currently_managed if n not in new_names],
            "would_reinstall": [n for n in currently_managed if n in new_names],
            "would_install": plans,
            "preserved_unmanaged": _unmanaged_entries(target_root, managed),
        }

    with target_lock(target_root):
        manifest = load_manifest(target_root)
        original_manifest = json.loads(json.dumps(manifest))
        backup_dir = Path(tempfile.mkdtemp(prefix=".tmp_swap_backup_", dir=str(target_root)))
        moved_aside: list[str] = []
        installed: list[dict[str, Any]] = []
        try:
            for name in list(manifest.get("managed", {})):
                cand = target_root / name
                if cand.exists() or cand.is_symlink():
                    move_safe(cand, backup_dir / name)
                    moved_aside.append(name)
            manifest["managed"] = {}
            save_manifest(target_root, manifest)
            for p in plans:
                installed.append(install_skill_atomic(p["source"], target_root, use_symlink=use_symlink, force=force))
        except Exception:
            for res in installed:
                remove_path_any(Path(res["installed_path"]))
            for name in moved_aside:
                dest = target_root / name
                if dest.exists() or dest.is_symlink():
                    remove_path_any(dest)
                move_safe(backup_dir / name, dest)
            save_manifest(target_root, original_manifest)
            raise
        finally:
            if backup_dir.exists():
                for child in list(backup_dir.iterdir()):
                    remove_path_any(child)
                rmtree_safe(backup_dir)

    return {
        "status": "swapped",
        "target": str(target_root),
        "removed": [n for n in moved_aside if n not in new_names],
        "installed": installed,
        "preserved_unmanaged": _unmanaged_entries(target_root, load_manifest(target_root).get("managed", {})),
    }


def format_category_map(deduped: list[SkillRecord], raw_count: int, cfg: dict[str, Any]) -> str:
    cat_order = cfg.get("categories", list(CATEGORY_KEYWORDS.keys()) + ["lifestyle-other"])
    counts: Counter[str] = Counter()
    for s in deduped:
        for c in s.domains:
            counts[c] += 1
    return (
        f"Unique skills: {len(deduped)} (out of {raw_count} raw)\n"
        + " | ".join(f"{c}: {counts.get(c, 0)}" for c in cat_order)
    )


def format_briefing(
    query: str,
    target_root: Path,
    sync_result: dict[str, Any],
    candidates: list[SkillRecord],
    open_categories: list[str],
    filtered_out_count: int,
    total_before_gate: int,
    mcp_vault_path: Path | None = None,
    mcp_file_path: Path | None = None,
    below_threshold: int = 0,
    mcp_init_note: str | None = None,
    custom_vault: bool = False,
) -> str:
    active = get_active_project_skills(target_root)
    active_str = ", ".join(f"{a['name']} [{a['status']}]" for a in active) if active else "none"
    cat_display = ", ".join(open_categories)

    name_counts = Counter(normalize_skill_name(s.name) for s in candidates)

    lines: list[str] = [
        f"Active in project ({target_root}): {active_str}",
        f"Open categories: [{cat_display}]",
        f"Filtered out by category: {filtered_out_count} of {total_before_gate} skills | below relevance threshold: "
        f"{below_threshold} | Shown: {len(candidates)}",
    ]
    if sync_result.get("moved_count", 0) > 0:
        lines.append(
            "Moved from ~/.claude/skills to vault: " + ", ".join(m["name"] for m in sync_result["moved"])
        )
    if mcp_init_note:
        lines.append(mcp_init_note)

    lines.append("")
    if not candidates:
        lines.append("_(no skills above the threshold in the open categories)_")
    else:
        open_set = set(open_categories)
        grouped: dict[str, list[SkillRecord]] = {}
        for s in candidates:
            matching_open = [c for c in s.domains if c in open_set]
            primary_cat = matching_open[0] if matching_open else (s.domains[0] if s.domains else "lifestyle-other")
            grouped.setdefault(primary_cat, []).append(s)

        for cat_name, items in grouped.items():
            lines.append(f"[{cat_name}] ({len(items)})")
            for s in items:
                desc_clean = " ".join(s.description.split())
                short_desc = (desc_clean[:92] + "...") if len(desc_clean) > 95 else desc_clean
                has_collision = name_counts[normalize_skill_name(s.name)] > 1
                display_id = f"{s.source_namespace}/{s.name}" if has_collision else s.name
                lines.append(
                    f"- {display_id} [quality: {s.quality_score}/10 | score: {s.combined_score}] — {short_desc or 'no description'}"
                )
            lines.append("")

    script_path = Path(__file__).resolve()
    lines.append("--swap template (substitute names; on a name collision use source/name; --dry-run = preview only):")
    lines.append(f'py -3 "{script_path}" --swap <skill1> <skill2> ... --target "{target_root}"')

    if mcp_vault_path and mcp_vault_path.is_file():
        sys.path.insert(0, str(SCRIPT_DIR))
        import mcp_manager  # type: ignore

        mcp_lines = mcp_manager.format_mcp_briefing_section(
            open_categories=open_categories,
            vault_path=mcp_vault_path,
            mcp_file_path=mcp_file_path or Path(".mcp.json").resolve(),
            script_path=SCRIPT_DIR / "mcp_manager.py",
            target_root=target_root,
            vault_arg=mcp_vault_path if custom_vault else None,
        )
        lines.extend(mcp_lines)

    return "\n".join(lines)


def is_relevant(s: SkillRecord, min_score: float, has_query: bool) -> bool:
    """
    Cut on real query match (BM25 + literal hits), not on file quality. With a query, the
    skill must also mention it (or a synonym) in its name/description, unless the overall
    match is strong (Polish query vs English text). A long body that merely contains "api"
    or "test" is not enough (pptx, PayPal...).
    """
    if not has_query:
        return True
    return s.match_score >= min_score and (s.direct_hits > 0 or s.meta_overlap >= 0.2 or s.match_score >= 0.4)


# ---------------------------------------------------------------------------
# --find: one read-only call that tells the agent which skill to invoke right now
# ---------------------------------------------------------------------------

def load_enabled_plugins() -> set[str] | None:
    """plugin@marketplace ids switched on in user/project settings; None when nothing says."""
    files = [
        Path(os.path.expanduser("~/.claude/settings.json")),
        Path.cwd() / ".claude" / "settings.json",
        Path.cwd() / ".claude" / "settings.local.json",
    ]
    state: dict[str, bool] = {}
    found = False
    for f in files:
        try:
            data = json.loads(read_text_safe(f))
        except Exception:
            continue
        ep = data.get("enabledPlugins") if isinstance(data, dict) else None
        if isinstance(ep, dict):
            found = True
            state.update({str(k): bool(v) for k, v in ep.items()})
    return {k for k, v in state.items() if v} if found else None


def ready_skill_dirs() -> list[Path]:
    """Folders whose skills Claude Code loads by itself: user-level and this project's."""
    return [Path(os.path.expanduser("~/.claude/skills")).resolve(), (Path.cwd() / ".claude" / "skills").resolve()]


def skill_access(s: SkillRecord, enabled: set[str] | None, ready_dirs: list[Path]) -> tuple[str, str]:
    """
    ("ready", <name for the Skill tool>) when Claude Code already has this skill loaded,
    otherwise ("install", <name for --install>).
    """
    loc = Path(s.location)
    if loc.parent in ready_dirs:
        return "ready", loc.name
    if s.source_tier == "plugins" and s.plugin_rank == 3 and "/" in s.plugin_key:
        marketplace, plugin = s.plugin_key.split("/", 1)
        if enabled is None or f"{plugin}@{marketplace}" in enabled:
            return "ready", f"{plugin}:{loc.name}"
    return "install", s.name


def build_access_map(raw: list[SkillRecord], enabled: set[str] | None) -> dict[str, tuple[str, str]]:
    """Best access per skill name across ALL copies (a vault copy may also be loaded via a plugin)."""
    dirs = ready_skill_dirs()
    best: dict[str, tuple[str, str]] = {}
    for s in raw:
        key = normalize_skill_name(s.name)
        kind, ident = skill_access(s, enabled, dirs)
        if key not in best or (kind == "ready" and best[key][0] != "ready"):
            best[key] = (kind, ident)
    return best


def find_mcp_servers(query: str, open_categories: list[str], enabled: set[str] | None, limit: int = 5) -> list[dict[str, Any]]:
    """Matching MCP servers built in memory (no file is written) with how to reach each one."""
    sys.path.insert(0, str(SCRIPT_DIR))
    import mcp_manager  # type: ignore

    try:
        vault_path = Path(os.path.expanduser(load_config(DEFAULT_CONFIG_PATH).get("mcp_vault_path", "~/mcp-vault.json")))
        data = mcp_manager.export_mcp_servers(
            project_mcp_path=Path.cwd() / ".mcp.json", vault_path=vault_path.resolve(), write=False
        )["_vault_data"]
    except Exception:
        return []
    q_tokens = set(tokenize(query))
    q_tokens.update(stem_lookup(t) or t for t in list(q_tokens))
    open_set = set(open_categories)
    project_servers = set(mcp_manager.load_mcp_json_file(Path.cwd() / ".mcp.json").get("mcpServers", {}))
    scored: list[tuple[int, dict[str, Any]]] = []
    for name, entry in data.get("servers", {}).items():
        name_hit = bool(q_tokens & set(tokenize(name.replace("__", " "))))
        cat_hit = bool(open_set & set(entry.get("categories", [])))
        if not (name_hit or cat_hit):
            continue
        origin = str(entry.get("origin") or "")
        plugin_id = str(entry.get("plugin_id") or "")
        if origin == "global_claude_json" or name in project_servers:
            how = f'available — load: ToolSearch "{name}"'
        elif origin.startswith("plugin:") and (enabled is None or plugin_id in enabled):
            how = f'from enabled plugin {origin[7:]} — load: ToolSearch "{name}"'
        else:
            how = f"in vault — --mcp-install {name} (then reload the session)"
        if not name_hit and not how.startswith("in vault"):
            # An already available server that only shares a category is noise: if it were
            # needed by name, ToolSearch finds it anyway.
            continue
        scored.append((2 if name_hit else 1, {"name": name, "how": how, "categories": entry.get("categories", [])}))
    scored.sort(key=lambda x: (-x[0], x[1]["name"]))
    return [item for _, item in scored[:limit]]


def run_find(query: str, cfg: dict[str, Any], top: int, min_quality: float, use_cache: bool, as_json: bool) -> int:
    t0 = time.perf_counter()
    raw, deduped = build_local_index(
        cfg, use_cache=use_cache, include_github=False, extra_dirs=[str(d) for d in ready_skill_dirs()]
    )
    min_score = float(cfg.get("briefing_min_score", 0.22))
    has_query = bool(tokenize(query))
    open_categories = detect_query_categories(query)

    def rank(pool: list[SkillRecord]) -> list[SkillRecord]:
        ranked = rank_skills_bm25(pool, query, k1=1.5, b=0.75)
        return [s for s in ranked if s.quality_score >= min_quality and is_relevant(s, min_score, has_query)]

    gated = [s for s in deduped if set(open_categories) & set(s.domains)] if open_categories else deduped
    relevant = rank(gated)
    if len(relevant) < 5 and open_categories:
        # Too narrow a guess: keep what the categories found first, then fill from the whole library.
        found = {id(s) for s in relevant}
        relevant = relevant + [s for s in rank(deduped) if id(s) not in found]
        open_categories = open_categories + ["+ whole library"]

    enabled = load_enabled_plugins()
    access = build_access_map(raw, enabled)
    ready: list[dict[str, Any]] = []
    to_install: list[dict[str, Any]] = []
    seen: set[str] = set()
    for s in relevant:
        key = normalize_skill_name(s.name)
        if key in seen:
            continue
        seen.add(key)
        kind, ident = access.get(key, ("install", s.name))
        item = {
            "name": ident,
            "score": s.combined_score,
            # strong = the skill itself names the task's topic; weak = only a loose match
            "strong": s.direct_hits > 0 or s.meta_overlap >= 0.4,
            "description": " ".join(s.description.split())[:110],
            "path": s.skill_md_path,
        }
        if kind == "ready":
            ready.append(item)
        else:
            item["source"] = s.source_tier
            to_install.append(item)
    # Explicit matches first, loose ones after (stable: keeps the BM25 order inside each group).
    ready = sorted(ready, key=lambda r: not r["strong"])[:top]
    to_install = sorted(to_install, key=lambda r: not r["strong"])[: max(2, top // 3)]

    mcp = find_mcp_servers(query, open_categories, enabled)
    elapsed = round(time.perf_counter() - t0, 2)
    if as_json:
        print(json.dumps({"query": query, "categories": open_categories or ["ALL"], "seconds": elapsed,
                          "library": len(deduped), "ready": ready, "install": to_install, "mcp": mcp},
                         ensure_ascii=False, indent=1))
        return 0

    cats = ", ".join(open_categories) if open_categories else "whole library"
    lines = [f'find: "{query}" | {cats} | {len(deduped)} skills | {elapsed} s']

    def mark(r: dict[str, Any]) -> str:
        return "" if r["strong"] else " (loose)"

    if not any(r["strong"] for r in ready + to_install):
        lines.append("NOTE: no skill speaks directly about this topic — you are probably better off working without a skill.")
    if ready:
        lines.append("READY — invoke with the Skill tool (name as below):")
        lines += [f"  {r['name']}{mark(r)} — {r['description'] or 'no description'}" for r in ready]
    else:
        lines.append("READY: no matching loaded skills.")
    if to_install:
        lines.append("TO INSTALL — --install <name> (a new skill may only become visible in a new session;")
        lines.append("  for one-off use, just read its SKILL.md):")
        for r in to_install:
            lines.append(f"  {r['name']}{mark(r)} [{r['source']}] — {r['description'] or 'no description'}")
            lines.append(f"    SKILL.md: {r['path']}")
    if mcp:
        lines.append("MCP:")
        lines += [f"  {m['name']} — {m['how']}" for m in mcp]
    if not ready and not to_install:
        lines.append("Nothing relevant. Try other words (English often works better) or --min-quality 0.")
    print("\n".join(lines))
    return 0


def main() -> int:
    configure_utf8_stdio()

    parser = argparse.ArgumentParser(
        description="BM25 + PL/EN skill matcher with 12-category Category Gate, atomic install, Context Swap, and cleanup."
    )
    parser.add_argument("positional_query", nargs="?", help="Task description — same as --find")
    parser.add_argument("-f", "--find", metavar="TASK", help="Quick (read-only): which skills/MCP servers to use for the task and how to invoke them")
    parser.add_argument("--json", action="store_true", help="Output of --find as JSON")
    parser.add_argument("--sync", action="store_true", help="With --briefing/--list-categories, move new skills from ~/.claude/skills into the vault")
    parser.add_argument("-q", "--query", help="Task / milestone description to match against")
    parser.add_argument("--briefing", nargs="?", const="__BRIEFING_FLAG__", default=None, metavar="PLAN_DESC", help="Run a quick vault_sync and the Category Gate, and generate a concise report")
    parser.add_argument("--list-categories", action="store_true", help="Show the map of the vault's 12 categories")
    parser.add_argument("--update-vault", action="store_true", help="Update skills from .vault-registry.json and refresh the index")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.json")
    parser.add_argument("--top", type=int, default=None, help="Number of results to return (default 60 for --briefing, 10 for --query)")
    parser.add_argument("--min-score", type=float, default=None, help="Minimum combined_score (default 0.12 for --briefing)")
    parser.add_argument("--min-quality", type=float, default=None, help="Minimum quality_score 1-10 (default 4.0 for --briefing, 0.0 for --query)")
    parser.add_argument("--categories", help="Manual comma-separated list of open categories")
    parser.add_argument("--domain", help="Alias for a single category")
    parser.add_argument("--local-only", action="store_true", help="Scan local directories only")
    parser.add_argument("--no-cache", action="store_true", help="Ignore the local cache and the 24h GitHub cache")
    parser.add_argument(
        "--install", nargs="+", metavar="NAME_PATH_OR_URL", help="Add skills to the target directory (without removing others)"
    )
    parser.add_argument("--swap", nargs="+", metavar="PATH_OR_URL", help="Run cleanup and install a new set of skills (O(1) scan)")
    parser.add_argument("--cleanup", action="store_true", help="Remove only skills listed in .adaptive-manifest.json")
    parser.add_argument("--target", default=".claude/skills", help="Target directory (default .claude/skills)")
    parser.add_argument("--symlink", action="store_true", help="Create a symlink (falls back to a copy on error)")
    parser.add_argument("--force", action="store_true", help="Allow overwriting manually created skills")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Only show what would be added/removed (for --swap, --install, --cleanup, --mcp-*); writes nothing",
    )
    parser.add_argument(
        "--vault",
        "--mcp-vault",
        dest="mcp_vault",
        default=None,
        help="Path to mcp-vault.json (default ~/mcp-vault.json); --mcp-vault is an alias",
    )
    parser.add_argument("--export-mcp", action="store_true", help="Build/refresh mcp-vault.json from ~/.claude.json and plugins")
    parser.add_argument("--mcp-file", default=".mcp.json", help="Path to the project ./.mcp.json")
    parser.add_argument("--mcp-swap", nargs="+", metavar="MCP_NAME", help="Replace managed MCP servers in ./.mcp.json")
    parser.add_argument("--mcp-install", nargs="+", metavar="MCP_NAME", help="Add extra MCP servers to ./.mcp.json")
    parser.add_argument("--mcp-cleanup", action="store_true", help="Remove only managed_mcp servers from ./.mcp.json")

    args = parser.parse_args()
    cfg_path = Path(os.path.expanduser(args.config))
    target_root = Path(os.path.expanduser(args.target)).resolve()
    mcp_file_path = Path(os.path.expanduser(args.mcp_file)).resolve()

    if args.mcp_cleanup or args.mcp_install or args.mcp_swap or args.export_mcp:
        sys.path.insert(0, str(SCRIPT_DIR))
        import mcp_manager  # type: ignore

        cfg = load_config(cfg_path)
        vault_path = Path(os.path.expanduser(args.mcp_vault or cfg.get("mcp_vault_path", "~/mcp-vault.json"))).resolve()
        try:
            if args.export_mcp:
                res = mcp_manager.export_mcp_servers(
                    project_mcp_path=mcp_file_path, vault_path=vault_path, write=not args.dry_run
                )
            elif args.mcp_cleanup:
                res = mcp_manager.mcp_cleanup(target_root, mcp_file_path, dry_run=args.dry_run)
            elif args.mcp_install:
                res = mcp_manager.mcp_install(
                    args.mcp_install, vault_path, target_root, mcp_file_path, force=args.force, dry_run=args.dry_run
                )
            else:
                res = mcp_manager.mcp_swap(
                    args.mcp_swap, vault_path, target_root, mcp_file_path, force=args.force, dry_run=args.dry_run
                )
            print(json.dumps(mcp_manager._strip_internal(res), ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1

    if args.list_categories:
        sys.path.insert(0, str(SCRIPT_DIR))
        import vault_sync  # type: ignore

        if args.sync:
            vault_sync.sync_vault(cfg_path, quiet=True, fast=True)
        cfg = load_config(cfg_path)
        raw_skills, deduped = build_local_index(cfg, use_cache=not args.no_cache, include_github=not args.local_only)
        cat_order = cfg.get("categories", list(CATEGORY_KEYWORDS.keys()) + ["lifestyle-other"])
        counts: Counter[str] = Counter()
        for s in deduped:
            for c in s.domains:
                counts[c] += 1
        print(f"Unique skills: {len(deduped)} (out of {len(raw_skills)} raw)")
        print(" | ".join(f"{c}: {counts.get(c, 0)}" for c in cat_order))
        return 0

    if args.update_vault:
        sys.path.insert(0, str(SCRIPT_DIR))
        import vault_sync  # type: ignore

        upd_res = vault_sync.update_vault_from_registry(cfg_path)
        cfg = load_config(cfg_path)
        exclude_dirs = set(cfg.get("exclude_dirs", []))
        refreshed = scan_local_vaults(cfg.get("local_vaults", []), exclude_dirs, use_cache=False)
        upd_res["local_index_refreshed_count"] = len(refreshed)
        print(json.dumps(upd_res, ensure_ascii=False, indent=2))
        return 0

    if args.cleanup:
        if args.dry_run:
            managed = load_manifest(target_root).get("managed", {}) if target_root.exists() else {}
            result = {
                "status": "dry_run",
                "action": "cleanup",
                "target": str(target_root),
                "would_remove": sorted(managed),
                "preserved_unmanaged": _unmanaged_entries(target_root, managed),
            }
        else:
            with target_lock(target_root):
                result = cleanup_managed_skills(target_root)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.swap or args.install:
        try:
            cfg = load_config(cfg_path)
            vault_hint = str(cfg.get("vault_target", DEFAULT_SKILLS_VAULT_HINT))
            _, deduped_index = build_local_index(cfg, use_cache=not args.no_cache, include_github=False)
            op = swap_skills if args.swap else install_skills
            res = op(
                args.swap or args.install,
                target_root,
                deduped_index,
                vault_hint,
                use_symlink=args.symlink,
                force=args.force,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1

    if args.find or (args.positional_query and args.briefing is None and not args.query):
        cfg = load_config(cfg_path)
        return run_find(
            (args.find or args.positional_query).strip(),
            cfg,
            top=args.top if args.top is not None else 8,
            min_quality=args.min_quality if args.min_quality is not None else 3.0,
            use_cache=not args.no_cache,
            as_json=args.json,
        )

    is_briefing = args.briefing is not None
    briefing_arg = "" if args.briefing == "__BRIEFING_FLAG__" else (args.briefing or "")
    query = (briefing_arg or args.query or args.positional_query or "").strip()
    if not query and not (is_briefing and (args.categories or args.domain)):
        parser.error("Provide --briefing, --list-categories, --query '...', --install, --swap, --cleanup or --update-vault.")

    sync_result: dict[str, Any] = {"moved_count": 0, "moved": []}
    if is_briefing and args.sync:
        sys.path.insert(0, str(SCRIPT_DIR))
        import vault_sync  # type: ignore

        # Fast-path only checks ~/.claude/skills/ (<1ms) so ~/.claude/plugins/ is scanned only once
        sync_result = vault_sync.sync_vault(cfg_path, quiet=True, fast=True)

    cfg = load_config(cfg_path)
    top_n = int(cfg.get("briefing_top", 25)) if is_briefing and args.top is None else (args.top if args.top is not None else int(cfg.get("max_results", 10)))
    min_score = float(cfg.get("briefing_min_score", 0.22)) if is_briefing and args.min_score is None else (args.min_score if args.min_score is not None else 0.0)
    min_quality = (
        float(cfg.get("briefing_min_quality", 4.0))
        if is_briefing and args.min_quality is None
        else (args.min_quality if args.min_quality is not None else 0.0)
    )

    skills, deduped = build_local_index(cfg, use_cache=not args.no_cache, include_github=not args.local_only)
    total_before_gate = len(deduped)

    open_categories: list[str] = []
    if args.categories:
        open_categories = [c.strip().lower() for c in args.categories.split(",") if c.strip()]
    elif args.domain:
        open_categories = [args.domain.strip().lower()]
    elif is_briefing:
        open_categories = detect_query_categories(query)
        if not open_categories:
            print(format_category_map(deduped, len(skills), cfg))
            print()
            print(
                'No unambiguous category detected from the query — run again with '
                '`--briefing --categories <chosen_categories> --query "..."`.'
            )
            return 0

    if open_categories:
        open_set = set(open_categories)
        gated = [s for s in deduped if open_set & {c.lower() for c in s.domains}]
    else:
        gated = deduped

    filtered_out_count = total_before_gate - len(gated)

    ranked = rank_skills_bm25(gated, query, k1=1.5, b=0.75)
    has_query = bool(tokenize(query))

    relevant = [s for s in ranked if s.quality_score >= min_quality and is_relevant(s, min_score, has_query)]
    filtered = relevant[:top_n]

    if is_briefing:
        mcp_vault_path = Path(os.path.expanduser(args.mcp_vault or cfg.get("mcp_vault_path", "~/mcp-vault.json"))).resolve()
        sys.path.insert(0, str(SCRIPT_DIR))
        import mcp_manager  # type: ignore

        mcp_init_note = mcp_manager.ensure_mcp_vault(vault_path=mcp_vault_path)
        print(
            format_briefing(
                query,
                target_root,
                sync_result,
                filtered,
                open_categories=open_categories,
                filtered_out_count=filtered_out_count,
                total_before_gate=total_before_gate,
                mcp_vault_path=mcp_vault_path,
                mcp_file_path=mcp_file_path,
                below_threshold=len(gated) - len(relevant),
                mcp_init_note=mcp_init_note,
                custom_vault=bool(args.mcp_vault),
            )
        )
        return 0

    output = {
        "query": query,
        "open_categories": open_categories or ["ALL"],
        "filtered_out_by_gate": filtered_out_count,
        "total_indexed_raw": len(skills),
        "total_deduped": total_before_gate,
        "returned": len(filtered),
        "candidates": [
            {
                "rank": idx + 1,
                "name": s.name,
                "source_namespace": s.source_namespace,
                "description": s.description,
                "source": s.source,
                "source_tier": s.source_tier,
                "domains": s.domains,
                "matched_terms": s.matched_terms,
                "location": s.location,
                "skill_md_path": s.skill_md_path,
                "quality_score": s.quality_score,
                "quality_breakdown": s.quality_breakdown,
                "match_score": s.match_score,
                "combined_score": s.combined_score,
                "has_scripts": s.has_scripts,
            }
            for idx, s in enumerate(filtered)
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

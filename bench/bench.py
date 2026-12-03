"""Benchmark adaptive-skill-selector on YOUR skill library.

Compares, for each task in tasks.json:
  * names-only  - what an agent can do with bare skill names: match name words to the task
                  (with the same PL/EN synonym expansion, to be fair to the baseline);
  * briefing    - the long catalog mode (`--briefing "<task>"`, temp MCP vault);
  * find        - this skill's default mode (`index_and_match.py "<task>" --json`).

Relevance rule (fixed up front, identical for both variants): a skill is relevant when its
name or description explicitly mentions one of the task's key terms from tasks.json.

Metrics: P@10, coverage (share of all relevant skills in the library that the list contains),
noise (irrelevant entries in the list), duplicates, tokens (~chars/4 of the text output), time.

Usage:  python bench/bench.py [--tasks bench/tasks.json] [--json]
Read-only: it never writes to ~/.claude, your vaults or the current project.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tempfile
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "skills" / "adaptive-skill-selector"
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import index_and_match as iam  # noqa: E402


def run(args: list[str]) -> tuple[str, float]:
    t0 = time.perf_counter()
    out = subprocess.run([sys.executable, str(SCRIPTS / "index_and_match.py"), *args],
                         capture_output=True, text=True, encoding="utf-8",
                         env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"}).stdout
    return out, time.perf_counter() - t0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tasks", default=str(Path(__file__).with_name("tasks.json")))
    ap.add_argument("--json", action="store_true", help="print raw per-task results as JSON")
    a = ap.parse_args()
    tasks = json.loads(Path(a.tasks).read_text(encoding="utf-8"))

    cfg = iam.load_config(ROOT / "config.json")
    raw, _ = iam.build_local_index(cfg, use_cache=True, include_github=False)
    by_name: dict[str, list] = {}
    for s in raw:
        by_name.setdefault(s.name.lower(), []).append(s)

    def text_of(name: str) -> list[str]:
        return [f"{r.name} {r.description}".lower() for r in by_name.get(name.lower(), [])]

    def relevant(name: str, terms: list[str]) -> bool:
        return any(any(t in txt for t in terms) for txt in text_of(name))

    def baseline(query: str, n: int = 25) -> list[str]:
        q = iam.tokenize(query)
        expanded = {t for t, _ in iam.expand_query_terms(q)}
        scored = []
        for name in by_name:
            nt = set(iam.tokenize(name))
            hits = len(nt & set(q)) * 2 + len(nt & expanded)
            if hits:
                scored.append((hits, name))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [nm for _, nm in scored[:n]]

    def metrics(names: list[str], terms: list[str], pool: set[str]) -> dict:
        uniq = list(dict.fromkeys(n.lower() for n in names))
        rel = [n for n in uniq if relevant(n, terms)]
        top = uniq[:10]
        return {
            "entries": len(names),
            "duplicates": len(names) - len(uniq),
            "p_at_10": round(sum(relevant(n, terms) for n in top) / max(1, len(top)), 2),
            "coverage": round(len(set(rel) & pool) / max(1, len(pool)), 2),
            "noise": len(uniq) - len(rel),
        }

    tmp = Path(tempfile.mkdtemp(prefix="skill_bench_"))
    rows = []
    for task in tasks:
        query, terms = task["query"], [t.lower() for t in task["terms"]]
        pool = {n for n in by_name if relevant(n, terms)}
        base = baseline(query)
        out, dt = run([query, "--json"])
        data = json.loads(out)
        found = [r["name"].split(":")[-1] for r in data.get("ready", [])] + \
                [r["name"] for r in data.get("install", [])]
        text_out, _ = run([query])
        brief_out, bt = run(["--briefing", query, "--vault", str(tmp / "vault.json"), "--target", str(tmp / "skills")])
        brief = [m.group(1).split("/")[-1] for m in re.finditer(r"(?m)^- (\S+) \[quality", brief_out)]
        rows.append({
            "task": query,
            "relevant_in_library": len(pool),
            "names_only": metrics(base, terms, pool),
            "briefing": {**metrics(brief, terms, pool), "tokens": len(brief_out) // 4, "seconds": round(bt, 2)},
            "find": {**metrics(found, terms, pool), "tokens": len(text_out) // 4, "seconds": round(dt, 2)},
        })

    shutil.rmtree(tmp, ignore_errors=True)
    if a.json:
        print(json.dumps({"skills_indexed": len(raw), "unique_names": len(by_name), "results": rows}, indent=1))
        return

    def avg(variant: str, key: str) -> float:
        vals = [r[variant][key] for r in rows if key in r[variant]]
        return sum(vals) / max(1, len(vals))

    def total(variant: str, key: str) -> int:
        return sum(r[variant][key] for r in rows)

    print(f"Library: {len(raw)} skills indexed, {len(by_name)} unique names, {len(rows)} tasks\n")
    print(f"{'variant':<12}{'P@10':>7}{'coverage':>10}{'noise':>7}{'dupes':>7}{'tokens':>8}{'time':>8}")
    for v in ("names_only", "briefing", "find"):
        tok = f"{avg(v, 'tokens'):.0f}" if v != "names_only" else "0"
        tm = f"{avg(v, 'seconds'):.1f}s" if v != "names_only" else "-"
        print(f"{v:<12}{avg(v, 'p_at_10'):>7.2f}{avg(v, 'coverage'):>10.2f}{total(v, 'noise'):>7}"
              f"{total(v, 'duplicates'):>7}{tok:>8}{tm:>8}")
    print("\nPer task (P@10 names-only -> find):")
    for r in rows:
        print(f"  {r['names_only']['p_at_10']:.2f} -> {r['find']['p_at_10']:.2f}  {r['task']}")


if __name__ == "__main__":
    main()

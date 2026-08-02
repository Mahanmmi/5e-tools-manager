from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from _5etools_mgr.output import info, ok, warn, die
from _5etools_mgr.runtime import (ensure_repo, pull, IMG_PULL_TIMEOUT,
                                  meta_set, repo_head, _now)


def brew_sync(cfg: dict, con: sqlite3.Connection, *, pull_repos: bool = True,
              pull_timeout: int | None = None) -> None:
    """Ensure homebrew repos exist, optionally pull, then (re)index into sqlite."""
    repo_dir = cfg["homebrew"]["repo_dir"]
    fresh_repo = ensure_repo(cfg["homebrew"]["repo"], repo_dir, cfg["homebrew"]["repo_branch"], method=cfg["repos"]["method"])
    fresh_img = False
    if cfg["images"]["mode"] == "mirror":
        fresh_img = ensure_repo(cfg["homebrew"]["img_repo"], cfg["homebrew"]["img_dir"], cfg["homebrew"]["img_branch"], method=cfg["repos"]["method"])
    if pull_repos and not fresh_repo:  # a fresh clone is already at HEAD
        info("pulling homebrew repo")
        # homebrew source carries a ~4 GB _img/ (image-heavy), so it gets the image-pull window.
        pull(repo_dir, fatal=False, timeout=pull_timeout or IMG_PULL_TIMEOUT)
    if (pull_repos and cfg["images"]["mode"] == "mirror" and not fresh_img
            and Path(cfg["homebrew"]["img_dir"], ".git").is_dir()):
        info("pulling homebrew-img repo")
        pull(cfg["homebrew"]["img_dir"], fatal=False, timeout=pull_timeout or IMG_PULL_TIMEOUT)
    _reindex(repo_dir, con)
    meta_set(con, "repo_commit", repo_head(repo_dir))
    meta_set(con, "synced_at", _now())
    if cfg["images"]["mode"] == "mirror" and Path(cfg["homebrew"]["img_dir"], ".git").is_dir():
        meta_set(con, "img_commit", repo_head(cfg["homebrew"]["img_dir"]))
    ok(f"indexed {con.execute('SELECT COUNT(*) c FROM available').fetchone()['c']} brews")


def _reindex(repo_dir: str, con: sqlite3.Connection) -> None:
    root = Path(repo_dir)
    # enrichment from generated metadata (best-effort)
    meta = {}
    mp = root / "_generated" / "index-meta.json"
    if mp.is_file():
        meta = json.loads(mp.read_text())
    con.execute("DELETE FROM available")
    rows = []
    for cat_dir in sorted(root.iterdir()):
        if not cat_dir.is_dir() or cat_dir.name.startswith(("_", ".")):
            continue
        for jf in cat_dir.rglob("*.json"):
            fn = jf.name
            rel = str(jf.relative_to(root))
            m = meta.get(fn, {})
            rows.append((fn, cat_dir.name, rel,
                         json.dumps(m.get("n", [])), json.dumps(m.get("a", []))))
    con.executemany("INSERT OR REPLACE INTO available VALUES(?,?,?,?,?)", rows)
    # source-abbrev -> path map (drives dependency resolution)
    con.execute("DELETE FROM sources")
    sp = root / "_generated" / "index-sources.json"
    if sp.is_file():
        src = json.loads(sp.read_text())
        con.executemany("INSERT OR REPLACE INTO sources VALUES(?,?)", list(src.items()))
    con.commit()


# --------------------------------------------------------------------------- #
# Brew resolution / dependency graph
# --------------------------------------------------------------------------- #
def available_map(con) -> dict[str, sqlite3.Row]:
    return {r["filename"]: r for r in con.execute("SELECT * FROM available")}


def installed_set(con) -> set[str]:
    return {r["filename"] for r in con.execute("SELECT filename FROM installed")}


def resolve(con, query: str) -> str:
    """Resolve a user query to a single available brew filename, else raise."""
    avail = available_map(con)
    if query in avail:
        return query
    # category/filename
    for fn, r in avail.items():
        if r["src_path"] == query or r["src_path"].endswith("/" + query):
            return fn
    q = query.lower()
    hits = []
    for fn, r in avail.items():
        hay = " ".join([fn, " ".join(json.loads(r["names"] or "[]")),
                        " ".join(json.loads(r["abbrevs"] or "[]"))]).lower()
        if q in hay:
            hits.append(fn)
    if len(hits) == 1:
        return hits[0]
    if not hits:
        die(f"no brew matches '{query}' (try: 5etools-mgr brew search ...)")
    die("ambiguous '%s' — matches:\n  %s" % (query, "\n  ".join(sorted(hits)[:25])))


def collect_with_deps(con, start: list[str], cfg: dict) -> list[str]:
    """Transitively add homebrew dependencies (via _meta.dependencies -> source abbrevs)."""
    avail = available_map(con)
    src = {r["abbrev"]: r["src_path"] for r in con.execute("SELECT * FROM sources")}
    repo_dir = Path(cfg["homebrew"]["repo_dir"])
    want: list[str] = []
    seen: set[str] = set()
    queue = list(start)
    while queue:
        fn = queue.pop(0)
        if fn in seen:
            continue
        seen.add(fn)
        if fn not in avail:
            warn(f"unknown brew '{fn}' skipped")
            continue
        want.append(fn)
        jf = repo_dir / avail[fn]["src_path"]
        try:
            deps = (json.loads(jf.read_text()).get("_meta", {}) or {}).get("dependencies") or {}
        except Exception:
            deps = {}
        for _ent, abbrevs in deps.items():
            for ab in abbrevs:
                p = src.get(ab)
                if p:  # homebrew dependency
                    depfn = Path(p).name
                    if depfn not in seen:
                        queue.append(depfn)
                # else: official source already shipped with the site -> skip
    return want

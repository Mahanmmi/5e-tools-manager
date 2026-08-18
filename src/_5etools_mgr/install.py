from __future__ import annotations

import json
from pathlib import Path

from _5etools_mgr.output import info, warn, die
from _5etools_mgr.runtime import meta_get, _sha256, _now
from _5etools_mgr.brew import available_map, installed_set, collect_with_deps
from _5etools_mgr.images import rewrite_images
# system.py imports only output+runtime (not install), so this is cycle-free — and lets
# apply_brew_changes (below) live with the rest of the brew file ops.
from _5etools_mgr.system import fix_perms, rebuild_sw


# --------------------------------------------------------------------------- #
# Install / uninstall
# --------------------------------------------------------------------------- #
def brew_dir(cfg) -> Path:
    return Path(cfg["site"]["dir"]) / "homebrew"


def copy_brew(cfg: dict, con, fn: str) -> str:
    """Copy a brew file from the repo into the site homebrew/ dir, rewriting image URLs."""
    avail = available_map(con)
    if fn not in avail:
        die(f"'{fn}' not in available index")
    src = Path(cfg["homebrew"]["repo_dir"]) / avail[fn]["src_path"]
    dst = brew_dir(cfg) / fn
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(rewrite_images(src.read_text(), cfg))
    return avail[fn]["src_path"]


def do_install(cfg, con, filenames: list[str], *, resolve_deps: bool = True) -> list[str]:
    final = collect_with_deps(con, filenames, cfg) if resolve_deps else filenames
    extra = [f for f in final if f not in set(filenames)]
    if extra:
        info("pulling in dependencies: " + ", ".join(extra))
    avail = available_map(con)
    commit = meta_get(con, "repo_commit", "?")
    for fn in final:
        sp = copy_brew(cfg, con, fn)
        h = _sha256(brew_dir(cfg) / fn)
        con.execute(
            "INSERT INTO installed(filename,category,src_path,sha256,repo_commit,installed_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(filename) DO UPDATE SET "
            "sha256=excluded.sha256, repo_commit=excluded.repo_commit, updated_at=excluded.updated_at",
            (fn, avail[fn]["category"], sp, h, commit, _now(), _now()))
    con.commit()
    return final


def do_uninstall(cfg, con, filenames: list[str], *, force: bool = False) -> list[str]:
    inst = installed_set(con)
    avail = available_map(con)
    targets = [f for f in filenames if f in inst]
    missing = [f for f in filenames if f not in inst]
    for m in missing:
        warn(f"'{m}' is not installed")
    # protect dependencies of still-installed brews
    if not force and targets:
        remaining = inst - set(targets)
        src = {r["abbrev"]: Path(r["src_path"]).name for r in con.execute("SELECT * FROM sources")}
        # provided-abbrev -> filename (a brew "provides" its own source abbrevs)
        provides = {}
        for fn in targets:
            for ab in json.loads(avail.get(fn, {"abbrevs": "[]"})["abbrevs"] or "[]"):
                provides.setdefault(ab, fn)
        needed_by = {}
        repo_dir = Path(cfg["homebrew"]["repo_dir"])
        for rfn in remaining:
            r = avail.get(rfn)
            if not r:
                continue
            try:
                deps = (json.loads((repo_dir / r["src_path"]).read_text())
                        .get("_meta", {}) or {}).get("dependencies") or {}
            except Exception:
                deps = {}
            for _e, abbrevs in deps.items():
                for ab in abbrevs:
                    if ab in provides:
                        needed_by.setdefault(provides[ab], []).append(rfn)
        blocked = [t for t in targets if t in needed_by]
        for b in blocked:
            warn(f"keeping '{b}' — still required by: {', '.join(needed_by[b])} (use --force to remove)")
        targets = [t for t in targets if t not in needed_by]
    for fn in targets:
        p = brew_dir(cfg) / fn
        if p.exists():
            p.unlink()
        con.execute("DELETE FROM installed WHERE filename=?", (fn,))
    con.commit()
    return targets


def write_index(cfg, con) -> None:
    bd = brew_dir(cfg)
    bd.mkdir(parents=True, exist_ok=True)
    idx = bd / "index.json"
    readme = None
    if idx.is_file():
        try:
            readme = json.loads(idx.read_text()).get("readme")
        except Exception:
            readme = None
    if readme is None:
        readme = [
            "This file is an index for other homebrew files in this directory.",
            "Managed by 5etools-mgr — do not edit by hand.",
        ]
    to_import = sorted(p.name for p in bd.glob("*.json") if p.name != "index.json")
    idx.write_text(json.dumps({"readme": readme, "toImport": to_import}, indent=2, ensure_ascii=False))


def apply_brew_changes(cfg, con, *, to_install: list[str], to_uninstall: list[str],
                       rebuild: bool = True) -> dict:
    """Apply a desired brew-state diff and refresh the site.

    Uninstalls removed brews (dependency-protected — see `do_uninstall`), installs added
    ones (with deps — see `do_install`), regenerates homebrew/index.json, fixes ownership,
    and rebuilds the service worker unless `rebuild=False`. Shared by the interactive CLI
    picker and the dashboard's `/brew/apply` endpoint so the two paths never drift.

    Returns {"installed": [...], "uninstalled": [...]} — the lists actually affected:
    `installed` includes pulled-in dependencies; `uninstalled` excludes brews that
    dependency-protection chose to keep.
    """
    uninstalled = do_uninstall(cfg, con, to_uninstall) if to_uninstall else []
    installed = do_install(cfg, con, to_install) if to_install else []
    write_index(cfg, con)
    fix_perms(cfg)
    if rebuild:
        rebuild_sw(cfg)
    return {"installed": installed, "uninstalled": uninstalled}


def reapply_installed(cfg, con, *, rebuild: bool = True) -> list[str]:
    """Re-copy every installed brew from the homebrew clone with the CURRENT rewrite rules.

    Heals the deployed files after a rewrite-logic change (e.g. a new upstream URL shape the
    old regex mangled) without a full `update` — no repo pulls, no site build, just the
    copy + index + service-worker refresh. Brews no longer upstream are kept as-is (same
    tolerance as `update`). Shared by `brew reapply` (CLI) and `/brew/reapply` (dashboard).
    """
    inst = sorted(installed_set(con))
    if not inst:
        info("no installed brews — nothing to re-apply")
        return []
    avail = available_map(con)
    targets = [fn for fn in inst if fn in avail]
    for fn in inst:
        if fn not in avail:
            warn(f"installed brew '{fn}' no longer upstream — keeping existing copy")
    if not targets:
        warn("none of the installed brews are in the index — nothing to re-apply")
        return []
    info(f"re-applying {len(targets)} installed brews")
    done = apply_brew_changes(cfg, con, to_install=targets, to_uninstall=[], rebuild=rebuild)
    return done["installed"]

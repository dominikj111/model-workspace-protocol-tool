#!/usr/bin/env python3
"""
docmap — deterministic, extractive preview of long documents and corpora.

One entry point answering "should I read the whole thing, and where?":

  * file, structured    -> section index (delegates to md-index.py)
  * file, unstructured  -> turn/paragraph scent index + salient terms
  * directory           -> one line per text file (corpus map)

Everything is **extraction, never summarization**: labels and hints are verbatim
(truncated) source lines, terms are word counts. No model, no network. This is
deliberate — MWP's contract (`docs/proposal.md`) is that the tool never invents,
and LLM-driven summarization / vector search are explicitly deferred.

Guards (the tool decides, not the model):
  * small-file  — below the byte threshold, print "read it directly" instead of
                  building an index. Deterministic, one call, no reasoning.
  * seen-ledger — a re-run on an unchanged file, inside the window, prints a
                  pointer instead of re-emitting the index (--force overrides).

Usage:
  docmap <path> [--max N] [--width N] [--small BYTES] [--force]
                [--window MIN] [--seen-reset]
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
MD_INDEX = SCRIPT_DIR / "md-index.py"

SMALL_DEFAULT = int(os.environ.get("DOCMAP_SMALL_BYTES", "8192"))
LEDGER_TTL_MIN = 24 * 60

TEXT_EXTS = {".md", ".markdown", ".mdown", ".mkd", ".txt", ".text", ".rst", ".org", ".adoc"}
MD_EXTS = {".md", ".markdown", ".mdown", ".mkd"}
SKIP_DIRS = {"node_modules", "target", "dist", "build", ".git", "vendor", ".cache", "__pycache__"}

# Turn boundaries. Order matters only for readability — first match wins.
TURN_PATTERNS = [
    re.compile(r"^\s*\d+\.\s+z\s+\d+\s+pokyn", re.I),  # duck.ai export (Czech)
    re.compile(r"^\s*\d+\.\s+of\s+\d+\s+", re.I),      # "1. of 2 …" (English)
    re.compile(
        r"^\s*\*\*\s*(user|you|human|assistant|chatgpt|gpt|ai|system|claude|gemini|mistral|llama|copilot)\b",
        re.I,
    ),
    re.compile(
        r"^\s*(user|you|human|assistant|chatgpt|gpt|ai|system|claude|gemini|mistral|llama|copilot)\s*(said)?\s*:",
        re.I,
    ),
]

WORD_RE = re.compile(r"[^\W\d_]{5,}", re.UNICODE)
STOPWORDS = set(
    """
the this that these those and or but if then else for from with within without into onto
about above below between after before during while when where which who whom whose what why how
not no nor only own some any each few more most other such than too very can will just should
now also there here their them they you your yours our ours we us his her hers him she he it its
been being was were are is be am have has had having do does did doing would could may might must
shall out up down off on in of to a an by as at so document documents file files line lines text
section sections example examples code using used use page pages note notes thing things
user assistant prompt prompts response reply message messages conversation chat
""".split()
)


# ── small helpers ─────────────────────────────────────────────────────────────

def trunc(s: str, n: int) -> str:
    s = " ".join(s.split())
    if len(s) <= n:
        return s
    return s[: n - 1].rstrip() + "…"


def human_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def estimate_tokens(n: int) -> int:
    return max(1, n // 4)


def read_text(path: Path, limit: int | None = None) -> str:
    raw = path.read_bytes()
    if limit is not None:
        raw = raw[:limit]
    return raw.decode("utf-8", errors="replace")


def norm_text(s: str) -> str:
    """Whitespace-folded text — makes duplicate detection robust to wrapping."""
    return re.sub(r"\s+", " ", s).strip()


def content_hash(*parts: str) -> str:
    return hashlib.sha1("\x00".join(norm_text(p) for p in parts).encode("utf-8", "replace")).hexdigest()


def title_from_text(raw: str) -> str:
    for ln in raw.splitlines()[:40]:
        t = ln.strip()
        if not t or t.startswith("```") or t.startswith("~~~"):
            continue
        if t.startswith("#"):
            return trunc(t.lstrip("#").strip(), 80)
        return trunc(t, 80)
    return ""


def md_sections(path: Path) -> list[str]:
    """Delegate structured markdown to md-index.py — one source of truth."""
    if not MD_INDEX.exists():
        return []
    try:
        p = subprocess.run(
            [sys.executable, str(MD_INDEX), str(path), "--format", "text"],
            capture_output=True, text=True,
        )
    except OSError:
        return []
    if p.returncode != 0:
        return []
    return [ln for ln in p.stdout.splitlines() if ln.strip()]


# ── boundary detection ────────────────────────────────────────────────────────

def is_turn_start(line: str) -> bool:
    return any(p.match(line) for p in TURN_PATTERNS)


def detect_turns(lines: list[str]) -> list[tuple[int, int]]:
    starts = [i for i, ln in enumerate(lines) if is_turn_start(ln)]
    if len(starts) < 2:
        return []
    out = []
    for k, s in enumerate(starts):
        e = starts[k + 1] - 1 if k + 1 < len(starts) else len(lines) - 1
        out.append((s, e))
    return out


def detect_blocks(lines: list[str]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    start: int | None = None
    for i, ln in enumerate(lines):
        if ln.strip() == "":
            if start is not None:
                out.append((start, i - 1))
                start = None
        elif start is None:
            start = i
    if start is not None:
        out.append((start, len(lines) - 1))
    return out


def detect_lead(lines: list[str]) -> tuple[int, int] | None:
    """The opening prose block before the first blank line, when one exists.

    In a document this is the abstract or summary; in longer unstructured text it is
    the opening statement. A heading, rule, or table starts the file differently and
    is not a lead. Kept small and conservative so it neither fires on structured
    files nor replaces the section index.
    """
    n = len(lines)
    s = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if s is None or s >= n - 2:
        return None
    if lines[s].strip().startswith(("#", "---", "```", "~~~", "|")):
        return None
    e = s
    while e + 1 < n and lines[e + 1].strip() != "":
        e += 1
    if e - s > 40:
        return None
    if sum(1 for ln in lines[e + 1:] if ln.strip()) < 3:
        return None
    return s, e


def entry_text(lines: list[str], s: int, e: int, width: int) -> tuple[str, str]:
    """Label = first substantive line; hint = the next one. Verbatim, truncated."""
    label = ""
    j = s
    while j <= e:
        t = lines[j].strip()
        if t and not t.startswith("```") and not t.startswith("~~~"):
            label = t
            break
        j += 1
    hint = ""
    for k in range(j + 1, e + 1):
        t = lines[k].strip()
        if not t or t.startswith("```") or t.startswith("~~~"):
            continue
        hint = t
        break
    return trunc(label, width), trunc(hint, width)


# ── salient terms ─────────────────────────────────────────────────────────────

def salient_terms(text: str, limit: int = 12) -> list[str]:
    counts: dict[str, int] = {}
    for m in WORD_RE.finditer(text.lower()):
        w = m.group(0)
        if w in STOPWORDS:
            continue
        counts[w] = counts.get(w, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [w for w, _ in ranked[:limit]]


# ── seen-ledger guard ─────────────────────────────────────────────────────────

def find_mwp_root() -> Path | None:
    d = Path.cwd().resolve()
    while True:
        if (d / ".mwp").is_dir():
            return d
        if d.parent == d:
            return None
        d = d.parent


def ledger_path() -> Path:
    root = find_mwp_root()
    if root:
        return root / ".mwp" / "cache" / "docmap.seen"
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "mwp" / "docmap.seen"


def read_ledger(path: Path) -> dict[str, tuple[str, str, float]]:
    entries: dict[str, tuple[str, str, float]] = {}
    try:
        for line in path.read_text().splitlines():
            parts = line.split("\t")
            if len(parts) != 4:
                continue
            p, mt, sz, ts = parts
            entries[p] = (mt, sz, float(ts))
    except (OSError, ValueError):
        pass
    return entries


def write_ledger(path: Path, entries: dict[str, tuple[str, str, float]]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        rows = [
            f"{p}\t{mt}\t{sz}\t{int(ts)}"
            for p, (mt, sz, ts) in entries.items()
            if now - ts <= LEDGER_TTL_MIN * 60
        ]
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(rows) + ("\n" if rows else ""))
        os.replace(tmp, path)
    except OSError:
        pass


# ── modes ─────────────────────────────────────────────────────────────────────

def file_map(target: Path, args: argparse.Namespace) -> None:
    st = target.stat()
    size = st.st_size
    lines = read_text(target).splitlines()
    n = len(lines)

    print(f"# docmap: {target}  ({n} L, {human_bytes(size)}, ~{estimate_tokens(size)} tok)")

    if size < args.small and not args.force:
        print(f"# small file (< {human_bytes(args.small)}) — read it directly (--force to index).")
        return

    if not args.force and args.window > 0:
        lp = ledger_path()
        rec = read_ledger(lp).get(str(target))
        if rec and rec[0] == str(st.st_mtime_ns) and rec[1] == str(size):
            age = max(0.0, (time.time() - rec[2]) / 60)
            if age <= args.window:
                print(f"# unchanged — indexed {age:.0f} min ago.")
                print("# If that index is still in your context, do not re-run. --force to re-emit.")
                return

    # A detected turn marker already separates the roles — the lead line would
    # only duplicate the first turn.
    turns = detect_turns(lines)
    lead = None if turns else detect_lead(lines)
    if lead:
        s, e = lead
        seg = lines[s:e + 1]
        tok = estimate_tokens(sum(len(x) + 1 for x in seg))
        print(f"# lead [L{s + 1}–{e + 1}] ~{tok} tok: {trunc(' '.join(seg), 160)}")

    terms = ", ".join(salient_terms(read_text(target, 512 * 1024)))
    sections = md_sections(target)
    structured = target.suffix.lower() in MD_EXTS or len(sections) >= 3

    # Transcript structure (turns) beats incidental markdown inside the prose —
    # a chat export is navigated by its Q/A turns, not by headings an answer uses.
    if turns:
        print(f"# mode: turns | {len(turns)} turns")
        print(f"# terms: {terms}")
        print("")
        print("## Turns")
        shown = turns[: args.max]
        for s, e in shown:
            label, hint = entry_text(lines, s, e, args.width)
            suffix = f" — {hint}" if hint and hint != label else ""
            print(f"- [L{s + 1}–{e + 1}] {trunc(label, 70)}{suffix}")
        if len(turns) > len(shown):
            print(f"# ... +{len(turns) - len(shown)} more turns (raise --max)")
    elif structured:
        print(f"# mode: sections | {len(sections)} sections")
        print(f"# terms: {terms}")
        print("")
        shown = sections[: args.max]
        for ln in shown:
            print(ln)
        if len(sections) > len(shown):
            print(f"# ... +{len(sections) - len(shown)} more sections (raise --max)")
    else:
        blocks = detect_blocks(lines)
        print(f"# mode: blocks | {len(blocks)} blocks")
        print(f"# terms: {terms}")
        print("")
        print("## Blocks")
        shown = blocks[: args.max]
        for s, e in shown:
            label, hint = entry_text(lines, s, e, args.width)
            suffix = f" — {hint}" if hint and hint != label else ""
            print(f"- [L{s + 1}–{e + 1}] {label}{suffix}")
        if len(blocks) > len(shown):
            print(f"# ... +{len(blocks) - len(shown)} more blocks (raise --max)")

    if args.window > 0:
        lp = ledger_path()
        entries = read_ledger(lp)
        entries[str(target)] = (str(st.st_mtime_ns), str(size), time.time())
        write_ledger(lp, entries)


def corpus_map(target: Path, args: argparse.Namespace) -> None:
    files: list[tuple[Path, int]] = []
    total = 0
    for root, dirs, names in os.walk(target):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for name in names:
            p = Path(root) / name
            if p.suffix.lower() not in TEXT_EXTS:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size == 0:
                continue
            files.append((p, st.st_size))
            total += st.st_size
    files.sort(key=lambda x: str(x[0]))

    # Read once per file and fingerprint it. Two signatures per file: the whole
    # content, and the content with the opening line removed. Corpora routinely
    # duplicate a body across files that differ only in the first line (a title, a
    # header, a lead) — the token cost is in the body, so collapse it before the
    # reader pays for it twice.
    recs: list[dict] = []
    for p, size in files:
        try:
            raw = read_text(p)
        except OSError:
            continue
        lines = raw.splitlines()
        fi = next((i for i, ln in enumerate(lines) if ln.strip()), None)
        body = "\n".join(lines[fi + 1:]) if fi is not None else ""
        recs.append({
            "p": p, "size": size, "lines": len(lines),
            "title": title_from_text(raw),
            "h_full": content_hash(raw),
            "h_body": content_hash(body),
            "body_len": len(norm_text(body)),
            "dups_full": [], "dups_body": [],
        })

    seen_full: dict[str, dict] = {}
    seen_body: dict[str, dict] = {}
    retained: list[dict] = []
    for r in recs:
        if r["h_full"] in seen_full:
            seen_full[r["h_full"]]["dups_full"].append(r)
            continue
        seen_full[r["h_full"]] = r
        if r["body_len"] >= 256 and r["h_body"] in seen_body:
            seen_body[r["h_body"]]["dups_body"].append(r)
            continue
        if r["body_len"] >= 256:
            seen_body[r["h_body"]] = r
        retained.append(r)

    collapsed = len(recs) - len(retained)
    unique_bytes = sum(r["size"] for r in retained)
    head = f"# docmap: {target}  ({len(recs)} files"
    if collapsed:
        head += f", {len(retained)} unique"
    head += f", {human_bytes(total)}, ~{estimate_tokens(total)} tok"
    if collapsed:
        head += f" (unique ~{estimate_tokens(unique_bytes)} tok)"
    print(head + ")")
    print("# mode: corpus")
    if total <= 1024 * 1024:
        blob = ""
        for r in retained[:200]:
            try:
                blob += read_text(r["p"], 64 * 1024)
            except OSError:
                continue
        print(f"# terms: {', '.join(salient_terms(blob))}")
    print("")

    def short(p: Path) -> str:
        return p.name if len(p.name) < 48 else p.name[:45] + "…"

    shown = retained[: args.max]
    for r in shown:
        rel = r["p"].relative_to(target.parent)
        suffix = f"  {r['title']}" if r["title"] else ""
        print(f"- {rel}  ({r['lines']} L, {human_bytes(r['size'])}){suffix}")
        if r["dups_body"]:
            parts = []
            for d in r["dups_body"]:
                t = d["title"]
                parts.append(f"{short(d['p'])} ({trunc(t, 48)})" if t else short(d["p"]))
            print(f"  ⧉ same body, different lead ×{len(r['dups_body'])}: {', '.join(parts)}")
        if r["dups_full"]:
            names = ", ".join(short(d["p"]) for d in r["dups_full"])
            print(f"  ⧉ exact duplicate ×{len(r['dups_full'])}: {names}")
    if len(retained) > len(shown):
        print(f"# ... +{len(retained) - len(shown)} more files (raise --max)")
    if collapsed:
        n_full = sum(len(r["dups_full"]) for r in retained)
        n_body = sum(len(r["dups_body"]) for r in retained)
        print(
            f"# collapsed {collapsed} duplicate file(s) — "
            f"{n_full} exact, {n_body} shared-body (their leads shown inline)."
        )


# ── entry ─────────────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="Deterministic extractive doc/corpus map.")
    ap.add_argument("path", type=Path)
    ap.add_argument("--max", type=int, default=120, help="max entries (default 120)")
    ap.add_argument("--width", type=int, default=96, help="hint truncation width (default 96)")
    ap.add_argument("--small", type=int, default=SMALL_DEFAULT,
                    help=f"small-file threshold in bytes (default {SMALL_DEFAULT})")
    ap.add_argument("--force", action="store_true", help="ignore small-file + seen guards")
    ap.add_argument("--window", type=int, default=60,
                    help="seen-ledger suppression window in minutes, 0 disables (default 60)")
    ap.add_argument("--seen-reset", action="store_true", help="clear the seen ledger, then exit")
    args = ap.parse_args()

    if args.seen_reset:
        try:
            ledger_path().unlink()
            print(f"# docmap: cleared {ledger_path()}")
        except OSError:
            print("# docmap: nothing to clear")
        return 0

    target = args.path
    if not target.exists():
        print(f"# docmap: not found: {target}", file=sys.stderr)
        return 1

    target = target.resolve()
    if target.is_dir():
        corpus_map(target, args)
    else:
        file_map(target, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())

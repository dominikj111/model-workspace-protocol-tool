---
name: mapping
description: Use to navigate large documents and document corpora when targeted reading saves tokens over reading everything. MWP's extractive mapper — cascade-aware. Covers docmap (entry point) and md-index (section engine).
---

# Document Mapping — navigate long files and corpora with docmap

In an MWP session the cascade already delivers the context files along the path —
**never index those**. Mapping is for **terrain files**: large design docs
(`proposal.md`), long proposals and reports, exported chat transcripts, or corpora
of many small documents.

`bash .mwp/docmap.sh <path>` is the single entry point. It decides the mode, applies
the size threshold, and emits an **extractive** map — never a summary. Read the map,
then read only the spans/files you actually need.

There is a cost floor: the map itself costs tokens. If you would read most of the
file anyway, read the file. `docmap` makes the small-file call for you (below), so
you never have to compute a threshold mid-task — one call, one answer.

## Procedure

1.  **Run docmap once** on the file or directory:
    ```bash
    bash .mwp/docmap.sh <path>
    ```
2.  **Act on what it prints:**
    - `mode: sections` — read only the line ranges you need (`L<start>–<end>`).
    - `mode: turns` / `mode: blocks` — the scent index for unstructured text; the
      same line-range rule applies.
    - `mode: corpus` — one line per file; pick the files and read them in **one**
      batch rather than one call per file.
    - `small file … read it directly` — skip mapping; read the whole file.
3.  **Stop mapping the moment you have the answer.** Do not map again for the same
    target in the same session.

## Modes at a glance

| Input | Mode | Output |
|-------|------|--------|
| File with headings (`.md`, or ≥3 detected headings) | `sections` | heading index with line ranges (via `md-index`) |
| File with turn markers (chat export) | `turns` | one line per Q/A turn + line range |
| Other unstructured text (`.txt`, plain prose) | `blocks` | one line per paragraph + line range |
| Directory | `corpus` | one line per text file — name, size, title |

Every mode also prints a `# terms:` line — a cheap lexical scent of the document's
salient words. It is extracted (word counts), not inferred.

Turn detection (takes precedence over incidental markdown inside an answer) recognises
`1. z N pokynů uživatele…`, `N. of M…`, and `User:` / `Assistant:` / `ChatGPT:` /
model-name role markers.

## Guards — do not burn tokens twice

`docmap` guards the mechanical cases; you guard the contextual one:

- **Small file** — under the byte threshold, `docmap` tells you to read the file
  directly instead of indexing it. Override with `--force` only if you have a reason.
- **Seen ledger** — an unchanged file already mapped inside the window prints a
  pointer instead of re-emitting the map. `--force` re-emits; `--seen-reset` clears.
- **Already in context (your rule)** — if the file, or a map of it, is already
  visible in your context, **do not call docmap on it again**. The ledger cannot see
  files your harness read directly; only you can.

## Reference

```bash
bash .mwp/docmap.sh <path>                 # map a file or directory
bash .mwp/docmap.sh <path> --max 200       # allow more entries (default 120)
bash .mwp/docmap.sh <path> --force         # ignore small-file + seen guards
bash .mwp/docmap.sh <path> --seen-reset    # clear the seen ledger
bash .mwp/md-index.sh <file> --format text # section index only (docmap shells out to this)
```

`md-index` remains the section engine: headings + line ranges, for a Markdown file
you already know is structured. `docmap` is the superset — use it unless you
specifically want headings only.

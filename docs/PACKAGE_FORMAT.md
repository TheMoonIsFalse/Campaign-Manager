# Reference package format 1.0

A folder, or a zip of one, that the extractor writes and the Vault reads. The single implementation is `src/refpkg`.

| File | Needed? |
|---|---|
| `manifest.json` | Expected. If missing, imports in compatibility mode and is marked "needs review" |
| `chunks/chunks.jsonl`, `extracted-text/pages.jsonl`, `extracted-text/full-text.md` | At least one must contain text |
| `reports/extraction-report.md`, `reports/warnings.json` | Optional |

Without chunks, the Vault makes one search entry per page, says so in the warnings, and marks the book "needs review".
The same file names directly in the package's top folder are also accepted.

## manifest.json

Written by the extractor: `package_format` (`campaign-reference-package`), `package_version` (`1.0`), `status`
(`complete` or `needs_review`), `source_title`, `source_author`, `source_publisher`, `source_filename`, `source_sha256`,
`source_status`, `license_notes`, `tags`, `created_at`, `page_count`, `chunk_count`, `ocr_used`, `ocr_pages`,
`problem_pages`, `skipped_characters`, `skipped_lines`, `chunk_size`, `chunk_overlap`, `elapsed_seconds`.

**Every field is optional when importing.** A missing title comes from the file name. A value of the wrong type is
ignored, usually with a warning. An unrecognised `source_status` becomes `Unknown`; it is never guessed. Older names
such as `title`, `author` and `publisher` are understood. The original manifest is stored unchanged.

## JSONL records

- Chunk: `text` (or `content`), and optionally `chunk_id`, `page_start`, `page_end`, `section`, `tags`, `quality`.
- Page: `page`, `text`, and optionally `method`, `quality`, `headings`, `heading_sizes`, `removed`,
  `skipped_characters`, `skipped_lines`. `method` is `text`, `basic`, `ocr` or `none`.

`quality` is `good`, `partial` (some text skipped), `ocr`, `low`, or `empty`. `[?]` marks unreadable characters.

Blank lines are fine. A missing page number stays missing.

## What is refused

Invalid JSON (with the line number), no text at all, a newer major version of this format, and zips with unsafe paths,
links, passwords or excessive size. A refused package changes nothing.

## Duplicates

Compared within the same shelf (the shared library, or one campaign). Same text means the same book. A matching
`source_sha256`, or else matching title and file name, with different text means a different version of it.
The choices are skip (default), replace, or keep both.

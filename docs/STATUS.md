# Project status

Built new in December 2026. The original source code was not available, so nothing here is copied from it or
confirmed to match it.

| Goal | State | Evidence |
|---|---|---|
| One-command start, app menu icon | Done | `campaign-tools`, `install-launcher.sh`, `test_second_launch_reuses_running_copy` |
| Five or more separate campaigns | Done | `test_five_campaigns_are_isolated` |
| Import a package with no author | Done | `test_missing_optional_fields_import` |
| Bad package changes nothing; duplicate rules | Done | `test_invalid_package_changes_nothing`, `test_duplicate_policies` |
| Batch survives bad files and crashes | Done | `test_batch_survives_bad_file_and_crash_and_keeps_working`, `test_killed_worker_and_cancel` |
| Two columns, stat blocks, page tracing | Done; also checked by hand-run on the official SRD 5.1 (403 pages) and SRD 5.2.1 (364 pages), about a minute each. **Not tried on third-party books** | `test_columns_and_stat_block` |
| Badly made PDFs: skip what cannot be read | Done; also run against Mozilla's pdf.js test collection | `tests/test_messy_pdfs.py` |
| Plan the next session from the last one | Done | `test_plan_next_session` |
| Very long notes, search opens the right spot | Done; tested with a 5 MB note | `test_huge_note_is_kept_whole_and_searchable` |
| Recordings to text, offline, resumes after a stop | Done; tried on generated table talk, quiet audio and three short human clips. **Not tried on a real session recording** | `tests/test_sessions.py`; `test_real_speech` needs `SPEECH_MODEL` and `SPEECH_FILE` |
| Works fully without AI | Done; only the speech setup can reach the internet, and only when asked | `test_nothing_is_downloaded_without_asking`, `test_only_the_speech_download_can_reach_the_internet` |
| DM packet, player-safe recap | Done | `test_player_documents_never_leak`, `test_dm_documents` |
| Backup and restore | Done; tested to a new folder, **not a second computer** | `test_backup_restores_everything_elsewhere` |
| Knowing who is speaking in a recording | Not started | |
| Optional AI helper for notes | Not started | |
| Larger tool launcher | Not started (later milestone) | |

## Waiting

Discussed but not built. Remove an item once it is done and in the table above.

| Item | Waiting for |
|---|---|
| Windows and Mac support | Deliberately postponed until the software is otherwise complete. Known Linux-only parts: `fcntl` lock in `src/localweb`, `SIGALRM` page time limit in `src/pdf_extractor/extract.py`, `os.nice` in `src/transcriber`, `xdg-open`, and the shell start scripts |
| First run on the owner's Linux computer, including a real session recording | Access to that computer |
| Compare with the old app and move its data over | The old files; steps below |
| Speaker labels in transcripts | Suggested as the next feature; not yet decided |
| Optional AI helper for notes | Later; must stay optional and removable |
| Larger tool launcher | Later milestone |

## When the old files turn up

1. Copy the old folders before opening them with anything. This app refuses to open a database it did not create.
2. Try the old reference packages in Reference library, Add books.
3. Compare the old database's tables with `src/campaign_vault/db.py`, then write a one-time importer.
4. Compare features and carry over what is missing.

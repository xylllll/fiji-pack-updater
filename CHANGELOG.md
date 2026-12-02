# Changelog

## v1.3.1 — 2026-12-02

- **Fix duplicate old-version jars left after an update** (e.g.
  `json-20240303.jar` next to `json-20250517.jar`, which makes Fiji fail at
  startup with “Multiple obsolete versions … exist”):
  - use the update-site `previous-version` metadata (`replaced_by`) to find old
    filenames whose replacement is installed, not just the jar-name family heuristic;
  - broaden version detection to date-style suffixes (`json-20240303`, `2024.01.01`);
  - if the old version is modified but its current replacement is already installed,
    move the old file to the backup anyway so the duplicate is removed from the
    classpath (the modified content is preserved in the backup and reported).
- Added tests for previous-version duplicate repair and modified-old-version backup.

## v1.3.0 — 2026-12-02

- **Clean up files removed from the update site:** plugin entries in `db.xml.gz` without a
  current `<version>` are treated as obsolete. If the local file matches a known official
  checksum it is moved to the backup (removed from the install); modified/unknown obsolete
  files are kept and backed up. This mirrors the built-in updater's `OBSOLETE` handling.
- **“Update-site files only” mode** (`only_update_site_files`, GUI checkbox,
  `--only-site-files`): skip package members not tracked by the official update-site
  database, such as the bundled Java runtime and launcher. This reduces a full-package
  diff to the same update-site file set the built-in updater uses (e.g. 793 → 221 on the
  test install). Default is off, preserving full-package consistency.
- Track and report skipped runtime files; the install record and check status note when
  only-site mode was used so switching back to full consistency is visible.
- Obsolete-file cleanup is verified against the update-site/local-db checksums; modified
  files are preserved, never silently deleted.

## v1.2.1 — 2026-12-02

- **Hardened incremental downloads for large updates / unstable mirrors:**
  - one HTTP Range request per small ZIP member (local header + compressed data combined),
    halving request count and avoiding official-mirror rate limiting;
  - members ≥256 KB store their compressed bytes in a `.compressed.part` file and resume
    at byte level across dropped connections and restarts, then decompress and verify;
  - cap concurrency for batches ≥100 files, pace request starts, and apply a 10 s cooldown
    on HTTP 403/429;
  - track mirror health so a timing-out mirror (e.g. Pasteur) is deprioritized for the
    rest of the run;
  - keep completed member downloads in a sibling `.fiji-pack-updater-cache-<sha>` directory
    so a failed/retried update resumes instead of starting over;
  - clearer error message pointing to retry/resume and the full-package mode.
- Tests now patch process detection so they pass while Fiji is running.

## v1.2.0 — 2026-12-02

- **Modification-aware incremental updates:** use the official update-site `db.xml.gz`
  (current + previous-version checksums) to tell an *unmodified official old file* from a
  *user-modified file*. Only files that changed in the complete package **and** are locally
  unmodified are downloaded/replaced.
- Locally modified files are kept in place, copied into the backup directory, and reported
  instead of being overwritten. Can be disabled with `preserve_modified_files=false` or
  `--overwrite-modified` (behaves like the updater's forced update).
- Files not tracked by update sites (Java runtime, launcher, config) use per-file CRCs from
  the previous install manifest (schema 2). First run without a manifest falls back to
  “update if different” and logs the files it could not verify.
- Renamed jar families: an unmodified official old jar is replaced by the package's new jar;
  a modified/unknown local jar is preserved and the new same-family jar is skipped with a
  conflict warning (avoids duplicate libraries).
- `.checksums` is treated as a local cache and never replaced. `db.xml.gz` is preserved when
  locally modified (keeps custom update sites such as CopilotJ).
- Complete-package mode now writes a schema-2 manifest so the next incremental update has a
  trusted per-file CRC baseline.
- New `--overwrite-modified` CLI flag and GUI checkbox; README updated.

## v1.1.0 — 2026-12-01

- **Incremental updates (default):** read the official package's ZIP central directory
  (a few hundred KB) and download only the members whose size/CRC-32 differs locally.
  A typical update downloads a few MB instead of ~673 MB. Java runtime and launcher
  changes are included automatically because the complete package remains the source of truth.
- Each changed member is fetched with HTTP Range, decompressed, and verified against the
  package's CRC-32; the central directory is cross-checked between mirrors.
- Replaced/removed files are backed up and rolled back on failure; old versions of renamed
  jars are moved out of `jars/` automatically.
- Writes `.fiji-pack-updater-package.json` so later updates can detect package files
  that were dropped.
- Full-package mode remains available (`update_mode=full`, GUI selector, `--full`).

## v1.0.0 — 2026-11-28

Initial public release.

- Download the official Fiji complete package (Windows x64) and verify its SHA-512.
- Speed-test the France Pasteur mirror and the official source, then use the fastest.
- Parallel HTTP Range downloads (default 10 connections, 8 MB chunks).
- Per-chunk retry and resume across restarts.
- DNS-over-HTTPS fallback (AliDNS / DNSPod), DNS cache, and stale-IP fallback.
- Safe replacement: staging directory, backup, rollback on failure.
- Restore user-added files from the old installation (`plugins`, `macros`, `scripts`,
  `luts`, `jars`, `lib`) with duplicate-library filtering.
- Chinese Tkinter GUI and a command-line interface.
- Network diagnostics (`--cli diagnose`).
- Original icon; unofficial project name to avoid confusion with Fiji/ImageJ.

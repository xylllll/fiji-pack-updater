# Changelog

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

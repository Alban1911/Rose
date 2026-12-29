# Skin library distribution

How Rose gets its skin library, why it is done this way, and what would need a change in [LeagueSkins](https://github.com/Alban1911/LeagueSkins). Measured on 2026-12-29 against the real library, with no login.

## The library

LeagueSkins holds one small package per skin and chroma. A workflow lists them in `manifest.json` (git blob SHA-1 and size of each file) on its `manifest` branch at every push.

| Version | Files | Size | Changed since the version before |
| --- | --- | --- | --- |
| 26.20 | 10,859 | 147 MiB | |
| 16.21 | 10,941 | 168 MiB | 10,900 files |
| 16.22 | 11,001 | 4,658 MiB | 10,960 files |
| 16.23 | 11,024 | 4,692 MiB | 10,983 files |
| 26.24 | 11,053 | 165 MiB | 11,012 files |

Two things follow:

- **A game version is a full download.** Comparing files does not help when they all change. One request per file is then 11,000 requests, and GitHub answered 429 after 1,205 of them.
- **The size can grow thirty times.** A design that holds for 165 MiB must also hold for 5 GiB.

## How Rose downloads it

`utils/download/skin_sync.py`:

1. **Manifest.** One request to `raw.githubusercontent.com`, answered 304 when nothing changed.
2. **Compare.** Files that match what was recorded for them (size and modification time) are trusted. The others are hashed once.
3. **Files, together.** `utils/download/git_fetch.py` asks `github.com` for the missing blobs by SHA in one git protocol v2 fetch, the request a partial clone's checkout makes. The answer is one packfile. A request asks for at most 12,000 files and 512 MiB.
4. **Files, one by one.** Only what step 3 did not give, 1,000 per start at most.
5. **Finish.** After a complete sync, files that left the library are removed if they were not modified.

The state file and the folders are those of earlier versions: an existing library is continued, and an earlier Rose can still read it.

### Integrity

- Each blob is named by the SHA-1 computed from its bytes. It is written only if the manifest lists that SHA with that size.
- Files are written beside their destination and moved over it, so a reader sees the old file or the new one.
- The answer is untrusted input: object count, sizes, decompression, deltas and the memory held for them are bounded, and only blobs are accepted.
- SHA-1 protects against damage and mix-ups. Authenticity rests on HTTPS and on GitHub, as before: the manifest is not signed.

### Interruptions

| What happens | What is lost |
| --- | --- |
| The connection drops | The file being received. The rest is asked for again, 12 requests per batch at most |
| Rose is killed | The file being written. Files recorded less than 2 s before are hashed again |
| The disk is full | Nothing already in place. The sync stops and says so |
| A file is in use | That file, until the next start |
| GitHub cannot be reached | The sync stops after 12 files in a row |

### Limits

A refusal for GitHub's limit (429, or 403 with its headers), on either way of downloading, stops both. The wait (`Retry-After`) is saved and applies after a restart. The other way is never used to get around it. GitHub publishes no figure for anonymous downloads. It [recommends](https://docs.github.com/en/repositories/creating-and-managing-repositories/repository-limits) at most 15 git reads per second for one repository, all users together, so Rose makes few large requests rather than many small ones.

## Measurements

One home connection, Windows 11, Python 3.12. Every library was then checked with `git hash-object` against the listing of GitHub's API.

| Case | Requests | Received | Time | Peak memory |
| --- | --- | --- | --- | --- |
| One by one, first start (from a user's log) | 1,205 files, then 429 | | 50 s | |
| Empty library: 11,053 files, 165 MiB | 2 | 113 MiB | 12 to 13 s | 83 MiB |
| Library left at 1,267 files by the 429 | 2 | 109 MiB | 11.8 s | 75 MiB |
| Connection cut twice, after 40 MiB each time | 4 | 115 MiB | 23.4 s | 80 MiB |
| Killed at 4,147 files, then started again | 2 | 90 MiB | 10.3 s | 80 MiB |
| 16.21 to 26.24: 11,012 files | 2 | 103 MiB | 11.9 s | 96 MiB |
| 30% of 16.23: 3,304 files, 1.2 GiB | 3 | 1.1 GiB | 107 s | 66 MiB |
| Nothing new | 1 | 0 | 0.6 s | 64 MiB |

Not measured: a full 4.7 GiB library, many users at once, and the limit GitHub sets on git fetches.

## What needs LeagueSkins

These cannot be done from Rose. They need write access to LeagueSkins, or the tool that makes the packages, which is not in either repository.

### 1. Stop stamping the version in every package

The highest gain, and no change in Rose. `META/info.json` holds `"Version": "Patch 16.xx"`, so every package changes at every version even when the skin does not. All files compared, from 26.20 to 16.21:

| | Files | Size |
| --- | --- | --- |
| Only the version stamp changed | 10,634 | 99 MiB |
| Only the rest of `META/info.json` changed | 15 | 19 MiB |
| Game content changed, or new | 230 | 30 MiB |
| Other files changed (names, listings) | 21 | 9 MiB |
| Identical | 41 | 11 MiB |

Without the stamp, that update is 266 files instead of 10,900. From 16.21 to 26.24 the content of most packages did change; the stamp alone accounts for 2,786 files. The version can live in the manifest.

### 2. Publish packs as release assets

GitHub [states](https://docs.github.com/en/repositories/working-with-files/managing-large-files/about-large-files-on-github) no bandwidth limit for release assets, and they are served by a CDN. The whole 26.24 library is 83 MiB as one `.tar.zst`. A workflow would publish, per version, a full pack, a pack of what changed since the previous version, and an index with the SHA-256 of each.

It would take the load off git fetches and make the first download about a quarter smaller. It is not implemented in Rose: there is nothing published to download, and a client for a format nobody serves cannot be validated. The git fetch stays the way to repair single files either way.

### 3. Sign the manifest

A signature (Ed25519, public key in Rose) and SHA-256 per file would make a tampered repository detectable. The private key has to be the maintainer's.

### Rights

LeagueSkins has no license, and its packages derive from Riot Games' assets. Mirroring them elsewhere needs permission. Rose only reads the repository it always read.

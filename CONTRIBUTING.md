# Contributing to Rose

Thanks for helping out. Bug reports, translations and pull requests are all welcome, and [Discord](https://discord.com/invite/roseskins) is the place for questions. The second half of this page, [Architecture](#architecture), explains how the pieces fit together.

## Reporting bugs

Use the [**Bug report**](https://github.com/Alban1911/Rose/issues/new/choose) form. It asks for your Rose version, League patch, region and game mode, the message in Rose's **Troubleshooting** panel, and the latest log from **Open Logs Folder**. Remove party tokens, account names and personal paths before posting. Ideas go in the **Feature request** form.

## Development setup

You need Windows 10 or 11 and Python 3.11 or newer (CI uses 3.12).

```powershell
git clone https://github.com/Alban1911/Rose.git
cd Rose
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Rose needs Pengu Loader built before it can run from source. Building it needs [Visual Studio Build Tools](#build-tools).

```powershell
python scripts/build_pengu_loader.py   # Pengu Loader.exe, from vendor/PenguLoader-1.1.6/
```

Then run Rose from an **elevated** terminal:

```powershell
python main.py --dev --verbose
```

`--dev` skips the launcher (update check, skin sync) and writes no log files unless you add `--logs`. `--debug` logs even more.

**Party Mode** needs a relay URL. Either set `ROSE_RELAY_URL`, or create the gitignored `party/network/relay_config.py`:

```python
RELAY_URL = "wss://<relay-host>"
```

To work on the relay itself, run it locally and point Rose at it with `ROSE_RELAY_URL=ws://127.0.0.1:8787` (see [Party relay](#party-relay)).

## Building

`scripts/build_pyinstaller.py` is the build entry point: it builds Pengu Loader, then packages Rose with PyInstaller. Don't run `pyinstaller Rose.spec` directly. The build refuses to start without `party/network/relay_config.py`, so Party Mode never ships without a relay.

| Command | Output |
| --- | --- |
| `python scripts/build_pyinstaller.py` | `dist/Rose/` (add `--skip-pengu-loader` to reuse the current loader build) |
| `python scripts/build_all.py` | The above, plus `installer/Rose_Setup_<version>.exe` |
| `python scripts/create_update_package.py` | `installer/update_package_<version>.zip`, the package the auto-updater downloads |

### Build tools

- **Visual Studio Build Tools** with:
  - .NET desktop build tools, WPF, and the .NET Framework 4.7.2 targeting pack (Pengu Loader)
- **Inno Setup 6**, only for the installer

## Tests and checks

CI runs all of these on every pull request and every push to `main`. Run the ones for what you touched before opening a pull request.

```powershell
# Python unit tests: test/ and every package's tests/ folder (Windows only)
$suites = @('test') + (Get-ChildItem -Directory | ForEach-Object { Join-Path $_.Name 'tests' } | Where-Object { Test-Path $_ })
foreach ($suite in $suites) { python -m unittest discover -s $suite -t . }

# Python lint: syntax errors and undefined names only
python -m pip install ruff
python -m ruff check . --select E9,F63,F7,F82

# Plugins: syntax check, then the JS regression tests (Node.js 22+)
git ls-files 'Pengu Loader/plugins/*.js' | ForEach-Object { node --check $_ }
node --test "test/*.test.cjs"

# Party relay
cd relay-worker; npm ci; npm run typecheck; npm test; cd ..
```

- Python tests need Windows: several modules call `ctypes.windll` when imported.
- A plugin with a syntax error doesn't fail loudly; it just never loads in the client. Always run `node --check`.
- Put Python tests in the `tests/` folder (with an `__init__.py`) of the package they cover. CI picks up a new package's `tests/` folder by itself.
- `scripts/test_startup_diagnostics.ps1` and `scripts/test_update_prompt.ps1` are manual checks for the diagnostics collector and the update prompt.

CI also lints the workflows in `.github/` (actionlint, zizmor) and reviews dependency changes.

## Pull requests

- Branch off `main`: `fix/chroma-crash`, `feat/skin-preview`, `docs/readme`.
- Write commits as `type(scope): summary`, like the history: `fix(party): ...`, `feat(mods): ...`.
- Keep one change per pull request, and make sure CI passes.
- Skin package bugs (a broken model, missing sounds) belong in [LeagueSkins](https://github.com/Alban1911/LeagueSkins), not here.

## Writing plugins

Plugins live in `Pengu Loader/plugins/ROSE-<Name>/index.js`. `ROSE-SkinMonitor` hosts the WebSocket connection to Rose and exposes it as `window.__roseBridge` once it knows the port. Wait for that object to appear, then use:

| Method | Use |
| --- | --- |
| `send(payload)` | Send a message to Rose |
| `subscribe(type, cb)` / `unsubscribe(type, cb)` | Receive Rose's messages of a type |
| `onReady(cb)` | Run once the bridge is connected |
| `onDisconnect(cb)` | Run when an open connection to Rose closes (not on each failed reconnect), so a plugin waiting for an answer can give up |

Messages from the plugins are routed in `pengu/communication/message_handler.py`.

## Translations

Rose's menus are translated in `Pengu Loader/plugins/ROSE-I18n/locales/`, one `<language>.json` per language, keyed by the English text. A missing text falls back to English. Both the plugins and the Python side (`utils/core/i18n.py`) read these files. To add a language, copy an existing file and translate the values.

## Party relay

The relay is a Cloudflare Worker in `relay-worker/` (TypeScript). The tests build the Worker and exercise WebSocket upgrades against a local Durable Object with SQLite storage.

```powershell
cd relay-worker
npm ci
npm run dev    # local relay on ws://127.0.0.1:8787
```

Relay deployments outside loopback use WSS. Protocol changes must ship together with a matching Rose release: the relay answers HTTP 426 to clients it no longer supports, and clients wait for the relay's protocol acknowledgement before exchanging party state. Existing invite tokens keep their room keys.

---

# Architecture

How Rose is put together.

## Overview

```mermaid
flowchart LR
    subgraph Client["League client"]
        Plugins["ROSE-* plugins<br/>(Pengu Loader)"]
    end

    subgraph Rose["Rose (Python tray app)"]
        Bridge["Plugin bridge<br/>pengu/"]
        ChampSelect["Champion select<br/>threads/ · lcu/"]
        Injection["Injection<br/>injection/"]
        Party["Party Mode<br/>party/"]
    end

    Plugins <-->|"WebSocket, localhost"| Bridge
    ChampSelect <-->|"LCU API"| Client
    Injection -->|"shadows before the game,<br/>restores paths once loaded"| Game["Game files<br/>(DATA/FINAL/*.wad.client)"]
    Party <-->|"WSS"| Relay["Party relay<br/>(Cloudflare Worker)"]
```

Rose has three parts:

| Part | Where | Role |
| --- | --- | --- |
| Python backend | repository root | The tray app: follows champion select, decides what to inject, writes the skin into shadow WAD copies |
| Client plugins | `Pengu Loader/plugins/` | Rose's menus inside the League client |
| Party relay | `relay-worker/` | Shares skin picks between friends |

## Python backend

`main.py` starts the **launcher** (`launcher/`), which runs before the app proper:

1. **Update check**: looks for a newer GitHub release, downloads its update package, and hands it to a Windows helper that stages it beside the installation (`<install>.update`) before switching. The notes of the running version's release are shown in Settings (**Patch notes**, `utils/core/release_notes.py`).
2. **Skin sync**: syncs the skin library from the [LeagueSkins](https://github.com/Alban1911/LeagueSkins) manifest, downloading only the files that differ.

The app (`main/`) then requires administrator rights, takes a single-instance lock, puts `DATA/FINAL` and the game files a killed or crashed Rose left patched back (after the game, if one runs), indexes the game's files for this game version, starts the tray icon, activates Pengu Loader, and starts its threads. It talks to:

- **the League client** through the LCU API: REST calls, and the client's WebSocket for events. Credentials come from the client's lockfile, or from `LeagueClientUx.exe`'s command line when a regional client leaves it empty (`lcu/core/lockfile.py`). Rose waits for the lockfile with a folder change notification instead of a timer.
- **the plugins** through a WebSocket server on localhost (`pengu/core/websocket_server.py`), plus an HTTP handler for skin previews and assets. Only loopback origins are accepted (`utils/core/security.py`).
- **the game's files**, which it runs from a shadow overlay around each game (below).
- **the party relay**, when Party Mode is on.

Rose's data lives in `%LOCALAPPDATA%\Rose` (`utils/core/paths.py`): the skin library (`skins/`), the custom mods (`mods/`), the injection's kept placements and applied patch (`wadalign/`), state, logs, and the last skin and mods used. The shadow copies of patched game WADs live in `<League>\.rose_shadow` (`injection/wadalign/shadow.py`), on the game's volume.

## Client plugins

Rose activates [Pengu Loader](https://github.com/PenguLoader/PenguLoader) at startup, which loads `core.dll` into the League client and runs the plugins. If the client is already open, Rose restarts it so the plugins load (during champion select, it waits for the lobby or the end of the game). `utils/integration/startup_verifier.py` checks, read-only, that they did.

Pengu Loader is vendored in `vendor/PenguLoader-1.1.6/` and built with Rose.

| Plugin | Role |
| --- | --- |
| `ROSE-SkinMonitor` | Reports the hovered skin to Rose, and hosts the bridge the other plugins use (`window.__roseBridge`) |
| `ROSE-UI` | Unlocks locked skins in champion select so they can be hovered |
| `ROSE-ChromaWheel` | Chroma picker for any skin |
| `ROSE-FormsWheel` | Form picker (Elementalist Lux, Sahn-Uzal Mordekaiser, Spirit Blossom Morgana, Radiant Sett) |
| `ROSE-CustomSkinSelector` | Lists the custom skin mods made for the hovered skin |
| `ROSE-CustomWheel` | Custom skins, maps, fonts, announcers and other mods, picked in champion select until the injection threshold |
| `ROSE-RandomSkin` | Random skin pick |
| `ROSE-HistoricMode` | The last skin used on each champion |
| `ROSE-PartyMode` | Party Mode panel in the lobby and champion select |
| `ROSE-SettingsPanel` | Rose's settings: the injection threshold, Manage custom mods (adding, deleting and refreshing mods), Patch notes and the Troubleshooting panel |
| `ROSE-I18n` | Translations, in `locales/<language>.json` |
| `ROSE-Jade` | Client customization (borders, banners, icons, titles). Shipped disabled (`index.js_`) |

The Python `ui/` package is headless: it keeps chroma, random and historic state for these plugins.

## Injection

Rose applies a skin or a mod without modifying the game's own archives. Just before the game starts, it writes the patch into shadow copies of the WADs in `DATA/FINAL` that it changes, and points `DATA/FINAL` at a hard-linked shadow tree through a directory junction (`shadow.py`). Once the game has loaded its assets, it removes the junction and puts the game's own `DATA/FINAL` folder back at its path, so Riot Vanguard's in-match file check sees the game's own WADs; the game's already-open handles keep reading the shadow copies. The patch is taken back out of the shadow copies when the game closes. Nothing runs inside the game, and nothing else needs to be installed.

**The patch.** `injection/wadalign/` turns packages into one patch of the game's WADs (`build.py`). A package is one of Rose's skins (a `.fantome` whose champion WAD holds the skin as skin 0) or a custom mod of any kind (`.fantome`, `.zip`, `.modpkg`): a skin, a map, a font, an announcer, interface, effects, sounds (`mods.py` holds their rules). Nothing in an archive's table of contents changes: each changed slot gets new bytes with the slot's exact compressed size, uncompressed size and XXH3_64 checksum, so every archive's header and table of contents stay byte for byte the game's. A file that does not fit its own slot goes into a slot the game leaves unused (in `Global.wad.client`, among the champion's other skins, or lent by another archive the game has open), and the BINs that name it are re-pointed; a texture the game would not take in place is converted (`textures.py`). Several packages share one patch. A part that fits nowhere is left out, and the user is told when the mod is added.

**Kept placements.** Placing a package takes seconds: hundreds of files to fit and BINs to re-point. `plans.py` keeps the result in `%LOCALAPPDATA%\Rose\wadalign\plans` (2 GiB at most, the oldest go first): the bytes the package writes and the slots it takes. A build reuses any kept placement whose slots are free, which takes about a tenth of a second. A package keeps several placements, its own and those made around other packages, so selecting or deselecting a mod places nothing again. A placement stays valid for the game version it was made on, while every slot it writes is the slot it was made on: a small patch of the game that leaves those slots alone changes nothing, and a slot it only moved is found again. A mod without a valid placement **needs a refresh**: it cannot be selected until the user refreshes it (Settings, **Manage custom mods**). Rose places nothing at startup.

**Writing and restoring.** `patch.py` writes the patch into shadow copies, never into the game's own files, when `shadow.py` is enabled. The copies of the WADs a patch changes live in `<League>\.rose_shadow\copies`, on the game's volume so the shadow tree can hard-link them (and link the unmodified WADs to the game's own files). They are kept between games and reused while they still match the game's WAD (size, header and table of contents, and the slots' original digests); the oldest are removed once they exceed 6 GiB. Before the first byte of a slot changes, the original bytes of every slot it touches are on disk in `%LOCALAPPDATA%\Rose\wadalign` (`originals.pack`, filled while the patch is built ahead, and `applied.bin`), and `applied.json` records the patch, including each shadow copy: its presence marks a patch as applied. Nothing is written unless every slot still holds the game's own bytes and the game's WAD is still the version the patch was built for. Since a slot keeps its checksum, the original bytes always fit back. A WAD that a game update or a repair replaced has its copy made again, or is skipped on restore: there is nothing of Rose's left in the game's own file.

**When.** `injection/core/backend.py` drives it:

- When a mod is added or refreshed, it is placed and the placement kept; a champion's mod is also placed around the mods selected for every game (map, font, announcer...).
- In champion select, each time the selection changes, the patch is built ahead in the background, and the WADs it changes are copied to the shadow cache in the background. Nothing is written to the game's files. Before a build that has to place a package anew, two smaller patches are made ready from kept placements: the skin alone, and the skin with every other mod that fits beside it.
- At the injection threshold, it restores anything left from an earlier game, writes the patch built ahead into its shadow copies and points `DATA/FINAL` at the shadow tree through a directory junction, in about a tenth of a second once the copies are ready. When the selection changed too late to be built, it writes what is ready (the skin first) rather than start a build that would end after the game started. Nothing is applied once the game runs.
- Once the game has loaded its skin and mods (on `InProgress`, after a delay for the loading screen), it removes the junction and puts the game's own `DATA/FINAL` folder back while the game still runs, retrying if the path cannot be put back yet, so Riot Vanguard's in-match file check sees the game's own files. The game's open handles keep reading the shadow copies.
- When the game process exits, whatever ends it (its end, a crash, Alt+F4), it takes the patch back out of the shadow copies and removes the shadow tree. It waits for the process with an OS wait, not polling.
- When Rose quits while the game runs, it puts the game's own `DATA/FINAL` folder back at once; the patch is taken out of the shadow copies when the game exits or at the next start. At startup, a Rose that was killed or crashed puts `DATA/FINAL` back first if it was left pointing at the shadow tree, then restores any patch still in the shadow copies (after the game, if one runs) before anything else touches the game.

One lock serializes everything that writes the game's files, the shadow copies or the `DATA/FINAL` junction. When a restore can't be done (the saved record is lost, or a game file still holds a patch from an earlier Rose), Troubleshooting asks the user to repair the game from the Riot Client.

Friends' skins in Party Mode are part of the same patch: the selection built ahead holds them after our own, and is built again when a friend changes skin.

## A game, step by step

1. **Champion select.** `threads/` follows the gameflow phase and the client's events. `ROSE-SkinMonitor` reports the hovered skin name, and `pengu/processing/` maps it to a skin ID. Chroma, form, custom mod and party selections arrive through the same bridge. The custom mods selected in the last game are selected again.
2. **Owned skins are skipped.** If the client lets you select the skin, Rose doesn't inject anything for it.
3. **Building ahead.** From the start of champion select, the backend builds the patch of the selected mods in the background. Once the champion is locked, `injection/core/` resolves the chosen skin from the library and the patch is built with it, again each time the selection changes.
4. **Injection threshold.** `threads/utilities/loadout_ticker.py` follows the loadout countdown. At the threshold (0.5 seconds before the end by default, 0.35 to 2 in Settings), `threads/handlers/injection_trigger.py` forces the base skin through the LCU and takes the selection, and the backend writes the patch into the shadow copies and points `DATA/FINAL` at the shadow tree before the client starts the game. The plugins are told: the Custom mods button and the open wheel are greyed out, and later changes are ignored.
5. **The game** loads the skin and the mods from its WADs through the shadow tree: nothing runs inside it.
6. **Once loaded.** Rose removes the junction and puts the game's own `DATA/FINAL` folder back while the game runs, before the anti-cheat's in-match file check. The game's open handles keep reading the shadow copies; if the path cannot be put back yet Rose keeps retrying, with the game's exit as the last fallback.
7. **After the game.** Rose takes the patch back out of the shadow copies and removes the shadow tree the moment the game process exits. If Rose was closed meanwhile, it does so at its next start.

## Party Mode

Friends share a room on the party relay (`relay-worker/`), a Cloudflare Worker with one Durable Object per room and up to 10 members. Each member broadcasts their skin selection, and Rose injects friends' skins alongside yours (in the same patch, see [Injection](#injection)). Custom mods are matched by content hash (`party/discovery/custom_mods.py`): mod files never leave the PC, and a friend's mod is only used when you have your own copy.

- **Protocol.** The relay refuses Rose versions older than 1.4.4 with HTTP 426, and clients require a protocol v2 acknowledgement before exchanging party state.
- **Identity.** An invite token carries the room key, which grants access to join. Each installation also joins with a credential derived from its private `party_identity_keys.json`: while a member is connected, only the same installation can take over that summoner ID. The relay stores no bindings, so once a member leaves, any installation can use their ID again (a reinstall or another PC is never locked out).
- **Blocked networks.** Some networks block only some of the relay's addresses (Spanish ISPs drop Cloudflare IP ranges during LaLiga matches). Rose tries the address that worked last, then the system resolver's, then DNS-over-HTTPS answers, keeping the hostname for TLS (`party/network/relay_addresses.py`).
- **Relay URL.** Read from the gitignored `party/network/relay_config.py`, or the `ROSE_RELAY_URL` environment variable.

The STUN and UDP modules in `party/network/` are left from an earlier peer-to-peer design and are no longer used.

## Code map

| Path | Content |
| --- | --- |
| `main.py`, `main/` | Entry point, startup, single-instance lock, main loop, shutdown |
| `config.py` | Constants and defaults |
| `launcher/` | Startup sequences (update, skin sync) and the auto-updater |
| `lcu/` | League Client API: lockfile, connection, skin scraping, game mode, Swiftplay |
| `threads/` | Phase, champion, lobby and countdown threads, the injection trigger, and the restore when a game is left |
| `pengu/` | WebSocket and HTTP server for the plugins, message routing, skin name mapping |
| `injection/core/` | Injection manager, injector, and the backend that builds the patch ahead, writes it into the shadow copies at the threshold, puts `DATA/FINAL` back and restores the copies |
| `injection/wadalign/` | Builds a patch of the game's WADs from skins and mods (`build.py`, `mods.py`), keeps each package's placement (`plans.py`), writes the patch into shadow copies and takes it back out (`patch.py`, `shadow.py`) |
| `injection/mods/` | Custom mod storage, manifests, `.fantome` packing |
| `injection/game/` | Game process detection, and when a game is over |
| `party/` | Party Mode: relay client, tokens, lobby matching, skin collection |
| `ui/` | Headless chroma, random and historic state for the plugins |
| `state/` | Shared state and the tray status |
| `utils/` | Logging, paths, downloads, tray, Pengu Loader integration, diagnostics, Win32 helpers |
| `analytics/` | Installation ID and analytics pings |
| `Pengu Loader/` | Loader runtime files and the `ROSE-*` plugins |
| `relay-worker/` | Party relay (TypeScript, Cloudflare Workers) |
| `vendor/PenguLoader-1.1.6/` | Vendored Pengu Loader source |
| `assets/` | Icons, fonts, form button art, the diagnostics collector |
| `scripts/` | Build scripts and manual PowerShell checks |
| `installer.iss`, `Rose.spec` | Inno Setup installer and PyInstaller spec |
| `test/`, `*/tests/` | Cross-package and JS tests, and each package's unit tests |

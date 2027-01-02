<div align="center">

# Rose

<img src="./assets/icon.png" alt="Rose" width="112" height="112">

**Every League of Legends skin, right from champion select.**

[![Installer](https://img.shields.io/badge/Installer-Windows-32A832)](https://github.com/Alban1911/Rose/releases/latest) [![Downloads](https://img.shields.io/github/downloads/Alban1911/Rose/total?color=32A832&label=Downloads&cacheSeconds=86400)](https://github.com/Alban1911/Rose/releases/latest) [![Discord](https://img.shields.io/discord/1490473857075642621?color=32A832&logo=discord&logoColor=white&label=Discord)](https://discord.com/invite/roseskins) [![Ko-Fi](https://img.shields.io/badge/KoFi-Donate-C03030?logo=ko-fi&logoColor=white)](https://ko-fi.com/roseapp) [![License](https://img.shields.io/badge/License-MIT-C03030)](LICENSE)

</div>

> [!CAUTION]
> `roseskin.xyz` has nothing to do with Rose, and **its download contains malware**. If you installed anything from it, reinstall Windows. Rose is only distributed through [GitHub Releases](https://github.com/Alban1911/Rose/releases/latest).

Rose is a free, open-source skin changer. It sits in the system tray, adds its menus to the League client, and applies the skin you hover in champion select when the game loads. Only you see the skin (and your friends, with Party Mode), and gameplay doesn't change: Rose gives **no competitive advantage**.

## Features

- **Every skin, chroma and form**, picked straight from champion select
- **Custom mods**: skins, maps, fonts, announcers, interface, effects and more (`.fantome`, `.zip`, `.modpkg`)
- **Party Mode**: friends running Rose see each other's skins in game
- **Random and Historic** skin picks
- **22 languages**, following your League client
- **Free**: if you paid for Rose, you got scammed 💀

## Install

1. Download and run the [**latest Rose installer**](https://github.com/Alban1911/Rose/releases/latest).
2. Start Rose, then hover a skin in champion select.

Nothing else to install.

Rose needs Windows 10 or 11 and updates itself.

## FAQ

<details>
<summary><b>How does it work?</b></summary>

<br>

Rose loads its plugins into the League client with [Pengu Loader](https://github.com/PenguLoader/PenguLoader). While you choose in champion select, it prepares your selection in the background. Just before the countdown ends, it takes the skin you hover and your custom mods and prepares them in shadow copies of the few game archives they change, which takes about a tenth of a second; the game's own archives are never modified. Once the game has loaded them, Rose puts the game's real archives back at their path while the game runs, so Riot Vanguard's in-match file check sees the untouched game files (and at its next start if Rose was closed meanwhile). Nothing runs inside the game, and nothing else needs to be installed.

The moment it takes your selection is the **Injection Threshold** (0.5 seconds before the end by default, 0.35 to 2 in Settings). From then on the **Custom mods** button is greyed out and a change is ignored. See [Architecture](CONTRIBUTING.md#architecture) for the full picture.

</details>

<details>
<summary><b>A mod I picked is missing in my game</b></summary>

<br>

Rose needs a moment to fit a mod next to the others, a few seconds the first time a skin meets a new set of mods. If you select or deselect mods in the last moments of champion select, a mod can be left out of that game (the skin goes first). Make your choices a few seconds before the end. If it keeps happening on a slower PC, raise the **Injection Threshold**.

When you add a mod, Rose also tells you if a part of it cannot be applied to this game version.

</details>

<details>
<summary><b>Rose says some mods need a refresh</b></summary>

<br>

A custom mod is fitted to the game's files once, when you add it. After a new game version, or when an update changed a file the mod uses, it has to be fitted again before it can be selected. Open **Manage custom mods** in Rose's settings, then **Mods to refresh**, and click **Refresh all**. It takes a few seconds per mod and can be stopped at any time.

</details>

<details>
<summary><b>Rose doesn't show up in the client, or skins don't load</b></summary>

<br>

Open the **Troubleshooting** panel in Rose's settings, or right-click the tray icon and choose **Diagnose Rose startup**. See [docs/troubleshooting.md](docs/troubleshooting.md) for the diagnostic report and for recovering an interrupted update, and ask on [Discord](https://discord.com/invite/roseskins) if you're stuck.

</details>

<details>
<summary><b>Does Rose collect data?</b></summary>

<br>

Only a random installation ID and the app version, sent to `analytics.rosekeys.site` at startup, every 15 minutes while Rose runs, and when it closes. The ID is not tied to your hardware or account. Builds from source can turn it off with `ANALYTICS_ENABLED = False` in `config.py`.

</details>

## Contributing

Bug reports, translations and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) covers how to contribute, then [how Rose works](CONTRIBUTING.md#architecture).

## Credits

[Pengu Loader](https://github.com/PenguLoader/PenguLoader) (vendored and built with Rose, see its [license](https://github.com/PenguLoader/PenguLoader/blob/main/LICENSE)) · [CommunityDragon](https://github.com/CommunityDragon/Data)

## Legal

Rose is not endorsed by or affiliated with Riot Games. Riot Games and all related properties are trademarks or registered trademarks of Riot Games, Inc. Riot Games does not allow custom skins that reproduce its real skins, which is what Rose does. Use Rose at your own risk: its developers are not responsible for any consequence, including account suspensions or bans.

<div align="center">
<br>

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/roseapp)

**Rose** · *League, unlocked.*

</div>

<div align="center">

<img src="docs/images/logo.png" alt="Noxa logo" width="112">

# Noxa

**Your own streaming service for the movies, shows, anime, photos and audiobooks you already have.**

<sub>Formerly known as Nexis.</sub>

[![Latest release](https://img.shields.io/github/v/release/xenix13/Noxa?label=release&color=ffa43a)](https://github.com/xenix13/Noxa/releases/latest)
[![Tests](https://img.shields.io/github/actions/workflow/status/xenix13/Noxa/tests.yml?branch=main&label=tests)](https://github.com/xenix13/Noxa/actions/workflows/tests.yml)
[![Docker image](https://img.shields.io/badge/docker-ghcr.io%2Fxenix13%2Fnoxa-2496ed?logo=docker&logoColor=white)](https://github.com/xenix13/Noxa/pkgs/container/noxa)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![Python](https://img.shields.io/badge/python-3.9%2B%20·%20no%20dependencies-3776ab?logo=python&logoColor=white)
![Platforms](https://img.shields.io/badge/apps-web%20·%20Windows%20·%20macOS%20·%20Linux%20·%20Android%20·%20Android%20TV-555)

**[Try the live demo](https://xenix13.github.io/Noxa/)** · [Install](docs/installation.md) · [Getting started](docs/getting-started.md) · [Features](#features) · [Documentation](#documentation) · [Releases](https://github.com/xenix13/Noxa/releases)

<img src="docs/images/demo.webp" alt="A short tour of Noxa: home screen, movie library, movie page, player, TV show and photo albums" width="100%">

<sub>The <a href="https://xenix13.github.io/Noxa/">live demo</a> runs the real interface in your browser, on a few free films: nothing to install, nothing saved.</sub>

</div>

## What is Noxa?

Noxa is a **self-hosted media server**. You point it at the folders where your videos live (a NAS, a USB disk, a share on your network), and it turns them into a polished streaming app: posters and summaries, "continue watching", one profile per person, subtitles in your language, and playback on the browser, your TV, your phone or your computer, at home or away.

Everything runs on **your** machine. There is no Noxa account to create, no subscription, no telemetry and no cloud service in the middle: your library, your viewing history and your users stay on your server.

### Why another media server?

Noxa was built for a very ordinary home setup: a small Proxmox box or an old PC, **no graphics card**, the media on a NAS, a few people watching on very different devices. It focuses on what makes that setup pleasant:

- **It avoids converting video whenever it can.** The player tells the server exactly which formats the device can decode, and Noxa picks the cheapest way to play: the original file as is, a light "remux" that only converts the audio track, or a full conversion only when there is no other choice. A small CPU can serve a whole family.
- **It installs in one command and needs nothing else.** The server is written in Python with the standard library only, plus ffmpeg. There is no database server, no Node.js, no runtime to keep up to date. One-line installers exist for Proxmox LXC, Debian/Ubuntu, `.deb` and Docker.
- **It treats your files as read-only.** Noxa never renames, moves or writes into your media folders. Subtitles it downloads, posters it fetches and everything it computes live in its own data folder.
- **It grows with you.** Two homes, two servers? [Link them](docs/linked-servers.md) and they share accounts and libraries. Disks full? Move what nobody watches to [cold storage](docs/cold-storage.md) (a NAS, an S3 bucket, a friend's server) without it disappearing from the app.

## Features

<table>
<tr>
<td width="50%"><img src="docs/images/movie.jpg" alt="Movie page"></td>
<td width="50%"><img src="docs/images/player.jpg" alt="Video player"></td>
</tr>
<tr>
<td><b>A real catalogue.</b> Posters, backdrops, summaries, cast, collections and episode titles from TMDB or your own <code>.nfo</code> files. Watchlist, ratings, playlists, extras and trailers.</td>
<td><b>A player that just works.</b> Audio and subtitle choice, chapters, "Skip intro" and "Skip recap", next episode, automatic quality based on the connection, ASS and PGS subtitles rendered in the browser.</td>
</tr>
<tr>
<td><img src="docs/images/show.jpg" alt="Show page"></td>
<td><img src="docs/images/mobile.jpg" alt="Noxa on a phone"></td>
</tr>
<tr>
<td><b>Made for shows and anime.</b> Scene-style names, absolute numbering, specials, season packs. Intros and credits are found from chapter names or by comparing the audio of the episodes.</td>
<td><b>On every screen.</b> Installable web app, native apps for Windows, macOS, Linux, Android and Android TV, offline downloads, push notifications, Chromecast and AirPlay.</td>
</tr>
</table>

| | |
|---|---|
| **Libraries** | Movies, shows, anime, photos and audiobooks. Any number of libraries, each with several folders. New files are picked up within a minute (or instantly from Radarr / Sonarr). `.strm` files supported. |
| **People** | Accounts and profiles ("Who's watching?"), PIN codes, two-factor authentication, age ratings, screen time and bedtime for kids, a simplified kids interface, per-account stream limits. |
| **Playback** | Direct play, remux or transcode chosen per device, hardware transcoding (NVIDIA NVENC, Intel / AMD VAAPI), HDR to SDR tone mapping, 5.1 to stereo downmix with a "night" mode, automatic quality. |
| **Subtitles** | Embedded and external SRT, ASS/SSA, WebVTT, PGS and VobSub. Missing subtitles downloaded from OpenSubtitles (no Bazarr needed) or generated from the audio with Whisper. |
| **Together** | Watch together: synchronized playback for a group, each person on their own device and stream. Use your phone as a remote for another screen. |
| **Discover** | Streaming catalogues and trends (via TMDB) cross-checked with your server, and a **Request** button wired to Seerr. Trakt sync and Letterboxd import / export. |
| **More than video** | Photo library with albums, timeline, map and shared albums; audiobooks with a persistent audio player; live TV from M3U / XMLTV; a DLNA server for TVs and consoles. |
| **Linked servers** | Pair several Noxa servers over their own encrypted link: shared accounts, merged libraries, the best copy of a title chosen automatically, administration of every server from one. |
| **Cold storage** | Archive titles to a disk, NAS, SFTP, WebDAV, S3 or rclone storage, optionally re-encoded to HEVC, and free up the library disk automatically. Titles keep playing from the copy. |
| **Make it yours** | Six interface layouts, themes, a community theme store, accent colours, home rows, wallpapers, per-device settings. Interface in English and French. |
| **Admin** | One settings area with search, scheduled tasks, statistics, alerts pushed to admins, automatic backups (local, linked servers, S3, Google Drive, OneDrive, encrypted), updates from the interface. |

<div align="center">
<img src="docs/images/home-neon-sidebar.jpg" alt="Noxa with the Neon city theme and the sidebar layout" width="49%">
<img src="docs/images/settings-cold.jpg" alt="Cold storage settings" width="49%">
</div>

## Quick start

Noxa runs on any 64-bit Linux machine, VM or container with **Ubuntu 22.04 / 24.04** or **Debian 12 / 13** (amd64 or arm64). 2 CPU cores and 1 GB of RAM are enough when nothing needs converting.

**Proxmox (creates a ready-to-use LXC container)**, on the Proxmox host:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/xenix13/Noxa/main/deploy/proxmox-lxc.sh)"
```

**Debian / Ubuntu (VM, LXC or bare metal)**, as root:

```bash
curl -fsSL https://raw.githubusercontent.com/xenix13/Noxa/main/deploy/install.sh | bash
```

**Docker**:

```bash
curl -fsSLO https://raw.githubusercontent.com/xenix13/Noxa/main/docker-compose.yml
mkdir -p data && chown 1000:1000 data
docker compose up -d && docker compose logs noxa   # shows the setup code
```

Then open `http://<server-ip>:8420`, enter the **setup code** printed by the installer and create the administrator account. The [getting started guide](docs/getting-started.md) walks you through adding your first library. A `.deb` package is also attached to every [release](https://github.com/xenix13/Noxa/releases/latest); all the options are in the [installation guide](docs/installation.md).

## Apps

| Device | App | How to install |
|---|---|---|
| Any browser | Web app | Open the server address; **Install app** from the profile menu (HTTPS required) |
| Windows 10 / 11 | `Noxa-Setup.exe` | Profile menu → **Install app**, or the **Apps** page of your server |
| macOS 12+ (Intel and Apple silicon) | `Noxa.dmg` | Same |
| Linux | `Noxa.AppImage` or `.deb` | Same |
| Android phones and tablets | `noxa-android.apk` | Same |
| Android TV, Google TV, Shield | `noxa-tv.apk` | With the *Downloader* app, type `<your-server>/tv` |
| iPhone and iPad | Web app | Safari → Share → **Add to Home Screen** |

Apps are served by your own server and keep themselves up to date. Details in [Apps and offline viewing](docs/apps.md).

### Community apps

These apps are made by the community, not by the Noxa project. They are not reviewed or supported here: for help, contact their authors. Building your own? Open a [discussion](https://github.com/xenix13/Noxa/discussions) so it can be listed.

| App | Device | Made by | What it does | Support |
|---|---|---|---|---|
| [Noxa Player](https://apps.apple.com/us/app/noxa-player/id6837519034) | iPhone | Taylor Emery | Browse your movies and shows, or flip through channels built from your library with *Retro TV* | [Discussion](https://github.com/xenix13/Noxa/discussions/15) |

## Benchmark

Noxa, Jellyfin and Plex were measured on the same machine, each one limited to 2 CPU cores and 4 GB, with the same test library. These are the [first results](docs/benchmarks/2026-11-24.md) (Noxa 4.1.4, Jellyfin 10.10.7, Plex 1.43.5):

| | Noxa | Jellyfin | Plex |
|---|---|---|---|
| Memory, idle | **53 MB** | 189 MB | 249 MB |
| Memory, 3 direct streams | **69 MB** | 225 MB | 268 MB |
| Memory, 1 conversion | **261 MB** | 435 MB | 467 MB |
| Library page (median) | **5 ms** | 11 ms | 18 ms |
| Software conversion, HEVC 10-bit 1080p → 720p | 1.10× real time | **1.46×** | 1.42× |

Noxa uses much less memory and answers faster, but **its video conversion is slower**. That's what this benchmark revealed, and it is now on the roadmap. The full table, the known causes and the limits of the test are in the [results page](docs/benchmarks/2026-11-24.md).

The benchmark is public, so anyone can run it on their own hardware. On a Proxmox VE host it creates its own VM, and on any Debian or Ubuntu machine it's one command. See [tools/benchmark](tools/benchmark/README.md). Results from other machines are welcome in the [Discussions](https://github.com/xenix13/Noxa/discussions).

## Documentation

| Guide | What's inside |
|---|---|
| [Installation](docs/installation.md) | Proxmox LXC, install script, `.deb`, Docker, NAS shares, graphics cards, HTTPS, updates |
| [Getting started](docs/getting-started.md) | First launch, metadata, libraries, file naming, users and profiles |
| [Playback, transcoding and subtitles](docs/playback.md) | How Noxa chooses how to play, quality, HDR, audio, subtitles, intros, casting, watch together |
| [Apps and offline viewing](docs/apps.md) | Web app, desktop and Android apps, Android TV, downloads, notifications, remote control |
| [Linked servers](docs/linked-servers.md) | Pairing servers, shared accounts and libraries, network setup |
| [Cold storage](docs/cold-storage.md) | Archiving, compression, freeing up space with Radarr / Sonarr |
| [Photos, audiobooks, live TV and DLNA](docs/more-libraries.md) | The libraries that are not movies or shows |
| [Personalization and discovery](docs/personalization.md) | Layouts, themes and the theme store, home screen, lists, Discover, Seerr, Trakt |
| [Administration](docs/administration.md) | Settings, scheduled tasks, statistics, alerts, backups, 2FA, security |
| [Troubleshooting](docs/troubleshooting.md) | Common problems and where to look |
| [Building for Noxa](docs/api.md) | The public API: keys, stable addresses, OpenAPI contract, dashboard widget |
| [Development](docs/development.md) | Running from source, tests, code layout, translations, contributing |

## Project status

Noxa **4.0** is the first stable release. Servers update themselves from the interface, and a *Test* update channel lets you try new features before they reach *Stable*. See the [changelog](https://github.com/xenix13/Noxa/releases).

Version numbers:

- **x.0** (5.0, 6.0…): major releases, with the big changes.
- **x.5** (4.5, 5.5…): minor updates that bring new features.
- **Other numbers** (4.1 to 4.4, and 4.1.2, 4.1.3…): fixes only, with no new features.

## Contributing

Bug reports, ideas, translations and themes are very welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) first; security issues go through [SECURITY.md](SECURITY.md), not public issues.

## Credits

Noxa builds on [ffmpeg](https://ffmpeg.org), [hls.js](https://github.com/video-dev/hls.js), [JASSUB](https://github.com/ThaUnknown/jassub) / libass, [libpgs](https://github.com/Arcus92/libpgs-js), the Inter, Outfit and Liberation Sans fonts, AndroidX Media3 and Electron. Their licences are in [`static/vendor`](static/vendor) and [`static/fonts`](static/fonts).

This product uses the TMDB API but is not endorsed or certified by [TMDB](https://www.themoviedb.org). Map tiles © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors.

Most demo titles in the screenshots are fictional; their posters and videos were generated for this documentation ([`tools/screenshots`](tools/screenshots)). The player shows *Tears of Steel*, © Blender Foundation, [www.blender.org](https://www.blender.org) (CC BY 3.0), and the photo library shows photos released under CC0 by their authors (mostly Wilfredor) on [Wikimedia Commons](https://commons.wikimedia.org).

## License

Noxa is released under the [MIT License](LICENSE). Bundled third-party components keep their own licences (see [Credits](#credits)).

# Media server benchmark

Results so far: [24 November 2026](../../docs/benchmarks/2026-11-24.md). Please share yours in the [Discussions](https://github.com/xenix13/Noxa/discussions), with `summary.md` and `results.json`.

Compares Noxa, Jellyfin and Plex on the same machine, with the same test library and the same limits. The whole run is automatic: it installs what is missing, builds the test library, starts each server in turn, sets it up through its own API, measures it, and removes it.

## Run it on Proxmox VE (simplest)

On the Proxmox host, as root, create a ready-to-use VM. It's a Debian 12 VM with 6 cores, 12 GB and 64 GB (enough for the long benchmark too), and the script installs Docker, the three servers and the test library in it, which takes 15 to 25 minutes:

```bash
curl -fsSL https://raw.githubusercontent.com/xenix13/Noxa/main/tools/benchmark/proxmox-vm.sh -o noxa-bench-vm.sh
bash noxa-bench-vm.sh
```

Then run the benchmark. It takes about an hour, keeps going if the window is closed, and copies the results back to `/root/noxa-bench/results/` on the host:

```bash
bash noxa-bench-vm.sh run      # or "quick" for a 10-minute check
bash noxa-bench-vm.sh delete   # afterwards: removes the VM
```

The VM gets its address from DHCP on `vmbr0`. `VMID`, `STORAGE`, `BRIDGE`, `CORES`, `MEMORY` and `DISK` can be set in front of the command, for example `BRIDGE=vmbr1 bash noxa-bench-vm.sh`. If no storage accepts cloud-init *snippets* yet, the script allows them on `local`.

## Run it on any Debian or Ubuntu machine

On a **fresh Debian 12 or Ubuntu 24.04 VM**, as root:

```bash
curl -fsSL https://raw.githubusercontent.com/xenix13/Noxa/main/tools/benchmark/run.sh | bash
```

The run takes about an hour. At the end it prints a summary and tells you where the files are (`/opt/noxa-bench/results/<date>/`).

To check that everything works first (about 10 minutes, the numbers mean nothing):

```bash
curl -fsSL https://raw.githubusercontent.com/xenix13/Noxa/main/tools/benchmark/run.sh | bash -s -- --quick
```

**The VM:**
- 4 cores or more: each server gets 2, the rest is for the test itself.
- 8 GB of RAM and 20 GB of disk.
- Nothing else running on ports 8420, 8096 and 32400.
- A VM rather than an LXC container, because Docker inside LXC needs extra settings.

Afterwards, `rm -rf /opt/noxa-bench && docker image prune -a` frees the space.

## Long benchmark on your own library (about a week)

The short run uses a generated library. The long one uses your real files, gives each server about two days, and
adds load tests and an endurance test. On Proxmox, with the VM above, the movies and shows are read from SMB shares
of your NAS, mounted read-only in the VM:

```bash
bash noxa-bench-vm.sh soak //192.168.1.10/Movies //192.168.1.10/Shows   # asks for the NAS login
bash noxa-bench-vm.sh status    # current server and step, last log lines
bash noxa-bench-vm.sh results   # copies the results so far to /root/noxa-bench/results/ on the host
bash noxa-bench-vm.sh stop      # stops it (the results so far stay)
```

Shares after the movies one all go in the show library, as one library with several folders on every server:
for anime in its own share, `bash noxa-bench-vm.sh soak //NAS/Movies //NAS/Shows //NAS/Anime`. The NAS login is kept
only in the VM, in a file only root can read. `HOURS=24 bash noxa-bench-vm.sh soak ...`
gives each server 24 hours instead of 48. On another machine, mount the library yourself and run
`curl -fsSL .../run.sh | bash -s -- soak --movies /path/movies --shows /path/shows [/path/anime]` (30 GB free needed).
`--quick` checks the whole chain in about 45 minutes per server.
`--servers jellyfin` runs only some servers; add `--add-to latest` to put them in the latest run's results (one
summary for all), e.g. to complete a run where one server failed:
`bash noxa-bench-vm.sh soak //NAS/Movies //NAS/Shows //NAS/Anime --servers jellyfin --add-to latest`.

Each server in turn, alone, limited to **4 CPUs and 8 GB** (`--cpus`, `--memory`), software conversion only, with
the system cache emptied before it starts:

| Step | Measure |
|---|---|
| Scan | Time until the movie and episode counts stop changing (at most 12 h); CPU and memory |
| Background work | Time until the CPU averages under 5 % over 60 s (at most 3 h) |
| Idle | CPU and memory over 1 hour |
| Response times | 300 requests each, one at a time: library page, movie details, search (median, p95, p99) |
| Browsing under load | 1, 5, 10, 25 and 50 users browsing without pause for 3 minutes: requests/s, p95, errors |
| Direct play under load | 1, 3, 5, 10 and 20 players reading different files at 20 Mbit/s: how many keep up, first byte, CPU |
| Conversion, one at a time | 5 files of 1080p or more (HEVC first) to H.264 720p: time to the first segment at the start and after a seek to 40 %, speed |
| Conversion under load | 1, 2, 3, 4 and 6 conversions at once: slowest speed, how many hold real time |
| Endurance | The rest of the two days in one-hour cycles: 45 minutes with 2 players, 1 conversion and 1 user browsing, then 15 quiet minutes; a probe request every 5 minutes. Errors, latency drift, memory trend (MB/day), restarts, out-of-memory kills |

The movies used for playback are a random sample of 60 movies (same seed, same files for every server), chosen with
ffprobe: MKV/MP4 with H.264 or HEVC for direct play, 1080p or more for conversion, all longer than 10 minutes.
Noxa's limits on simultaneous playbacks and conversions (6 and 2 by default) are raised to their maximum, since
Jellyfin and Plex have none.

**What the results contain:** counts, total size, and the codecs and resolutions of the sample. No title, file name
or path is written to `summary.md` or `results.json`. The raw samples are in `samples-<server>.csv`.

## What is measured (short run)

Each server runs alone, in a container limited with `--cpus` and `--memory` (2 CPUs and 4 GB by default), with the library mounted read-only.

| Step | Measure |
|---|---|
| Image | Size of the Docker image |
| Start and setup | Time until the server answers and is set up |
| Scan | Time until every title is listed; CPU and memory peak |
| Background work | Time until the CPU averages under 5 % over 60 s after the scan (at most 15 minutes) |
| Idle | Average CPU and memory over 5 minutes |
| Response times | Median and 95th percentile of 50 requests: a library page of 60 movies, one movie's details |
| Direct play | 3 clients reading 3 different 8 Mbit/s files at playback speed for 90 s: CPU and memory |
| Conversion | One HEVC 10-bit 1080p file converted to H.264 720p in software: speed (× real time), CPU and memory |

CPU and memory come from the Docker stats API once a second. CPU is in % of one core, so 200 % means two cores fully used. Memory excludes the page cache, like `docker stats`.

## How each server is set up

The goal is the defaults, with the same choices for everyone where they differ:

- **Online metadata off** everywhere. Plex uses its *Personal Media* agent, Jellyfin has no metadata or image fetchers, and Noxa has no TMDB key. Otherwise the scan would mostly measure the speed of the internet databases.
- **Preview thumbnails off** everywhere:
  - Noxa: the *trickplay* setting is off.
  - Jellyfin: trickplay and chapter images are off (its default).
  - Plex: "generate video preview thumbnails" is set to never (its default only runs at night).
  - Plex's intro, credits and loudness analysis are also set to never.
- **Everything else** is each server's default.
- **Accounts:** Plex is not claimed, so it needs no account; its API is reached from the same machine. Jellyfin and Noxa get a `bench` admin account.

The test library is generated with ffmpeg (a test pattern, not real films):
- **30 movies**, cycling three sources of 90 s:
  - 1080p H.264 8 Mbit/s with AAC;
  - 1080p HEVC 10-bit with AC3 5.1;
  - 720p H.264 with two audio tracks and subtitles.
- **3 shows** of 2 seasons × 8 episodes, 30 s each.

Files are real copies: Plex counts hard links to one file as a single title.

## Limits

- **Generated video is not real content.** CPU numbers for conversion depend on the content, so compare servers with each other, not with other benchmarks.
- **Plex's conversion** is driven through its web transcoder API with a generic client profile. A real Plex app may ask for slightly different settings.
- **Background work after the scan** differs a lot between servers (Plex analyses every file, Noxa prepares subtitles). Its duration is reported, but it isn't counted in the idle numbers.
- **One machine, one run.** Run it again if a number looks odd, and compare the raw samples (`samples-<server>.csv`).

## Options

`python3 bench.py --help` lists them:
- `--servers noxa,jellyfin` to run only some servers;
- `--cpus 4 --memory 8g` to change the limits;
- `--idle`, `--play` and `--settle` to change the durations.

Versions are pinned at the top of `bench.py` (`IMAGES`).

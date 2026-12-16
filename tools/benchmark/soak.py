#!/usr/bin/env python3
"""Long benchmark on a real library: Noxa, Jellyfin and Plex, one after the other, about two days each.

python3 soak.py --movies /mnt/library/movies --shows /mnt/library/shows [/mnt/library/anime ...] [--hours 48] [--quick]

Same machine, same limits (--cpus / --memory, 4 and 8g by default), the same library mounted read-only, online
metadata and preview thumbnails off, software conversion only. For each server, in turn:

  1. start and set up; scan the whole library (time, CPU, memory); wait for its background work to end;
  2. idle for an hour;
  3. response times, one request at a time: library page, a movie's details, a search (median, p95, p99);
  4. browsing under load: 1 to 50 users at once, each loading pages, details and searches without pause:
     requests a second, response times and errors at each level;
  5. direct play under load: 1 to 20 players at once, each reading a different file at 20 Mbit/s: how many keep up,
     time to the first byte;
  6. conversions one at a time (H.264 720p, 4 Mbit/s): time to the first segment at the start and after a seek to
     40 % of the movie, conversion speed;
  7. conversions at once: 1 to 6 different movies: speed of each, the most the server sustains at real time;
  8. endurance until its time is up: one hour cycles of a household evening (2 players, 1 conversion, someone
     browsing, then a quiet quarter of an hour), with a response time probe every 5 minutes. Memory at each quiet
     period shows a leak, and container restarts or out-of-memory kills are counted.

The movies played are the same files for the three servers, picked at the start from the library (random, with a
fixed seed), so the comparison stays fair. The results describe the library only with numbers (counts, size,
codecs and resolutions of the sample): no title and no path. They are written after each step, so a run stopped
early still has its results: results/soak-<date>/summary.md, results.json, samples-<server>.csv.
"""
import argparse
import datetime
import json
import os
import random
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bench  # noqa: E402  (same folder)
from bench import Failed, IMAGES, NO_PROXY, SERVERS, Sampler, call, docker, log  # noqa: E402

VIDEO_EXT = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv", ".webm")
DIRECT_RATE = 20e6 / 8  # bytes a second for each direct player: a high-bitrate 1080p / light 4K file
SEARCH_WORDS = ["the", "man", "love", "night", "war", "le", "la", "de"]  # short common words, no title
STATE = {}  # what the run is doing now (status file read by proxmox-vm.sh status)


def set_status(outdir, **kw):
    STATE.update(kw, updated=datetime.datetime.now().isoformat(timespec="seconds"))
    with open(os.path.join(outdir, "status.json"), "w") as f:
        json.dump(STATE, f, indent=1)


def pct(values, p):
    if not values:
        return None
    v = sorted(values)
    return round(v[min(len(v) - 1, int(round(p / 100 * (len(v) - 1))))], 1)


def timing(times_ms, errors=0):
    return {"n": len(times_ms), "errors": errors, "median_ms": pct(times_ms, 50), "p95_ms": pct(times_ms, 95),
            "p99_ms": pct(times_ms, 99), "max_ms": round(max(times_ms), 1) if times_ms else None}


def timed_get(url, headers, timeout=60):
    t = time.perf_counter()
    try:
        st = call("GET", url, headers=headers, timeout=timeout, raw=True)[0]
    except Exception:
        st = 0
    return (time.perf_counter() - t) * 1000, st == 200


# ---------------------------------------------------------------------------------------------- the library
def ffprobe(root, path):
    """Codec, height, duration and container of one file, with the ffmpeg image's ffprobe (nothing to install)."""
    out = docker("run", "--rm", "--entrypoint", bench.FFMPEG[:-len("ffmpeg")] + "ffprobe", "-v", f"{root}:/m:ro",
                 bench.FFMPEG_IMAGE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=codec_name,height:format=duration,format_name", "-of", "json",
                 "/m/" + os.path.relpath(path, root), check=False)
    try:
        j = json.loads(out)
        s = (j.get("streams") or [{}])[0]
        return {"codec": s.get("codec_name"), "height": s.get("height") or 0,
                "duration": float(j.get("format", {}).get("duration") or 0),
                "container": (j.get("format", {}).get("format_name") or "").split(",")[0]}
    except ValueError:
        return None


def survey(movies_dir, shows_dirs, seed, sample_size, min_duration=600):
    """Counts and size of the library, and a random sample of movies probed with ffprobe: the files to play.
    Paths stay in memory (to find each server's ids); only numbers go to the results."""
    log("Reading the library (file list and size)")
    files = {"movies": [], "shows": []}
    size = 0
    for key, root in [("movies", movies_dir)] + [("shows", d) for d in shows_dirs]:
        for d, _, names in os.walk(root):
            for n in names:
                if n.lower().endswith(VIDEO_EXT) and not n.startswith("."):
                    p = os.path.join(d, n)
                    files[key].append(p)
                    try:
                        size += os.path.getsize(p)
                    except OSError:
                        pass
    if not files["movies"]:
        raise Failed(f"no video file found in {movies_dir}")
    rnd = random.Random(seed)
    sample = rnd.sample(sorted(files["movies"]), min(sample_size, len(files["movies"])))
    log(f"Probing a sample of {len(sample)} movies")
    probed = []
    for p in sample:
        info = ffprobe(movies_dir, p)
        if info and info["codec"] and info["duration"] > min_duration:
            probed.append((p, info))
    # direct play: what every server sends as is (the usual containers and codecs)
    direct = [p for p, i in probed if i["container"] in ("matroska", "mov") and i["codec"] in ("h264", "hevc")]
    # conversions: 1080p and more, so that every server converts down to 720p (HEVC first: the heavy case)
    big = [(p, i) for p, i in probed if i["height"] >= 1000]
    big.sort(key=lambda x: x[1]["codec"] != "hevc")
    convert = [p for p, _ in big]
    codecs, heights = {}, {}
    for _, i in probed:
        codecs[i["codec"]] = codecs.get(i["codec"], 0) + 1
        h = i["height"]
        band = "2160p" if h >= 2000 else "1080p" if h >= 1000 else "720p" if h >= 700 else "SD"
        heights[band] = heights.get(band, 0) + 1
    desc = {"movie_files": len(files["movies"]), "episode_files": len(files["shows"]), "size_gb": round(size / 1e9),
            "sample": len(probed), "sample_codecs": codecs, "sample_resolutions": heights}
    info = {p: i for p, i in probed}
    return desc, direct, convert, info


def container_path(host_path, movies_dir):
    return "/media/movies/" + os.path.relpath(host_path, movies_dir)


# ---------------------------------------------------------------------------------------------- workloads
def browse_request(s, rnd, ids, movies):
    kind = rnd.random()
    if kind < 0.5:
        return "page", s.page_url(rnd.randrange(0, max(1, movies - 60) + 1, 60) if movies > 60 else 0, 60)
    if kind < 0.85:
        return "details", s.details_url(rnd.choice(ids))
    return "search", s.search_url(rnd.choice(SEARCH_WORDS))


def latency_phase(s, ids, movies, n):
    out = {}
    rnd = random.Random(1)
    for name, make in (("library page", lambda: s.page_url(0, 60)),
                       ("movie details", lambda: s.details_url(rnd.choice(ids))),
                       ("search", lambda: s.search_url(rnd.choice(SEARCH_WORDS)))):
        timed_get(*make())  # warms up the caches
        times, errors = [], 0
        for _ in range(n):
            ms, ok = timed_get(*make())
            times.append(ms)
            errors += not ok
        out[name] = timing(times, errors)
    return out


def browse_load(s, ids, movies, users, seconds):
    """`users` clients requesting pages, details and searches back to back for `seconds`."""
    times, errors, lock = [], [0], threading.Lock()
    end = time.time() + seconds

    def client(k):
        rnd = random.Random(k)
        while time.time() < end:
            _, (url, h) = browse_request(s, rnd, ids, movies)
            ms, ok = timed_get(url, h, timeout=30)
            with lock:
                times.append(ms)
                errors[0] += not ok
    th = [threading.Thread(target=client, args=(k,), daemon=True) for k in range(users)]
    for t in th:
        t.start()
    for t in th:
        t.join(seconds + 60)
    return {"users": users, "requests_per_s": round(len(times) / seconds, 1), **timing(times, errors[0])}


def direct_reader(s, item, seconds, out, heartbeat=True):
    """One player reading a file at DIRECT_RATE (after a 4 MB start), reporting its position every 10 s."""
    r = {"ok": False}
    t0 = time.time()
    try:
        url, h, handle = s.direct_for(item)
        req = urllib.request.Request(url, headers=h)
        got, last_beat = 0, t0
        with NO_PROXY.open(req, timeout=60) as resp:
            if resp.status not in (200, 206):
                raise Failed(f"HTTP {resp.status}")
            while time.time() - t0 < seconds:
                chunk = resp.read(65536)
                if not chunk:
                    r["eof"] = True
                    break
                if got == 0:
                    r["ttfb_ms"] = round((time.time() - t0) * 1000)
                got += len(chunk)
                ahead = (got - 4 * 2**20) / DIRECT_RATE - (time.time() - t0)
                if ahead > 0:
                    time.sleep(ahead)
                if heartbeat and time.time() - last_beat >= 10:
                    last_beat = time.time()
                    try:
                        s.heartbeat(handle, time.time() - t0)
                    except Exception:
                        pass
        wall = time.time() - t0
        r["mb"] = round(got / 2**20)
        # kept up: read at least 95 % of what the player needed (or reached the end of the file)
        r["ok"] = r.get("eof") or got - 4 * 2**20 >= 0.95 * DIRECT_RATE * wall
        try:
            s.stop_play(handle)
        except Exception:
            pass
    except Exception as e:
        r["error"] = f"{type(e).__name__}: {e}"[:200]
    out.append(r)


def hls_play(url, headers, seconds, realtime=False, t0=None, skip_s=0):
    """Plays an HLS conversion: time to the first segment, then segments for `seconds`. realtime: like a player
    (at most 30 s ahead); otherwise as fast as the server makes them (speed in × real time). skip_s: start at the
    segment holding this time, for a server whose playlist always starts at the beginning."""
    t0 = t0 or time.time()
    st, text = call("GET", url, headers=headers, timeout=180)
    if st != 200 or "#EXTM3U" not in str(text):
        raise Failed(f"playlist: HTTP {st} {str(text)[:120]}")
    base = url
    if "#EXT-X-STREAM-INF" in text:
        line = next(l for l in text.splitlines() if l and not l.startswith("#"))
        base = urllib.parse.urljoin(url, line)
    seen, media_s, segs, ttfs, t_first, pos = set(), 0.0, 0, None, None, 0.0
    while time.time() - t0 < seconds:
        st, pl = call("GET", base, headers=headers, timeout=180)
        if st != 200:
            raise Failed(f"media playlist: HTTP {st}")
        dur, new = None, False
        for line in pl.splitlines():
            if line.startswith("#EXTINF:"):
                dur = float(line[8:].split(",")[0])
            elif line and not line.startswith("#") and line not in seen:
                if pos + (dur or 0) <= skip_s:
                    pos += dur or 0
                    seen.add(line)
                    continue
                if time.time() - t0 >= seconds:
                    break
                while realtime and t_first and media_s - (time.time() - t_first) > 30:
                    time.sleep(1)
                st, _, _ = call("GET", urllib.parse.urljoin(base, line), headers=headers, timeout=180, raw=True)
                if st != 200:
                    raise Failed(f"segment: HTTP {st}")
                if ttfs is None:
                    ttfs, t_first = time.time() - t0, time.time()
                seen.add(line)
                media_s += dur or 0
                segs += 1
                new = True
        if "#EXT-X-ENDLIST" in pl and not new:
            break
        if not new:
            time.sleep(0.5)
    wall = time.time() - (t_first or t0)
    return {"ttfs_s": round(ttfs, 2) if ttfs is not None else None, "segments": segs, "media_s": round(media_s, 1),
            "speed_x": round(media_s / wall, 2) if wall > 0 and segs else 0}


def conversion(s, item, offset_s, seconds, session, out, realtime=False, heartbeat=False):
    r = {"ok": False}
    t0 = time.time()
    handle = None
    try:
        url, h, handle = s.transcode_for(item, offset_s, session)
        if heartbeat:
            stop = threading.Event()

            def beat():
                while not stop.wait(10):
                    try:
                        s.heartbeat(handle, offset_s + time.time() - t0)
                    except Exception:
                        pass
            threading.Thread(target=beat, daemon=True).start()
        try:
            r.update(hls_play(url, h, seconds, realtime, t0, handle.get("skip_s", 0)))
        finally:
            if heartbeat:
                stop.set()
        # watched at real time: held if the player never fell behind (it keeps up to 30 s ahead)
        r["ok"] = r["segments"] > 0 and (not realtime or r["speed_x"] >= 0.95)
    except Exception as e:
        r["error"] = f"{type(e).__name__}: {e}"[:200]
    if handle:
        try:
            s.stop_play(handle)
        except Exception:
            pass
    out.append(r)
    return r


def run_threads(targets, join_s):
    th = [threading.Thread(target=f, args=a, daemon=True) for f, a in targets]
    for k, t in enumerate(th):
        if k:
            # players never start in the same millisecond (and Jellyfin fails some requests when they do)
            time.sleep(0.5)
        t.start()
    for t in th:
        t.join(join_s)


def container_state(name):
    out = docker("inspect", name, "--format", "{{.RestartCount}} {{.State.OOMKilled}} {{.State.Running}}", check=False)
    try:
        n, oom, running = out.split()
        return {"restarts": int(n), "oom_killed": oom == "true", "running": running == "true"}
    except ValueError:
        return {}


def drop_caches():
    """The file cache of the VM is emptied between servers: none reads the library from memory thanks to the one
    before."""
    try:
        subprocess.run(["sync"], check=False)
        with open("/proc/sys/vm/drop_caches", "w") as f:
            f.write("3\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------------------------- one server
def soak_server(name, args, lib, outdir, save):
    s = SERVERS[name](args.work, args.work, args.cpus, args.memory, args.movies, args.shows)
    res = {"image": IMAGES[name], "ok": False}
    save(name, res)
    budget_end = time.time() + args.hours * 3600
    log(f"=== {name} ({IMAGES[name]}), until {datetime.datetime.fromtimestamp(budget_end):%a %d %H:%M}")
    set_status(outdir, server=name, step="start", ends=datetime.datetime.fromtimestamp(budget_end).isoformat(timespec="minutes"))
    drop_caches()
    sampler = None
    try:
        # restarted if it stops: the endurance step goes on and the restarts are counted
        s.start(extra=["--restart", "unless-stopped"])
        sampler = Sampler(s.container, os.path.join(outdir, f"samples-{name}.csv"))
        sampler.start()
        marks = res["steps"] = {}

        def mark(step, t0):
            marks[step] = [round(t0), round(time.time())]

        t = time.time()
        # Noxa limits simultaneous playbacks and conversions by default (6 and 2): raised to the most it allows,
        # since Jellyfin and Plex have no limit
        s.setup({"max_streams": 50, "max_transcodes": 16} if name == "noxa" else None)
        res["startup_s"] = round(time.time() - t, 1)

        set_status(outdir, step="scan")
        log("  scanning the library")
        t = time.time()
        s.add_libraries()
        last, stable_since = None, time.time()
        while True:
            time.sleep(10)
            busy = s.busy()
            c = s.counts()
            if c != last:
                last, stable_since = c, time.time()
            # over: the server says so, and nothing new appeared for 2 minutes (5 s in a quick run)
            if not busy and c[0] > 0 and time.time() - stable_since >= (5 if args.quick else 120):
                break
            if time.time() - t > args.scan_limit:
                res["scan_timeout"] = True
                break
        res["scan"] = {"duration_s": round(stable_since - t if not res.get("scan_timeout") else time.time() - t),
                       "movies": last[0], "episodes": last[1], **sampler.summary(t, time.time())}
        mark("scan", t)
        save(name, res)
        log(f"  scan: {res['scan']['duration_s']} s, {last[0]} movies, {last[1]} episodes")

        set_status(outdir, step="background work")
        log(f"  background work (CPU under 5 % on average over 60 s, at most {args.settle // 60} min)")
        t = time.time()
        while time.time() - t < args.settle:
            time.sleep(15)
            w = sampler.window(time.time() - 60, time.time())
            if len(w) >= 45 and statistics.mean(c for c, _, _ in w) < 5:
                break
        res["background_work_s"] = round(max(0, time.time() - t - 60)) if time.time() - t < args.settle else f"> {args.settle}"
        mark("background work", t)

        set_status(outdir, step="idle")
        log(f"  idle for {args.idle // 60} min")
        t = time.time()
        time.sleep(args.idle)
        res["idle"] = sampler.summary(t, time.time())
        mark("idle", t)
        save(name, res)

        # the same files for every server, found by their path
        paths = s.movie_ids()
        direct = [paths[container_path(p, args.movies)] for p in lib["direct"] if container_path(p, args.movies) in paths]
        convert = [(paths[container_path(p, args.movies)], lib["info"][p]["duration"]) for p in lib["convert"]
                   if container_path(p, args.movies) in paths]
        ids = list(paths.values())
        res["files_found"] = {"direct": len(direct), "convert": len(convert), "movies": len(ids)}
        if not ids or not direct or not convert:
            raise Failed(f"the sampled movies are not all in the server's library: {res['files_found']}")

        set_status(outdir, step="response times")
        log("  response times, one request at a time")
        t = time.time()
        res["latency"] = latency_phase(s, ids, len(ids), args.requests)
        mark("response times", t)
        save(name, res)

        res["browse_load"] = []
        for users in args.browse_levels:
            set_status(outdir, step=f"browsing, {users} users")
            log(f"  browsing: {users} users for {args.level_s} s")
            t = time.time()
            r = browse_load(s, ids, len(ids), users, args.level_s)
            res["browse_load"].append({**r, **sampler.summary(t, time.time())})
            mark(f"browsing x{users}", t)
            save(name, res)
            time.sleep(10)

        res["direct_load"] = []
        for players in args.direct_levels:
            set_status(outdir, step=f"direct play, {players} players")
            log(f"  direct play: {players} players for {args.level_s} s")
            out = []
            t = time.time()
            run_threads([(direct_reader, (s, direct[k % len(direct)], args.level_s, out)) for k in range(players)],
                        args.level_s + 120)
            ttfb = [r["ttfb_ms"] for r in out if "ttfb_ms" in r]
            res["direct_load"].append({"players": players, "kept_up": sum(1 for r in out if r["ok"]),
                                       "errors": [r["error"] for r in out if "error" in r][:3],
                                       "ttfb_median_ms": pct(ttfb, 50), "ttfb_max_ms": max(ttfb) if ttfb else None,
                                       **sampler.summary(t, time.time())})
            mark(f"direct x{players}", t)
            save(name, res)
            time.sleep(15)

        set_status(outdir, step="conversions one at a time")
        log("  conversions one at a time: start and seek")
        singles = []
        t = time.time()
        for k, (item, dur) in enumerate(convert[:args.convert_files]):
            for label, offset in (("start", 0), ("seek", int(dur * 0.4))):
                out = []
                conversion(s, item, offset, args.convert_s, f"single-{k}-{label}", out)
                singles.append({"file": k, "at": label, **out[0]})
                time.sleep(10)
        ok = [r for r in singles if r["ok"]]
        res["convert_single"] = {
            "runs": len(singles), "failed": len(singles) - len(ok),
            "errors": [r["error"] for r in singles if "error" in r][:3],
            "ttfs_start_median_s": pct([r["ttfs_s"] for r in ok if r["at"] == "start"], 50),
            "ttfs_start_max_s": pct([r["ttfs_s"] for r in ok if r["at"] == "start"], 100),
            "ttfs_seek_median_s": pct([r["ttfs_s"] for r in ok if r["at"] == "seek"], 50),
            "ttfs_seek_max_s": pct([r["ttfs_s"] for r in ok if r["at"] == "seek"], 100),
            "speed_median_x": pct([r["speed_x"] for r in ok], 50), "speed_min_x": pct([r["speed_x"] for r in ok], 0),
            **sampler.summary(t, time.time()), "detail": singles}
        mark("conversions one at a time", t)
        save(name, res)

        res["convert_load"] = []
        for n in args.convert_levels:
            set_status(outdir, step=f"conversions at once, {n}")
            log(f"  {n} conversions at once for {args.level_s} s")
            out = []
            t = time.time()
            run_threads([(conversion, (s, convert[k % len(convert)][0], 0, args.level_s, f"load{n}-{k}", out))
                         for k in range(n)], args.level_s + 300)
            speeds = [r["speed_x"] for r in out if r["ok"]]
            res["convert_load"].append({"conversions": n, "failed": n - len(speeds),
                                        "errors": [r["error"] for r in out if "error" in r][:3],
                                        "speed_min_x": min(speeds) if speeds else 0,
                                        "speed_median_x": pct(speeds, 50),
                                        "ttfs_max_s": max((r["ttfs_s"] for r in out if r.get("ttfs_s")), default=None),
                                        "all_real_time": len(speeds) == n and min(speeds) >= 1.0,
                                        **sampler.summary(t, time.time())})
            mark(f"conversions x{n}", t)
            save(name, res)
            time.sleep(30)
        sustained = [x["conversions"] for x in res["convert_load"] if x["all_real_time"]]
        res["convert_max_real_time"] = max(sustained) if sustained else 0

        endurance(s, res, sampler, direct, convert, ids, budget_end, args, outdir, lambda: save(name, res))
        res.update(container_state(s.container))
        res["ok"] = True
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"[:400]
        log(f"  FAILED: {res['error']}")
        with open(os.path.join(outdir, f"{name}-container.log"), "w") as f:
            f.write(docker("logs", "--tail", "200", s.container, check=False))
    finally:
        if sampler:
            sampler.stop_flag = True
            if sampler.out:
                sampler.out.flush()
        res.update({k: v for k, v in container_state(s.container).items() if k != "running"})
        save(name, res)
        s.stop()
    return res


def endurance(s, res, sampler, direct, convert, ids, budget_end, args, outdir, save):
    """Household evenings until the server's time is up: 45 min of 2 players, 1 conversion (watched at real
    time) and someone browsing, then 15 quiet minutes. Response time probe every 5 minutes."""
    cycle_s, quiet_s = (300, 60) if args.quick else (3600, 900)
    busy_s = cycle_s - quiet_s
    hours = res["endurance"] = []
    rnd = random.Random(7)
    n = 0
    while time.time() + cycle_s <= budget_end:
        n += 1
        set_status(outdir, step=f"endurance, cycle {n}")
        t0 = time.time()
        out_direct, out_conv, probes, browse_err = [], [], [], [0]
        stop = threading.Event()

        def browser():
            r = random.Random(n)
            while not stop.wait(2):
                _, (url, h) = browse_request(s, r, ids, len(ids))
                if not timed_get(url, h, timeout=30)[1]:
                    browse_err[0] += 1

        def prober():
            while True:
                probes.append(timed_get(*s.page_url(0, 60)))
                if stop.wait(300):
                    return
        th = [threading.Thread(target=browser, daemon=True), threading.Thread(target=prober, daemon=True)]
        end = t0 + busy_s

        def watch(play, pick, out):
            # one viewer for the whole busy time: the next title starts when one ends
            got, k = [], 0
            while time.time() < end - 20 and not any("error" in r for r in got):
                k += 1
                play(pick(k), end - time.time(), got)
            out.append({"ok": bool(got) and all(r["ok"] for r in got),
                        **({"speed_x": min(r["speed_x"] for r in got if "speed_x" in r)}
                           if any("speed_x" in r for r in got) else {})})

        def conv(k, left, got):
            item, dur = convert[rnd.randrange(len(convert))]
            conversion(s, item, rnd.randrange(0, max(1, int(dur - left) - 60)), left, f"evening-{n}-{k}", got,
                       True, True)
        targets = [(watch, (lambda item, left, got: direct_reader(s, item, left, got),
                            lambda k: rnd.choice(direct), out_direct)) for _ in range(2)]
        targets.append((watch, (lambda k, left, got: conv(k, left, got), lambda k: k, out_conv)))
        for t in th:
            t.start()
        run_threads(targets, busy_s + 300)
        t_busy = time.time()
        # quiet: only the probe
        while time.time() - t0 < cycle_s and not stop.is_set():
            time.sleep(5)
        stop.set()
        times = [ms for ms, _ in probes]
        quiet = sampler.summary(t_busy, time.time())
        hour = {"cycle": n, "start": round(t0), "busy": sampler.summary(t0, t_busy),
                "quiet_mem_mb": quiet.get("mem_avg_mb"), "quiet_proc_mem_mb": quiet.get("proc_mem_avg_mb"),
                "players_kept_up": sum(1 for r in out_direct if r["ok"]),
                "conversion_ok": bool(out_conv and out_conv[0]["ok"]),
                "conversion_speed_x": out_conv[0].get("speed_x") if out_conv else None,
                "errors": browse_err[0] + sum(1 for _, ok in probes if not ok) + sum(1 for r in out_direct + out_conv if not r["ok"]),
                "probe_p95_ms": pct(times, 95), **container_state(s.container)}
        hours.append(hour)
        log(f"  cycle {n}: {hour['players_kept_up']}/2 players, conversion {'ok' if hour['conversion_ok'] else 'FAILED'}, "
            f"quiet memory {hour['quiet_mem_mb']} MB, errors {hour['errors']}")
        save()
    def trend(points):
        """MB per day (least squares) of [(time, MB)]."""
        if len(points) < 3:
            return None
        x0 = points[0][0]
        xs, ys = [(t - x0) / 86400 for t, _ in points], [m for _, m in points]
        mx, my = statistics.mean(xs), statistics.mean(ys)
        den = sum((x - mx) ** 2 for x in xs)
        return round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den, 1) if den else None

    if hours:
        mem = [(h["start"], h["quiet_mem_mb"]) for h in hours if h["quiet_mem_mb"] is not None]
        proc = [(h["start"], h["quiet_proc_mem_mb"]) for h in hours if h.get("quiet_proc_mem_mb") is not None]
        slope = trend(mem)
        res["endurance_summary"] = {
            "cycles": len(hours), "errors": sum(h["errors"] for h in hours),
            "players_kept_up_pct": round(100 * sum(h["players_kept_up"] for h in hours) / (2 * len(hours))),
            "conversions_ok_pct": round(100 * sum(h["conversion_ok"] for h in hours) / len(hours)),
            "probe_p95_ms_first": hours[0]["probe_p95_ms"], "probe_p95_ms_last": hours[-1]["probe_p95_ms"],
            "quiet_mem_mb_first": mem[0][1] if mem else None, "quiet_mem_mb_last": mem[-1][1] if mem else None,
            "quiet_mem_mb_per_day": slope,
            "quiet_proc_mem_mb_first": proc[0][1] if proc else None, "quiet_proc_mem_mb_last": proc[-1][1] if proc else None,
            "quiet_proc_mem_mb_per_day": trend(proc)}
        save()


# ---------------------------------------------------------------------------------------------- report
def fmt_counts(d):
    return ", ".join(f"{k} {v}" for k, v in sorted(d.items(), key=lambda kv: -kv[1])) or "–"


def summary_md(data):
    res, lib, a = data["results"], data["library"], data["settings"]
    names = list(res)
    L = [f"# Long benchmark on a real library ({data['started'][:10]})", "",
         f"Machine: {data['machine']['cpu']}, {data['machine']['cores']} cores, {data['machine']['ram_mb']} MB RAM.  ",
         f"Each server alone for about {a['hours']} h, limited to {a['cpus']} CPU and {a['memory']} of memory, "
         "same library mounted read-only, online metadata and preview thumbnails off, software conversion.  ",
         f"Library: {lib['movie_files']} movie files and {lib['episode_files']} episode files, {lib['size_gb']} GB. "
         f"Sample of {lib['sample']} movies: codecs {fmt_counts(lib['sample_codecs'])}; "
         f"resolutions {fmt_counts(lib['sample_resolutions'])}.  ",
         "CPU is in % of one core. Memory excludes the page cache. Times are medians unless written otherwise.", ""]

    def get(n, *path):
        r = res[n]
        if callable(path[0]):  # a value made of several fields
            try:
                v = path[0](r)
            except (KeyError, TypeError):
                v = None
            return "–" if v is None else v
        for k in path:
            if isinstance(r, list):
                r = r[k] if isinstance(k, int) and k < len(r) else None
            elif isinstance(r, dict):
                r = r.get(k)
            if r is None:
                return "–"
        return r

    def table(rows):
        L.append("| | " + " | ".join(n.capitalize() for n in names) + " |")
        L.append("|---|" + "---|" * len(names))
        for label, path, unit in rows:
            L.append(f"| {label} | " + " | ".join(f"{get(n, *path)}{unit if get(n, *path) != '–' else ''}" for n in names) + " |")
        L.append("")

    L.append("## Scan and idle")
    table([("Version", ["image"], ""), ("Start and setup", ["startup_s"], " s"),
           ("Scan", ["scan", "duration_s"], " s"), ("Movies / episodes found", [lambda r: f"{r['scan']['movies']} / {r['scan']['episodes']}"], ""),
           ("Scan: memory peak", ["scan", "mem_max_mb"], " MB"), ("Background work after the scan", ["background_work_s"], " s"),
           ("Idle: CPU", ["idle", "cpu_avg"], " %"), ("Idle: memory", ["idle", "mem_avg_mb"], " MB"),
           ("Idle: process memory (no file cache)", ["idle", "proc_mem_avg_mb"], " MB")])
    L.append("## Response times, one request at a time")
    rows = []
    for req in ("library page", "movie details", "search"):
        rows += [(f"{req.capitalize()}: median", ["latency", req, "median_ms"], " ms"),
                 (f"{req.capitalize()}: p95 / p99",
                  [lambda r, q=req: f"{r['latency'][q]['p95_ms']} / {r['latency'][q]['p99_ms']}"], " ms")]
    table(rows)
    L.append("## Browsing under load")
    rows = []
    for k, u in enumerate(a["browse_levels"]):
        rows += [(f"{u} users: requests/s", ["browse_load", k, "requests_per_s"], ""),
                 (f"{u} users: p95", ["browse_load", k, "p95_ms"], " ms"),
                 (f"{u} users: errors", ["browse_load", k, "errors"], "")]
    table(rows)
    L.append(f"## Direct play under load ({int(DIRECT_RATE * 8 / 1e6)} Mbit/s each)")
    rows = []
    for k, p in enumerate(a["direct_levels"]):
        rows += [(f"{p} players: keeping up", ["direct_load", k, "kept_up"], f"/{p}"),
                 (f"{p} players: first byte", ["direct_load", k, "ttfb_median_ms"], " ms"),
                 (f"{p} players: CPU", ["direct_load", k, "cpu_avg"], " %")]
    table(rows)
    L.append("## Conversion (H.264 720p, 4 Mbit/s, software)")
    rows = [("Time to first segment, start", ["convert_single", "ttfs_start_median_s"], " s"),
            ("Time to first segment, start (worst)", ["convert_single", "ttfs_start_max_s"], " s"),
            ("Time to first segment, after a seek", ["convert_single", "ttfs_seek_median_s"], " s"),
            ("Speed, one at a time", ["convert_single", "speed_median_x"], "×"),
            ("Most conversions at real time", ["convert_max_real_time"], "")]
    for k, n in enumerate(a["convert_levels"]):
        rows += [(f"{n} at once: slowest", ["convert_load", k, "speed_min_x"], "×"),
                 (f"{n} at once: memory", ["convert_load", k, "mem_max_mb"], " MB")]
    table(rows)
    L.append("## Endurance (one-hour household evenings)")
    table([("Cycles", ["endurance_summary", "cycles"], ""), ("Errors", ["endurance_summary", "errors"], ""),
           ("Players that kept up", ["endurance_summary", "players_kept_up_pct"], " %"),
           ("Conversions that held", ["endurance_summary", "conversions_ok_pct"], " %"),
           ("Library page p95, first hour", ["endurance_summary", "probe_p95_ms_first"], " ms"),
           ("Library page p95, last hour", ["endurance_summary", "probe_p95_ms_last"], " ms"),
           ("Quiet memory, first hour", ["endurance_summary", "quiet_mem_mb_first"], " MB"),
           ("Quiet memory, last hour", ["endurance_summary", "quiet_mem_mb_last"], " MB"),
           ("Memory trend", ["endurance_summary", "quiet_mem_mb_per_day"], " MB/day"),
           ("Process memory (no file cache), first hour", ["endurance_summary", "quiet_proc_mem_mb_first"], " MB"),
           ("Process memory (no file cache), last hour", ["endurance_summary", "quiet_proc_mem_mb_last"], " MB"),
           ("Process memory trend (a leak shows here)", ["endurance_summary", "quiet_proc_mem_mb_per_day"], " MB/day"),
           ("Container restarts", ["restarts"], ""), ("Killed for lack of memory", [lambda r: {True: "yes", False: "no"}.get(r.get("oom_killed"))], "")])
    failed = [n for n in names if not res[n].get("ok")]
    if failed:
        L += ["Not completed:"] + [f"- {n}: {res[n].get('error', 'still running')}" for n in failed] + [""]
    L.append("Raw samples: samples-<server>.csv (time, CPU, memory, process memory once a second); results.json has every step, "
             "with its start and end time in `steps`. Method: tools/benchmark/soak.py in the Noxa repository.")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--movies", required=True, help="folder of the movies (mounted read-only)")
    ap.add_argument("--shows", required=True, nargs="+", help="folder(s) of the shows, anime included: one library "
                    "with several folders (mounted read-only)")
    ap.add_argument("--servers", default="noxa,jellyfin,plex")
    ap.add_argument("--hours", type=float, default=48, help="time given to each server (the endurance step fills it)")
    ap.add_argument("--work", default=os.path.join(bench.HERE, "work-soak"), help="server data (a large library needs "
                    "several GB for Plex and Jellyfin)")
    ap.add_argument("--cpus", default="4")
    ap.add_argument("--memory", default="8g")
    ap.add_argument("--seed", type=int, default=2026, help="picks the sample of movies (same seed = same files)")
    ap.add_argument("--add-to", metavar="DIR", help="results folder of an earlier run (or 'latest'): the servers run "
                    "now are added to it, e.g. --servers jellyfin --add-to latest to complete a run where one failed")
    ap.add_argument("--quick", action="store_true", help="short run (about 45 minutes per server) to check everything works")
    args = ap.parse_args()
    args.movies, args.work = os.path.abspath(args.movies), os.path.abspath(args.work)
    args.shows = [os.path.abspath(p) for p in args.shows]
    args.idle, args.settle, args.scan_limit, args.requests = 3600, 3 * 3600, 12 * 3600, 300
    args.level_s, args.convert_s, args.convert_files = 180, 60, 5
    args.browse_levels, args.direct_levels, args.convert_levels = [1, 5, 10, 25, 50], [1, 3, 5, 10, 20], [1, 2, 3, 4, 6]
    sample = 60
    if args.quick:
        args.hours = min(args.hours, 0.75)
        args.idle, args.settle, args.requests, args.level_s, args.convert_s, args.convert_files = 60, 300, 30, 30, 30, 2
        args.browse_levels, args.direct_levels, args.convert_levels = [1, 10], [1, 3], [1, 2]
        sample = 20
    if os.geteuid() != 0:
        sys.exit("Run as root (it starts containers and prepares their folders).")
    for d in [args.movies] + args.shows:
        if not os.path.isdir(d):
            sys.exit(f"{d} is not a folder")
    earlier = None
    if args.add_to:
        root = os.path.join(bench.HERE, "results")
        outdir = args.add_to
        if outdir == "latest":
            runs = sorted(d for d in os.listdir(root) if d.startswith("soak-")) if os.path.isdir(root) else []
            if not runs:
                sys.exit("No earlier long benchmark in " + root)
            outdir = os.path.join(root, runs[-1])
        try:
            with open(os.path.join(outdir, "results.json")) as f:
                earlier = json.load(f)
        except (OSError, ValueError) as e:
            sys.exit(f"Cannot read the earlier results in {outdir}: {e}")
        log(f"Adding to {outdir} (already there: {', '.join(earlier.get('results') or {}) or 'nothing'})")
    else:
        outdir = os.path.join(bench.HERE, "results", "soak-" + datetime.datetime.now().strftime("%Y-%m-%d_%H%M"))
    os.makedirs(outdir, exist_ok=True)
    names = [n.strip() for n in args.servers.split(",") if n.strip() in SERVERS]
    for img in [IMAGES[n] for n in names] + [bench.FFMPEG_IMAGE]:
        if not docker("images", "-q", img, check=False):
            log(f"Downloading {img}")
            docker("pull", "-q", img)
    set_status(outdir, step="reading the library")
    desc, direct, convert, info = survey(args.movies, args.shows, args.seed, sample, 0 if args.quick else 600)
    log(f"Library: {desc['movie_files']} movies, {desc['episode_files']} episodes, {desc['size_gb']} GB; "
        f"{len(direct)} files for direct play, {len(convert)} for conversion")
    if not direct or not convert:
        sys.exit("The sample has no file to play directly (MKV/MP4, H.264/HEVC) or none of 1080p or more to convert.")
    lib = {"direct": direct, "convert": convert, "info": info}
    info_m = bench.machine()
    data = {"started": datetime.datetime.now().isoformat(timespec="minutes"), "machine": info_m,
            "settings": {k: v for k, v in vars(args).items() if k not in ("movies", "shows", "work")},
            "library": desc, "results": {}}
    if earlier:  # same library and settings as the first run: its results stay, the servers run now replace theirs
        data = dict(earlier, results=dict(earlier.get("results") or {}))
    lock = threading.Lock()

    def save(name, res):
        with lock:
            data["results"][name] = res
            with open(os.path.join(outdir, "results.json"), "w") as f:
                json.dump(data, f, indent=1)
            with open(os.path.join(outdir, "summary.md"), "w") as f:
                f.write(summary_md(data))

    for n in names:
        soak_server(n, args, lib, outdir, save)
    set_status(outdir, step="done", server=None)
    print("\n" + summary_md(data))
    log(f"Results in {outdir}")
    return 0 if all(r.get("ok") for r in data["results"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())

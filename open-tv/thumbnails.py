"""Grab one video frame per channel as a thumbnail, using ffmpeg.

Thumbnails are written as <md5(url)>.jpg under paths.CACHE_DIR.

Fast path: resolve the HLS playlist in Python (master → cheapest variant with
video → newest segment), download at most SEGMENT_CAP bytes of that segment
and decode its first keyframe from a pipe. ffmpeg never probes a master
playlist or opens every variant, bandwidth per grab is bounded, and a dead
URL costs one failed GET — no ffmpeg process at all.

Fallbacks, in order: ffmpeg on the media playlist URL (encrypted, byte-range
or otherwise unusual playlists), ffmpeg on the bytes already fetched (raw
MPEG-TS / MP4 served directly), ffmpeg on the URL itself (DASH, anything else).
ffmpeg must be on PATH or in a usual place (`brew install ffmpeg`,
`apt install ffmpeg`, ...); _ffmpeg() raises a clear error when it is missing.
"""
import base64
import hashlib
import os
import subprocess
import urllib.error
import urllib.parse

import paths
import streams

THUMBS_DIR = paths.CACHE_DIR

# Set by the proxy to a semaphore: how many ffmpeg runs may be encoding at
# once. Downloads are the slow part and may overlap freely; the encodes are
# the CPU part, and a wave of them at once would stall a running bridge.
ENCODE_GATE = None

TIMEOUT = 12            # ffmpeg wall clock per attempt, seconds
FETCH_TIMEOUT = 5       # per HTTP request
SEGMENT_CAP = 1_500_000  # bytes of one segment: enough for the first keyframe
SEGMENT_TIME = 10        # seconds for that download; a trickle gets decoded as-is
UA = streams.UA

# Protocol options (-user_agent, -rw_timeout) only exist for URL inputs; ffmpeg
# aborts with "Option not found" if they are given for a pipe. Likewise the
# hls demuxer options only exist when the input really is an HLS playlist.
# -skip_frame nokey is a decoder option: it must come before -i too.
_PROBE = ["-probesize", "2000000", "-analyzeduration", "2000000"]
_URL_OPTS = ["-user_agent", UA, "-rw_timeout", "8000000"]
_HLS_OPTS = ["-allowed_extensions", "ALL", "-extension_picky", "0",
             "-live_start_index", "-1"]


class Profile:
    """What to make from a stream: a still (the grid thumbnail) or a short
    muted clip (the hover peek). `pipe_in` are decoder/demuxer options that
    go before -i; `out` the encoder options; `cap`/`time` bound the segment
    download."""
    def __init__(self, ext, pipe_in, out, cap, time):
        self.ext, self.pipe_in, self.out, self.cap, self.time = ext, pipe_in, out, cap, time

    def url_in(self):
        return self.pipe_in + _URL_OPTS

    def hls_in(self):
        return self.url_in() + _HLS_OPTS


STILL = Profile(".jpg", ["-skip_frame", "nokey"] + _PROBE,
                ["-frames:v", "1", "-vf", "scale=160:-2", "-q:v", "5", "-strict", "unofficial"],
                SEGMENT_CAP, SEGMENT_TIME)

PEEK_SECONDS = 3
PEEK_FPS = 30            # cap: a 50/60 fps sports feed is halved, 25 fps is kept
PEEK_WIDTH = 400
_PEEK_VF = f"fps={PEEK_FPS},scale={PEEK_WIDTH}:-2"


def _peek_profile() -> Profile:
    """A 3 s muted VP9 clip when this ffmpeg has libvpx-vp9 (the bridge needs
    it anyway), else an animated GIF. A clip needs real frames, so no
    -skip_frame, and a bigger slice of the segment than one keyframe."""
    # -sn -dn: a broadcast TS often carries teletext or data tracks; mapped into
    # the WebM by default they make ffmpeg fail with "Invalid argument".
    if "libvpx-vp9" in streams.encoders():
        out = ["-t", str(PEEK_SECONDS), "-an", "-sn", "-dn", "-vf", _PEEK_VF, "-c:v", "libvpx-vp9",
               "-deadline", "realtime", "-cpu-used", "8", "-crf", "34", "-b:v", "0",
               "-row-mt", "1", "-f", "webm"]
        ext = ".webm"
    else:
        out = ["-t", str(PEEK_SECONDS), "-an", "-sn", "-dn", "-vf", _PEEK_VF, "-loop", "0", "-f", "gif"]
        ext = ".gif"
    return Profile(ext, _PROBE, out, 3_000_000, SEGMENT_TIME)


def _ffmpeg() -> str:
    """Absolute path to ffmpeg, or a clear error if it isn't installed."""
    exe = streams.find_ffmpeg()
    if not exe:
        raise RuntimeError(
            "ffmpeg not found on PATH — OpenTV needs it to grab channel "
            "thumbnails. Install it (macOS: `brew install ffmpeg`, "
            "Debian/Ubuntu: `sudo apt install ffmpeg`) and reopen the app.")
    return exe


def thumb_path(url: str) -> str:
    return os.path.join(THUMBS_DIR, hashlib.md5(url.encode()).hexdigest() + ".jpg")


def thumb_data_uri(url: str) -> str:
    """Base64 data URI of the saved thumbnail, or "" if none exists."""
    path = thumb_path(url)
    if not os.path.exists(path):
        return ""
    with open(path, "rb") as f:
        return "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()


def peek_path(url: str) -> str:
    """The hover clip for url (extension depends on the ffmpeg build)."""
    return os.path.join(THUMBS_DIR, hashlib.md5(url.encode()).hexdigest() + _peek_profile().ext)


def _decode(in_args: list, out: str, timeout: float, stdin: bytes = None,
            prof: Profile = STILL):
    """Run ffmpeg to write prof's output to `out`. Returns (ok, error_text)."""
    tmp = out + ".tmp" + prof.ext
    cmd = [_ffmpeg(), "-y", "-loglevel", "error", *in_args, *prof.out, tmp]
    if stdin is None:
        cmd.insert(1, "-nostdin")
    gate = ENCODE_GATE
    if gate is not None:
        gate.acquire()
    try:
        p = subprocess.run(cmd, input=stdin, capture_output=True, timeout=timeout)
        if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, out)
            return True, ""
        err = p.stderr.decode("utf-8", "replace").strip().splitlines()
        return False, (err[-1].strip() if err else "ffmpeg produced no frame")[:160]
    except subprocess.TimeoutExpired:
        return False, "ffmpeg timed out"
    finally:
        if gate is not None:
            gate.release()
        if os.path.exists(tmp):
            os.remove(tmp)


def _fetch(url: str, cap: int, max_time: float = None):
    """fetch() with every failure folded into a short reason string."""
    try:
        return streams.fetch(url, cap=cap, timeout=FETCH_TIMEOUT, max_time=max_time), ""
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except Exception as e:
        return None, streams.describe_error(e)


def _grab_hls(f, out: str, timeout: float, prof: Profile = STILL) -> dict:
    text, murl, note = streams.decode_text(f.body), f.final_url, "media playlist"
    if "#EXT-X-STREAM-INF" in text:
        vurl = streams.pick_variant(text, f.final_url)
        if not vurl:
            return {"ok": False, "note": "master playlist lists no variants"}
        f2, err = _fetch(vurl, 4_000_000)
        if f2 is None:
            return {"ok": False, "note": f"variant playlist: {err}"}
        text, murl, note = streams.decode_text(f2.body), f2.final_url, "variant"
        if not text.startswith("#EXTM3U"):
            return {"ok": False, "note": "variant playlist is not a playlist"}
    m = streams.parse_media(text)
    if not m["segments"]:
        return {"ok": False, "note": "playlist lists no segments"}
    seg_err = ""
    if not (m["key"] or m["byterange"]):
        seg = m["segments"][-1] if m["live"] else m["segments"][0]
        data = b""
        if m["map"]:
            fm, seg_err = _fetch(urllib.parse.urljoin(murl, m["map"]), 2_000_000)
            data = fm.body if fm else b""
        if not seg_err:
            fs, seg_err = _fetch(urllib.parse.urljoin(murl, seg), prof.cap, prof.time)
            if fs:
                data += fs.body
        if data and not seg_err:
            ok, err = _decode(prof.pipe_in + ["-i", "pipe:0"], out, timeout, stdin=data, prof=prof)
            if ok:
                return {"ok": True, "note": f"{note}, segment"}
            seg_err = err or "no decodable frame in segment"
        elif seg_err:
            seg_err = f"segment: {seg_err}"
    # Keys, byte ranges, odd containers: let ffmpeg's own HLS demuxer handle it.
    ok, err = _decode(prof.hls_in() + ["-i", murl], out, timeout, prof=prof)
    if ok:
        return {"ok": True, "note": f"{note}, ffmpeg"}
    return {"ok": False, "note": err or seg_err or "ffmpeg produced no frame"}


def grab(url: str, timeout: float = TIMEOUT, prof: Profile = STILL, out: str = None) -> dict:
    """Capture one frame of `url` to thumb_path(url) (or, with the peek
    profile, a short clip to `out`).
    Returns {"ok": bool, "kind": str, "note": str} — note says which path
    worked, or why none did. Never raises for a bad stream (only for a
    missing ffmpeg)."""
    os.makedirs(THUMBS_DIR, exist_ok=True)
    out = out or thumb_path(url)
    f, err = _fetch(url, 8192)
    if f is None:
        return {"ok": False, "kind": "dead", "note": err}
    kind = streams.classify_bytes(f.body, f.content_type)
    if kind in streams.BROWSER_KINDS:
        if f.truncated:  # a long media playlist: fetch the whole thing
            f, err = _fetch(url, 4_000_000)
            if f is None:
                return {"ok": False, "kind": kind, "note": err}
        return {"kind": kind, **_grab_hls(f, out, timeout, prof)}
    if kind not in streams.ALIVE_KINDS:
        return {"ok": False, "kind": kind,
                "note": f"serves {streams.KIND_LABEL.get(kind, kind)}, not a stream"}
    if kind in ("ts", "mp4"):
        fb, err = _fetch(url, prof.cap * 2, prof.time)
        if fb is not None:
            ok, err = _decode(prof.pipe_in + ["-i", "pipe:0"], out, timeout, stdin=fb.body, prof=prof)
            if ok:
                return {"ok": True, "kind": kind, "note": "raw bytes"}
    ok, err2 = _decode(prof.url_in() + ["-i", url], out, timeout, prof=prof)
    if ok:
        return {"ok": True, "kind": kind, "note": "ffmpeg on url"}
    return {"ok": False, "kind": kind, "note": err2 or err or "ffmpeg produced no frame"}


def _last_frame(clip: str, out: str) -> bool:
    """Write the clip's last frame as the channel's still thumbnail: it is the
    newest picture we have of the channel. Cheap (a few decoded frames)."""
    tmp = out + ".tmp.jpg"
    # Every frame is written to the same file (-update 1), so the last one
    # wins: seeking from the end (-sseof) finds nothing in a realtime VP9 clip
    # with a single keyframe. A 3 s / 160 px clip is a few dozen tiny JPEGs.
    # -strict unofficial: some clips carry limited-range YUV, which the mjpeg
    # encoder otherwise refuses ("Non full-range YUV is non-standard").
    cmd = [_ffmpeg(), "-nostdin", "-y", "-loglevel", "error", "-i", clip,
           "-vf", "scale=160:-2", "-update", "1", "-q:v", "5", "-strict", "unofficial", tmp]
    try:
        subprocess.run(cmd, capture_output=True, timeout=10)
        if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, out)
            return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return False


def peek(url: str, timeout: float = TIMEOUT + 6) -> dict:
    """Grab a PEEK_SECONDS muted clip of `url` to peek_path(url), for the
    hover preview. Same fast path and fallbacks as grab(). A successful clip
    also refreshes the still thumbnail with its last frame."""
    r = grab(url, timeout, _peek_profile(), peek_path(url))
    if r.get("ok"):
        r["thumb"] = _last_frame(peek_path(url), thumb_path(url))
    return r

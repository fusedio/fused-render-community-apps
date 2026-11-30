"""Record what the page's browser engine can decode (sent once per page load)
to <cache dir>/player_caps.json, so playback problems can be diagnosed from
the shell, and tell the page what ffmpeg can do here: codec support decides
whether streams go through hls.js as-is or must be transcoded by the bridge,
and a missing ffmpeg is worth saying before the first click."""
import json
import os

import paths
import streams

PATH = os.path.join(paths.CACHE_DIR, "player_caps.json")


def main(caps: str = "{}") -> dict:
    try:
        data = json.loads(caps)
    except json.JSONDecodeError:
        return {"error": "caps is not JSON"}
    os.makedirs(paths.CACHE_DIR, exist_ok=True)
    tmp = PATH + f".{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, PATH)
    print("player caps: " + json.dumps(data))
    ffmpeg = streams.find_ffmpeg()
    have = streams.encoders(ffmpeg) if ffmpeg else frozenset()
    return {"ok": True, "ffmpeg": ffmpeg,
            "h264_encoder": streams.h264_encoder(ffmpeg) if ffmpeg else None,
            "vp9_encoder": "libvpx-vp9" in have, "opus_encoder": "libopus" in have}


# The fused-render runner (app >= Jul 2026) only invokes @fused.udf-registered
# entrypoints; a bare main() silently returns null. Register main via the shim.
try:
    import fused as _fused
    _udf_main = _fused.udf(main)
except ImportError:
    pass

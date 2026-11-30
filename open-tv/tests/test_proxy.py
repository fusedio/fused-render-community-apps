"""Run: .venv/bin/python tests/test_proxy.py — exercises proxy.py in-process
against the local upstream fixture (no public internet needed)."""
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse

os.environ["OPEN_TV_CACHE_DIR"] = tempfile.mkdtemp(prefix="opentv-test-")  # before paths.py loads

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fixture import APP, MEDIA, Upstream  # noqa: E402

sys.path.insert(0, APP)
import proxy  # noqa: E402


class Proxy:
    def __enter__(self):
        self.server = proxy.Server(("127.0.0.1", 0), proxy.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        return self

    def __exit__(self, *a):
        proxy.stop_all_bridges()
        self.server.shutdown()
        self.server.server_close()

    def get(self, path, headers=None, read=True, timeout=40):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        c.request("GET", path, headers=headers or {})
        r = c.getresponse()
        return r, (r.read() if read else None), c


def q(url):
    return urllib.parse.quote(url, safe="")


def test_playlist_rewrite_and_gzip():
    with Upstream() as up, Proxy() as px:
        r, body, _ = px.get("/proxy?url=" + q(up.url("/gz/vod/index.m3u8")))
        assert r.status == 200 and body.startswith(b"#EXTM3U"), body[:60]
        assert r.getheader("Access-Control-Allow-Origin") == "*"
        assert r.getheader("Content-Type", "").startswith("application/vnd.apple.mpegurl")
        assert b"/proxy?url=http%3A%2F%2F127.0.0.1" in body and b"seg000.ts" in body, body[:300]
        r, body, _ = px.get("/proxy?url=" + q(up.url("/master.m3u8")))
        assert r.status == 200 and b"%2Fvod%2Findex.m3u8" in body, body[:300]
        # a playlist served as HTML/other is passed through untouched
        r, body, _ = px.get("/proxy?url=" + q(up.url("/mpegurl-but-html.m3u8")))
        assert r.status == 200 and body.startswith(b"<html>")


def test_segment_passthrough_and_range():
    with Upstream() as up, Proxy() as px:
        size = os.path.getsize(os.path.join(MEDIA, "vod", "seg000.ts"))
        r, body, _ = px.get("/proxy?url=" + q(up.url("/vod/seg000.ts")))
        assert r.status == 200 and len(body) == size and body[0] == 0x47, (r.status, len(body), size)
        assert r.getheader("Content-Length") == str(size)
        r, body, _ = px.get("/proxy?url=" + q(up.url("/vod/seg000.ts")), {"Range": "bytes=0-99"})
        assert r.status == 206 and len(body) == 100, (r.status, len(body))
        assert (r.getheader("Content-Range") or "").startswith("bytes 0-99/")


def test_upstream_errors():
    with Upstream() as up, Proxy() as px:
        r, body, _ = px.get("/proxy?url=" + q(up.url("/missing.m3u8")))
        assert r.status == 404 and r.getheader("Access-Control-Allow-Origin") == "*", r.status
        r, body, _ = px.get("/proxy?url=" + q("http://127.0.0.1:1/x.m3u8"))
        assert r.status == 502, r.status
        r, body, _ = px.get("/proxy?url=ftp%3A%2F%2Fx")
        assert r.status == 400
        t0 = time.time()
        r, body, _ = px.get("/proxy?url=" + q(up.url("/hang")))
        assert r.status == 504 and time.time() - t0 < proxy.UPSTREAM_TIMEOUT + 4, (r.status, body)
        r, body, _ = px.get("/nope")
        assert r.status == 404


def test_endless_stream_is_streamed_and_bounded():
    with Upstream() as up, Proxy() as px:
        base = threading.active_count()
        r, _, c = px.get("/proxy?url=" + q(up.url("/stream.ts")), read=False)
        assert r.status == 200 and r.getheader("Transfer-Encoding") == "chunked", r.getheaders()
        assert r.getheader("Content-Type") == "video/mpeg"
        data = r.read(200_000)
        assert len(data) == 200_000 and data[0] == 0x47
        c.close()  # client gives up: both the proxy's and the upstream's threads must wind down
        deadline = time.time() + 10
        while time.time() < deadline and threading.active_count() > base:
            time.sleep(0.2)
        assert threading.active_count() <= base, (threading.active_count(), base)


def test_check():
    with Upstream() as up, Proxy() as px:
        for path, kind, ok in [("/master.m3u8", "hls-master", True), ("/page.html", "html", False),
                               ("/stream.ts", "ts", True), ("/missing", "dead", False),
                               ("/manifest.mpd", "dash", True)]:
            r, body, _ = px.get("/check?url=" + q(up.url(path)))
            j = json.loads(body)
            assert r.status == 200 and j["kind"] == kind and j["ok"] == ok, (path, j)
        r, body, _ = px.get("/check?deep=1&url=" + q(up.url("/master.m3u8")))
        j = json.loads(body)
        assert j["ok"] and j["segments"] >= 1 and j["variant"].endswith("/vod/index.m3u8") and j["live"] is False, j
        r, body, _ = px.get("/check?deep=1&url=" + q(up.url("/gz/vod/index.m3u8")))
        j = json.loads(body)
        assert j["ok"] and j["kind"] == "hls-media" and j["segments"] >= 1, j
        r, body, _ = px.get("/check?url=nonsense")
        assert r.status == 400


def test_peek():
    with Upstream() as up, Proxy() as px:
        urls = [up.url("/master.m3u8"), up.url("/stream.ts"), up.url("/page.html"), "ftp://nope"]
        c = http.client.HTTPConnection("127.0.0.1", px.port, timeout=40)
        c.request("POST", "/peek/prefetch", body=json.dumps({"urls": urls}),
                  headers={"Content-Type": "application/json"})
        j = json.loads(c.getresponse().read())
        assert j["queued"] == 3 and j["cached"] == 0, j
        # A direct request joins the in-flight grab and serves the clip.
        r, body, _ = px.get("/peek?url=" + q(up.url("/master.m3u8")))
        assert r.status == 200 and r.getheader("Content-Type") in ("video/webm", "image/gif"), r.status
        assert len(body) > 1000 and (body[:4] == b"\x1aE\xdf\xa3" or body[:3] == b"GIF"), body[:8]
        r, body, _ = px.get("/peek?url=" + q(up.url("/stream.ts")))
        assert r.status == 200, body[:120]
        r, body, _ = px.get("/peek?url=" + q(up.url("/page.html")))
        j = json.loads(body)
        assert r.status == 404 and j["kind"] == "html" and "web page" in j["note"], j
        r, body, _ = px.get("/peek?url=" + q(up.url("/missing.m3u8")))
        assert r.status == 404 and json.loads(body)["note"] == "HTTP 404", body
        c = http.client.HTTPConnection("127.0.0.1", px.port, timeout=40)
        c.request("POST", "/peek/status", body=json.dumps({"urls": urls + [up.url("/never")]}),
                  headers={"Content-Type": "application/json"})
        st = json.loads(c.getresponse().read())
        assert st[urls[0]]["state"] == "ok" and st[urls[1]]["state"] == "ok", st
        assert st[urls[2]]["state"] == "fail" and "web page" in st[urls[2]]["note"], st
        assert st[up.url("/never")]["state"] == "none" and "ftp://nope" not in st, st
        # Second wave: everything already grabbed is reported cached.
        c = http.client.HTTPConnection("127.0.0.1", px.port, timeout=40)
        c.request("POST", "/peek/prefetch", body=json.dumps({"urls": urls[:2]}),
                  headers={"Content-Type": "application/json"})
        j = json.loads(c.getresponse().read())
        assert j["cached"] == 2 and j["queued"] == 0, j
        # A remembered no-signal failure is not retried by a wave.
        c = http.client.HTTPConnection("127.0.0.1", px.port, timeout=40)
        c.request("POST", "/peek/prefetch", body=json.dumps({"urls": [up.url("/page.html")]}),
                  headers={"Content-Type": "application/json"})
        j = json.loads(c.getresponse().read())
        assert j["failed"] == 1 and j["queued"] == 0, j
        # The clip's last frame became the still thumbnail.
        r, body, _ = px.get("/thumb?url=" + q(up.url("/master.m3u8")))
        assert r.status == 200 and r.getheader("Content-Type") == "image/jpeg" and body[:2] == b"\xff\xd8", r.status
        r, body, _ = px.get("/thumb?url=" + q(up.url("/page.html")))
        assert r.status == 404
        r, body, _ = px.get("/peek?url=nonsense")
        assert r.status == 400
        # Peeks score channels like a signal check: a clip is a success, a
        # non-stream a failure (folded into health.parquet a few seconds later).
        import healthcheck
        recs = {}
        for _ in range(20):
            recs = healthcheck._load_records()
            if up.url("/master.m3u8") in recs and up.url("/page.html") in recs:
                break
            time.sleep(0.5)
        assert recs[up.url("/master.m3u8")]["responsive_now"] is True, recs.get(up.url("/master.m3u8"))
        bad = recs[up.url("/page.html")]
        assert bad["fails"] == 1 and bad["kind"] == "html" and "web page" in bad["last_error"], bad


def test_peek_hover_jumps_the_queue():
    """A hovered row never waits behind a prefetch wave: with every worker
    busy on slow urls and the wanted clip still queued, /peek is answered on
    the express lane within a couple of seconds (a queued grab would wait
    for a worker, at least FETCH_TIMEOUT away)."""
    with Upstream() as up, Proxy() as px:
        slow = [up.url(f"/hang?i={i}") for i in range(24)]
        want = up.url("/master.m3u8?hover=1")
        c = http.client.HTTPConnection("127.0.0.1", px.port, timeout=40)
        c.request("POST", "/peek/prefetch", body=json.dumps({"urls": slow + [want]}),
                  headers={"Content-Type": "application/json"})
        j = json.loads(c.getresponse().read())
        assert j["queued"] == 25, j
        t0 = time.time()
        r, body, _ = px.get("/peek?url=" + q(want))
        took = time.time() - t0
        assert r.status == 200 and len(body) > 1000, (r.status, body[:80])
        assert took < 4, f"the hovered row waited behind the wave: {took:.1f}s"
        # The wave itself is untouched: the slow urls are still pending or failing.
        c = http.client.HTTPConnection("127.0.0.1", px.port, timeout=40)
        c.request("POST", "/peek/status", body=json.dumps({"urls": [want, slow[0]]}),
                  headers={"Content-Type": "application/json"})
        st = json.loads(c.getresponse().read())
        assert st[want]["state"] == "ok" and st[slow[0]]["state"] in ("pending", "fail"), st


def test_peek_stale_clip_is_served_while_regrabbed():
    """A clip older than PEEK_TTL is served at once with X-Peek-Stale: 1 (the
    popup keeps playing it), its regrab starts in the background, and the
    next request gets the fresh clip without the header."""
    import thumbnails  # the same cache dir as the in-process proxy
    with Upstream() as up, Proxy() as px:
        url = up.url("/master.m3u8?stale=1")
        r, body, _ = px.get("/peek?url=" + q(url))
        assert r.status == 200 and r.getheader("X-Peek-Stale") is None, r.status
        path = thumbnails.peek_path(url)
        old = time.time() - 600
        os.utime(path, (old, old))
        t0 = time.time()
        r, body2, _ = px.get("/peek?url=" + q(url))
        assert r.status == 200 and r.getheader("X-Peek-Stale") == "1", (r.status, r.getheader("X-Peek-Stale"))
        assert int(r.getheader("X-Peek-Age")) >= 590 and body2 == body, r.getheader("X-Peek-Age")
        assert time.time() - t0 < 2, "a stale clip must be served without waiting for the regrab"
        for _ in range(60):
            if os.path.getmtime(path) > old + 1:
                break
            time.sleep(0.5)
        assert os.path.getmtime(path) > old + 1, "the regrab never replaced the stale clip"
        r, body3, _ = px.get("/peek?url=" + q(url))
        assert r.status == 200 and r.getheader("X-Peek-Stale") is None and int(r.getheader("X-Peek-Age")) < 60


def _poll(px, bid, want, limit=35):
    deadline = time.time() + limit
    while time.time() < deadline:
        r, body, _ = px.get("/bridge/status?id=" + bid)
        j = json.loads(body)
        if want(j):
            return j
        time.sleep(0.5)
    raise AssertionError(f"bridge never reached wanted state: {j}")


def test_bridge_copy_endless_ts():
    with Upstream() as up, Proxy() as px:
        r, body, _ = px.get("/bridge/start?mode=copy&url=" + q(up.url("/stream.ts")))
        j = json.loads(body)
        assert r.status == 200 and j["id"] and j["playlist"].startswith("/bridge/"), j
        bid = j["id"]
        st = _poll(px, bid, lambda s: s["segments"] >= 2 or s["state"] in ("failed", "ended"))
        assert st["state"] == "running" and st["playlist_ready"], st
        r, body, _ = px.get(j["playlist"])
        assert r.status == 200 and body.startswith(b"#EXTM3U") and b"seg" in body, body[:200]
        assert r.getheader("Access-Control-Allow-Origin") == "*"
        assert r.getheader("Content-Type", "").startswith("application/vnd.apple.mpegurl")
        seg = next(l for l in body.decode().splitlines() if l and not l.startswith("#"))
        r, sbody, _ = px.get(f"/bridge/{bid}/{seg}")
        assert r.status == 200 and sbody[0] == 0x47 and r.getheader("Content-Type") == "video/mp2t"
        r, body, _ = px.get(f"/bridge/{bid}/../../etc/passwd")
        assert r.status in (400, 404)
        r, body, _ = px.get("/bridge/stop?id=" + bid)
        assert json.loads(body)["ok"]
        st = _poll(px, bid, lambda s: not s["running"], 10)
        assert st["state"] == "stopped", st


def test_bridge_auto_probe_and_failure():
    with Upstream() as up, Proxy() as px:
        r, body, _ = px.get("/bridge/start?mode=auto&url=" + q(up.url("/page.html")))
        bid = json.loads(body)["id"]
        st = _poll(px, bid, lambda s: s["state"] in ("failed", "ended", "running"))
        assert st["state"] == "failed" and st["error"], st
        r, body, _ = px.get("/bridge/start?mode=auto&url=" + q(up.url("/clip.ts")))
        bid = json.loads(body)["id"]
        st = _poll(px, bid, lambda s: s["segments"] >= 1 or s["state"] == "failed")
        assert st["state"] in ("running", "ended") and st["codecs"]["video"] == "h264", st
        assert st["video"] == "copy" and st["audio"] == "copy", st
        st = _poll(px, bid, lambda s: s["state"] == "ended", 30)  # 6 s clip finishes
        r, body, _ = px.get(f"/bridge/{bid}/index.m3u8")
        assert b"#EXT-X-ENDLIST" in body


def test_bridge_master_skips_dead_variant():
    # master.m3u8's best-looking variant (720p) is a dead link; the bridge must
    # move on to the one that answers.
    with Upstream() as up, Proxy() as px:
        r, body, _ = px.get("/bridge/start?mode=auto&url=" + q(up.url("/master.m3u8")))
        bid = json.loads(body)["id"]
        st = _poll(px, bid, lambda s: s["segments"] >= 1 or s["state"] == "failed", 40)
        assert st["state"] in ("running", "ended") and st["source"].endswith("/vod/index.m3u8"), st
        assert st["video"] == "copy" and st["codecs"]["video"] == "h264", st


def test_bridge_vp9():
    with Upstream() as up, Proxy() as px:
        r, body, _ = px.get("/bridge/start?mode=auto&target=vp9&url=" + q(up.url("/stream.ts")))
        j = json.loads(body)
        assert j["target"] == "vp9", j
        st = _poll(px, j["id"], lambda s: s["segments"] >= 2 or s["state"] in ("failed", "ended"), 60)
        assert st["state"] == "running" and st["video"] == "libvpx-vp9" and st["audio"] == "libopus", st
        r, body, _ = px.get(j["playlist"])
        assert b'#EXT-X-MAP:URI="init.mp4"' in body and b".m4s" in body, body[:300]
        r, ibody, _ = px.get(f"/bridge/{j['id']}/init.mp4")
        assert r.status == 200 and ibody[4:8] == b"ftyp" and r.getheader("Content-Type") == "video/mp4"
        seg = next(l for l in body.decode().splitlines() if l and not l.startswith("#"))
        r, sbody, _ = px.get(f"/bridge/{j['id']}/{seg}")
        assert r.status == 200 and sbody[4:8] in (b"styp", b"moof") and b"moof" in sbody[:4096], sbody[:16]
        px.get("/bridge/stop?id=" + j["id"])
        r, body, _ = px.get("/bridge/start?target=av1&url=" + q(up.url("/stream.ts")))
        assert r.status == 400


def test_bridge_transcode():
    with Upstream() as up, Proxy() as px:
        r, body, _ = px.get("/bridge/start?mode=transcode&url=" + q(up.url("/clip.ts")))
        bid = json.loads(body)["id"]
        st = _poll(px, bid, lambda s: s["segments"] >= 1 or s["state"] == "failed", 40)
        assert st["state"] in ("running", "ended") and st["video"] not in ("copy", None), st
        assert st["audio"] == "aac", st


if __name__ == "__main__":
    only = sys.argv[1:]
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn) and (not only or name in only):
            t0 = time.time()
            fn()
            print(f"ok {name} ({time.time() - t0:.1f}s)")
    print("ALL PASSED")

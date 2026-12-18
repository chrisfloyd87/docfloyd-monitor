"""End-to-end tests for the Playwright site & audio monitoring bot."""

from __future__ import annotations

import csv
import io
import struct
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from monitor import detect_audio_provider, run_monitor


def _make_silent_wav(duration_sec: float = 0.25, sample_rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        num_frames = int(duration_sec * sample_rate)
        wf.writeframes(struct.pack("<" + "h" * num_frames, *([0] * num_frames)))
    return buf.getvalue()


VALID_WAV = _make_silent_wav()


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/":
            html = """<!doctype html>
<html>
<head><title>DocFloyd Test Fixture</title></head>
<body>
  <h1>DocFloyd Music &amp; Art</h1>
  <nav>
    <a href="/about">About (200)</a>
    <a href="/missing">Missing (404)</a>
    <a href="/boom">Server Error (500)</a>
    <a href="https://external.example.org/ignored">External Link</a>
  </nav>

  <section>
    <audio id="good-audio" controls preload="metadata" src="/audio/good.wav"></audio>
    <audio id="bad-audio" controls preload="metadata" src="/audio/missing.mp3"></audio>

    <iframe title="Spotify Audio Player" src="/embed/ok-player" width="320" height="152"></iframe>
    <iframe title="SoundCloud Blank Player" src="/embed/blank-player" width="0" height="0" style="width:0;height:0;border:0;"></iframe>
    <iframe title="BandLab Error Player" src="/embed/console-error-player" width="300" height="120"></iframe>
    <iframe title="YouTube Broken Embed" src="/embed/http-500-player" width="300" height="120"></iframe>
  </section>

  <script>
    fetch('/audio/extra-failed.mp3').catch(() => {});
  </script>
</body>
</html>"""
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/about":
            body = b"<html><body>About page</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/missing":
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not found")
        elif self.path == "/boom":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"Internal error")
        elif self.path == "/audio/good.wav":
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(VALID_WAV)))
            self.end_headers()
            self.wfile.write(VALID_WAV)
        elif self.path in ("/audio/missing.mp3", "/audio/extra-failed.mp3"):
            self.send_response(404)
            self.send_header("Content-Type", "audio/mpeg")
            self.end_headers()
        elif self.path in ("/embed/ok-player", "/embed/blank-player"):
            body = b"<html><body><p>Audio Embed Ready</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/embed/console-error-player":
            body = b"<html><body><script>console.error('Player init failed');</script></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/embed/http-500-player":
            self.send_response(500)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"Embed crashed")
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture(scope="module")
def fixture_url() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}/"
    server.shutdown()
    server.server_close()


def test_detect_audio_provider() -> None:
    assert detect_audio_provider("https://open.spotify.com/embed/track/123") == "spotify"
    assert detect_audio_provider("https://www.bandlab.com/embed/?id=abc") == "bandlab"
    assert detect_audio_provider("https://w.soundcloud.com/player/?url=xyz") == "soundcloud"
    assert detect_audio_provider("https://www.youtube.com/embed/dQw4w9WgXcQ") == "youtube"
    assert detect_audio_provider("https://example.com/page") is None


def test_full_site_and_audio_monitor(fixture_url: str, tmp_path: Path) -> None:
    report = run_monitor(url=fixture_url, output_dir=tmp_path, timeout_ms=15000, audio_wait_ms=4000)

    # 1. Main page status & load time
    assert report.page_ok is True
    assert report.page_status == "200"
    assert report.page_load_time_ms > 0

    # 2. Internal links (external ignored; 200 ok, 404 & 500 flagged)
    links_by_path = {Path(l.url.split("://", 1)[1].split("/", 1)[1]): l for l in report.internal_links}
    assert len(report.internal_links) == 3
    assert links_by_path[Path("about")].is_broken is False
    assert links_by_path[Path("about")].status == "200"
    assert links_by_path[Path("missing")].is_broken is True
    assert links_by_path[Path("missing")].status == "404"
    assert links_by_path[Path("boom")].is_broken is True
    assert links_by_path[Path("boom")].status == "500"

    # 3. Desktop & mobile screenshots exist and are non-empty PNGs
    desktop_file = Path(report.desktop_screenshot)
    mobile_file = Path(report.mobile_screenshot)
    assert desktop_file.is_file() and desktop_file.stat().st_size > 0
    assert mobile_file.is_file() and mobile_file.stat().st_size > 0
    assert desktop_file.parent.name == "screenshots"
    assert mobile_file.parent.name == "screenshots"

    # 4. Audio elements, iframes, and failed network audio requests
    by_suffix = {item.source_url.rsplit("/", 1)[-1]: item for item in report.audio_results}

    good_audio = by_suffix["good.wav"]
    assert good_audio.element_type == "audio"
    assert good_audio.passed is True
    assert int(good_audio.ready_state) >= 1
    assert good_audio.media_error == "null"
    assert good_audio.http_status == "200"

    bad_audio = by_suffix["missing.mp3"]
    assert bad_audio.element_type == "audio"
    assert bad_audio.passed is False
    assert bad_audio.http_status == "404"

    ok_iframe = by_suffix["ok-player"]
    assert ok_iframe.element_type == "iframe"
    assert ok_iframe.passed is True
    assert int(ok_iframe.width) > 0 and int(ok_iframe.height) > 0
    assert ok_iframe.console_errors == 0

    blank_iframe = by_suffix["blank-player"]
    assert blank_iframe.element_type == "iframe"
    assert blank_iframe.passed is False
    assert "blank dimensions" in blank_iframe.notes

    err_iframe = by_suffix["console-error-player"]
    assert err_iframe.element_type == "iframe"
    assert err_iframe.passed is False
    assert err_iframe.console_errors >= 1

    broken_iframe = by_suffix["http-500-player"]
    assert broken_iframe.element_type == "iframe"
    assert broken_iframe.passed is False
    assert broken_iframe.http_status == "500"

    extra_failed = by_suffix["extra-failed.mp3"]
    assert extra_failed.element_type == "network_request"
    assert extra_failed.passed is False
    assert extra_failed.http_status == "404"

    # 5. CSV logs exist with expected headers and rows
    site_csv = tmp_path / "site_check_log.csv"
    audio_csv = tmp_path / "audio_check_log.csv"
    assert site_csv.is_file()
    assert audio_csv.is_file()

    with site_csv.open(encoding="utf-8") as fh:
        site_rows = list(csv.DictReader(fh))
    assert len(site_rows) == 4  # 1 page + 3 internal links
    assert site_rows[0]["status"] == "200"
    assert site_rows[0]["result"] == "PASS"

    with audio_csv.open(encoding="utf-8") as fh:
        audio_rows = list(csv.DictReader(fh))
    assert len(audio_rows) == 7  # 2 audio + 4 iframes + 1 extra failed audio fetch
    assert any(r["source_url"].endswith("good.wav") and r["result"] == "PASS" for r in audio_rows)
    assert any(r["source_url"].endswith("missing.mp3") and r["result"] == "FAIL" for r in audio_rows)

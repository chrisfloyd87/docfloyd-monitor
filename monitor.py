#!/usr/bin/env python3
"""Playwright site & embedded audio player monitoring bot for docfloyd.art."""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urldefrag, urljoin, urlparse

from playwright.sync_api import (
    ConsoleMessage,
    Error as PlaywrightError,
    Page,
    Request,
    Response,
    sync_playwright,
)

DEFAULT_URL = "https://docfloyd.art"

DESKTOP_VIEWPORT = {"width": 1440, "height": 900}
MOBILE_VIEWPORT = {"width": 390, "height": 844}
MOBILE_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

AUDIO_EXTENSIONS = (
    ".mp3",
    ".wav",
    ".ogg",
    ".oga",
    ".flac",
    ".m4a",
    ".aac",
    ".opus",
    ".webm",
    ".m3u8",
    ".mpd",
)

AUDIO_EMBED_PROVIDERS: dict[str, tuple[str, ...]] = {
    "spotify": ("open.spotify.com", "spotify.com"),
    "bandlab": ("bandlab.com",),
    "soundcloud": ("soundcloud.com", "w.soundcloud.com"),
    "youtube": ("youtube.com", "youtube-nocookie.com", "youtu.be"),
    "bandcamp": ("bandcamp.com",),
    "apple_music": ("embed.music.apple.com", "music.apple.com"),
    "audiomack": ("audiomack.com",),
    "mixcloud": ("mixcloud.com",),
    "tidal": ("embed.tidal.com", "tidal.com"),
    "deezer": ("widget.deezer.com", "deezer.com"),
    "vimeo": ("player.vimeo.com",),
    "podcast": (
        "podcasters.spotify.com",
        "anchor.fm",
        "buzzsprout.com",
        "podbean.com",
        "libsyn.com",
        "transistor.fm",
        "simplecast.com",
    ),
}

AUDIO_HINT_PATTERN = re.compile(
    r"(audio|music|player|podcast|track|song|album|playlist|embed|beat|sound|spotify|bandlab|soundcloud|youtube|bandcamp)",
    re.IGNORECASE,
)

MEDIA_ERROR_NAMES = {
    1: "MEDIA_ERR_ABORTED",
    2: "MEDIA_ERR_NETWORK",
    3: "MEDIA_ERR_DECODE",
    4: "MEDIA_ERR_SRC_NOT_SUPPORTED",
}

SITE_LOG_COLUMNS = [
    "timestamp",
    "url",
    "check_type",
    "status",
    "load_time_ms",
    "result",
    "notes",
]

AUDIO_LOG_COLUMNS = [
    "timestamp",
    "page_url",
    "element_type",
    "provider",
    "source_url",
    "http_status",
    "ready_state",
    "media_error",
    "width",
    "height",
    "console_errors",
    "result",
    "notes",
]


@dataclass
class NetworkEvent:
    url: str
    resource_type: str
    content_type: str = ""
    status: int | None = None
    failed_reason: str | None = None

    @property
    def is_failure(self) -> bool:
        if self.failed_reason is not None:
            return True
        return self.status is not None and self.status >= 400

    @property
    def status_label(self) -> str:
        if self.status is not None:
            return str(self.status)
        if self.failed_reason:
            return f"FAILED ({self.failed_reason})"
        return "UNKNOWN"


@dataclass
class ConsoleErrorEvent:
    text: str
    location_url: str = ""


@dataclass
class LinkCheckResult:
    url: str
    status: str
    load_time_ms: float
    is_broken: bool
    notes: str = ""


@dataclass
class AudioCheckResult:
    element_type: str  # "audio", "iframe", "network_request"
    provider: str
    source_url: str
    http_status: str
    ready_state: str
    media_error: str
    width: str
    height: str
    console_errors: int
    passed: bool
    notes: str = ""


@dataclass
class MonitorReport:
    timestamp: str
    target_url: str
    final_url: str
    page_status: str
    page_load_time_ms: float
    page_ok: bool
    page_notes: str = ""
    desktop_screenshot: str = ""
    mobile_screenshot: str = ""
    internal_links: list[LinkCheckResult] = field(default_factory=list)
    audio_results: list[AudioCheckResult] = field(default_factory=list)
    failed_audio_requests: list[NetworkEvent] = field(default_factory=list)
    page_console_errors: list[ConsoleErrorEvent] = field(default_factory=list)


def normalize_host(host: str) -> str:
    host = (host or "").lower().strip()
    return host[4:] if host.startswith("www.") else host


def detect_audio_provider(url: str) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    for provider, domains in AUDIO_EMBED_PROVIDERS.items():
        for domain in domains:
            if host == domain or host.endswith(f".{domain}"):
                return provider
    return None


def is_audio_file_url(url: str) -> bool:
    if not url:
        return False
    path = urlparse(url).path.lower()
    return any(path.endswith(ext) for ext in AUDIO_EXTENSIONS)


def is_audio_or_embed_request(
    url: str, resource_type: str, content_type: str = "", iframe_urls: set[str] | None = None
) -> bool:
    if resource_type == "media":
        return True
    if content_type.lower().startswith("audio/") or "mpegurl" in content_type.lower():
        return True
    if is_audio_file_url(url):
        return True
    if detect_audio_provider(url) is not None:
        return True
    if iframe_urls and url in iframe_urls:
        return True
    return False


def match_network_event(
    source_url: str, events: list[NetworkEvent]
) -> NetworkEvent | None:
    if not source_url:
        return None
    clean_source, _ = urldefrag(source_url)
    exact_matches = [
        ev for ev in events if urldefrag(ev.url)[0] == clean_source
    ]
    if exact_matches:
        # Prefer a failure if one occurred, otherwise the latest status response
        failures = [ev for ev in exact_matches if ev.is_failure]
        return failures[-1] if failures else exact_matches[-1]

    # Relaxed match ignoring trailing slash
    stripped = clean_source.rstrip("/")
    relaxed = [
        ev for ev in events if urldefrag(ev.url)[0].rstrip("/") == stripped
    ]
    if relaxed:
        failures = [ev for ev in relaxed if ev.is_failure]
        return failures[-1] if failures else relaxed[-1]
    return None


def append_csv_rows(
    csv_path: Path, fieldnames: list[str], rows: list[dict[str, Any]]
) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    file_exists = csv_path.exists() and csv_path.stat().st_size > 0
    with csv_path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _extract_internal_links(page: Page, base_url: str, max_links: int) -> list[str]:
    base_host = normalize_host(urlparse(base_url).hostname or "")
    raw_hrefs: list[str] = page.eval_on_selector_all(
        "a[href]",
        "els => els.map(a => a.getAttribute('href') || '')",
    )
    seen: set[str] = set()
    internal: list[str] = []
    clean_base, _ = urldefrag(base_url)

    for href in raw_hrefs:
        href = href.strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            continue
        resolved = urljoin(base_url, href)
        resolved, _ = urldefrag(resolved)
        parsed = urlparse(resolved)
        if parsed.scheme not in ("http", "https"):
            continue
        if normalize_host(parsed.hostname or "") != base_host:
            continue
        if resolved.rstrip("/") == clean_base.rstrip("/"):
            continue
        if resolved not in seen:
            seen.add(resolved)
            internal.append(resolved)
            if len(internal) >= max_links:
                break
    return internal


def _inspect_audio_elements(
    page: Page,
    audio_wait_ms: int,
    network_events: list[NetworkEvent],
) -> list[AudioCheckResult]:
    audio_data: list[dict[str, Any]] = page.evaluate(
        """async (waitMs) => {
            const audios = Array.from(document.querySelectorAll('audio'));
            const results = [];

            for (const el of audios) {
                const sources = Array.from(el.querySelectorAll('source'))
                    .map(s => s.src || s.getAttribute('src') || '')
                    .filter(Boolean);
                const attrSrc = el.getAttribute('src') || '';
                const resolvedSrc = el.currentSrc || el.src || sources[0] || attrSrc || '';

                if (el.readyState < 1 && !el.error && resolvedSrc) {
                    await new Promise((resolve) => {
                        let done = false;
                        const finish = () => {
                            if (done) return;
                            done = true;
                            el.removeEventListener('loadedmetadata', finish);
                            el.removeEventListener('canplay', finish);
                            el.removeEventListener('error', finish);
                            clearTimeout(timer);
                            resolve();
                        };
                        const timer = setTimeout(finish, waitMs);
                        el.addEventListener('loadedmetadata', finish, { once: true });
                        el.addEventListener('canplay', finish, { once: true });
                        el.addEventListener('error', finish, { once: true });
                        try {
                            el.load();
                        } catch (e) {
                            finish();
                        }
                    });
                }

                const rect = el.getBoundingClientRect();
                const err = el.error
                    ? { code: el.error.code, message: el.error.message || '' }
                    : null;

                results.push({
                    src: el.currentSrc || el.src || resolvedSrc,
                    sources,
                    readyState: el.readyState,
                    networkState: el.networkState,
                    duration: Number.isFinite(el.duration) ? el.duration : null,
                    error: err,
                    width: Math.round(rect.width),
                    height: Math.round(rect.height),
                });
            }
            return results;
        }""",
        audio_wait_ms,
    )

    results: list[AudioCheckResult] = []
    for item in audio_data:
        source_url = item["src"] or (item["sources"][0] if item["sources"] else "")
        ready_state = int(item["readyState"])
        err_obj = item["error"]
        if err_obj:
            err_code = err_obj.get("code")
            err_name = MEDIA_ERROR_NAMES.get(err_code, f"MEDIA_ERR_{err_code}")
            err_msg = err_obj.get("message", "")
            media_error = f"{err_name}: {err_msg}".strip(": ")
        else:
            media_error = "null"

        net_ev = match_network_event(source_url, network_events)
        http_status = net_ev.status_label if net_ev else "N/A"

        issues: list[str] = []
        if not source_url:
            issues.append("missing audio src")
        if ready_state < 1:
            issues.append(f"metadata not loaded (readyState={ready_state})")
        if err_obj is not None:
            issues.append(f"media error ({media_error})")
        if net_ev and net_ev.is_failure:
            issues.append(f"network failure ({http_status})")

        passed = len(issues) == 0
        notes = "; ".join(issues) if issues else "Metadata loaded cleanly"

        results.append(
            AudioCheckResult(
                element_type="audio",
                provider=detect_audio_provider(source_url) or "html5_audio",
                source_url=source_url or "(none)",
                http_status=http_status,
                ready_state=str(ready_state),
                media_error=media_error,
                width=str(item["width"]),
                height=str(item["height"]),
                console_errors=0,
                passed=passed,
                notes=notes,
            )
        )
    return results


def _inspect_audio_iframes(
    page: Page,
    network_events: list[NetworkEvent],
    console_errors: list[ConsoleErrorEvent],
) -> tuple[list[AudioCheckResult], set[str]]:
    iframe_data: list[dict[str, Any]] = page.evaluate(
        """() => {
            return Array.from(document.querySelectorAll('iframe')).map(el => {
                const rect = el.getBoundingClientRect();
                const style = window.getComputedStyle(el);
                return {
                    src: el.src || el.getAttribute('src') || '',
                    title: el.getAttribute('title') || '',
                    id: el.id || '',
                    className: el.className || '',
                    allow: el.getAttribute('allow') || '',
                    width: Math.round(rect.width),
                    height: Math.round(rect.height),
                    display: style.display,
                    visibility: style.visibility,
                };
            });
        }"""
    )

    results: list[AudioCheckResult] = []
    audio_iframe_urls: set[str] = set()

    for item in iframe_data:
        src = item["src"].strip()
        provider = detect_audio_provider(src)
        meta_blob = " ".join(
            [src, item["title"], item["id"], str(item["className"]), item["allow"]]
        )
        is_audio_iframe = provider is not None or bool(AUDIO_HINT_PATTERN.search(meta_blob))
        if not is_audio_iframe:
            continue

        if src:
            audio_iframe_urls.add(src)
        provider_label = provider or "audio_iframe"
        net_ev = match_network_event(src, network_events)
        http_status = net_ev.status_label if net_ev else "N/A"

        # Attribute console errors belonging to this iframe (by URL, origin, or provider CDN)
        iframe_host = (urlparse(src).hostname or "").lower() if src else ""
        page_host = (urlparse(page.url).hostname or "").lower()
        clean_src, _ = urldefrag(src)
        matched_errors: list[ConsoleErrorEvent] = []
        for err in console_errors:
            loc_url = err.location_url or ""
            loc_clean, _ = urldefrag(loc_url)
            if clean_src and (
                loc_clean == clean_src
                or clean_src in loc_url
                or clean_src in err.text
            ):
                matched_errors.append(err)
            elif iframe_host and iframe_host != page_host:
                if iframe_host in loc_url.lower() or iframe_host in err.text.lower():
                    matched_errors.append(err)
                elif provider and (
                    provider.replace("_", "") in loc_url.lower()
                    or provider.replace("_", "") in err.text.lower()
                ):
                    matched_errors.append(err)

        width = int(item["width"])
        height = int(item["height"])
        issues: list[str] = []
        if not src:
            issues.append("missing iframe src")
        if width <= 0 or height <= 0:
            issues.append(f"blank dimensions ({width}x{height})")
        if item["display"] == "none" or item["visibility"] == "hidden":
            issues.append(f"hidden iframe (display={item['display']}, visibility={item['visibility']})")
        if net_ev and net_ev.is_failure:
            issues.append(f"network failure ({http_status})")
        if matched_errors:
            sample = matched_errors[0].text[:120]
            issues.append(f"{len(matched_errors)} console error(s): {sample}")

        passed = len(issues) == 0
        notes = "; ".join(issues) if issues else "Iframe loaded with valid dimensions and no console errors"

        results.append(
            AudioCheckResult(
                element_type="iframe",
                provider=provider_label,
                source_url=src or "(none)",
                http_status=http_status,
                ready_state="N/A",
                media_error="N/A",
                width=str(width),
                height=str(height),
                console_errors=len(matched_errors),
                passed=passed,
                notes=notes,
            )
        )

    return results, audio_iframe_urls


def run_monitor(
    url: str = DEFAULT_URL,
    output_dir: str | Path = ".",
    timeout_ms: int = 30000,
    audio_wait_ms: int = 5000,
    max_links: int = 100,
) -> MonitorReport:
    out_path = Path(output_dir).resolve()
    screenshots_dir = out_path / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc)
    iso_timestamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    file_timestamp = now.strftime("%Y%m%d_%H%M%S")

    report = MonitorReport(
        timestamp=iso_timestamp,
        target_url=url,
        final_url=url,
        page_status="ERROR",
        page_load_time_ms=0.0,
        page_ok=False,
    )

    network_events: list[NetworkEvent] = []
    console_errors: list[ConsoleErrorEvent] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        # --- 1. Desktop Pass (Load, Links, Audio/Embeds, Desktop Screenshot) ---
        desktop_ctx = browser.new_context(viewport=DESKTOP_VIEWPORT)
        page = desktop_ctx.new_page()

        def on_response(response: Response) -> None:
            try:
                content_type = response.headers.get("content-type", "")
            except Exception:
                content_type = ""
            network_events.append(
                NetworkEvent(
                    url=response.url,
                    resource_type=response.request.resource_type,
                    content_type=content_type,
                    status=response.status,
                )
            )

        def on_request_failed(request: Request) -> None:
            failure_text = request.failure or "aborted"
            network_events.append(
                NetworkEvent(
                    url=request.url,
                    resource_type=request.resource_type,
                    failed_reason=str(failure_text),
                )
            )

        def on_console(msg: ConsoleMessage) -> None:
            if msg.type == "error":
                loc = msg.location or {}
                console_errors.append(
                    ConsoleErrorEvent(
                        text=msg.text,
                        location_url=str(loc.get("url", "")),
                    )
                )

        def on_page_error(exc: Exception) -> None:
            stack = getattr(exc, "stack", "") or ""
            console_errors.append(
                ConsoleErrorEvent(
                    text=str(exc),
                    location_url=stack or page.url,
                )
            )

        page.on("response", on_response)
        page.on("requestfailed", on_request_failed)
        page.on("console", on_console)
        page.on("pageerror", on_page_error)

        start = time.perf_counter()
        nav_succeeded = False
        try:
            response = page.goto(url, wait_until="load", timeout=timeout_ms)
            # Give embeds / async audio players a brief settle window
            try:
                page.wait_for_load_state("networkidle", timeout=min(5000, timeout_ms))
            except PlaywrightError:
                pass
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            report.page_load_time_ms = elapsed_ms
            report.final_url = page.url

            if response is not None:
                report.page_status = str(response.status)
                report.page_ok = response.status == 200
                if not report.page_ok:
                    report.page_notes = f"Expected HTTP 200, received HTTP {response.status}"
                else:
                    report.page_notes = "Page loaded with HTTP 200"
            else:
                report.page_status = "NO_RESPONSE"
                report.page_ok = False
                report.page_notes = "Navigation returned no HTTP response"
            nav_succeeded = True
        except PlaywrightError as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            report.page_load_time_ms = elapsed_ms
            first_line = str(exc).splitlines()[0]
            report.page_status = "ERROR"
            report.page_ok = False
            report.page_notes = first_line

        # Desktop screenshot (captured even on error page if browser rendered one)
        desktop_shot_path = screenshots_dir / f"desktop_{file_timestamp}.png"
        try:
            page.screenshot(path=str(desktop_shot_path), full_page=True)
            report.desktop_screenshot = str(desktop_shot_path)
        except PlaywrightError as exc:
            report.page_notes = f"{report.page_notes}; desktop screenshot failed: {exc}".strip("; ")

        if nav_succeeded:
            # --- 2. Check Internal Links ---
            internal_urls = _extract_internal_links(page, report.final_url, max_links=max_links)
            for link_url in internal_urls:
                link_start = time.perf_counter()
                try:
                    resp = desktop_ctx.request.get(
                        link_url, timeout=timeout_ms, fail_on_status_code=False
                    )
                    link_ms = round((time.perf_counter() - link_start) * 1000, 2)
                    status_code = resp.status
                    is_broken = status_code >= 400
                    notes = f"Broken link (HTTP {status_code})" if is_broken else "OK"
                    report.internal_links.append(
                        LinkCheckResult(
                            url=link_url,
                            status=str(status_code),
                            load_time_ms=link_ms,
                            is_broken=is_broken,
                            notes=notes,
                        )
                    )
                except PlaywrightError as exc:
                    link_ms = round((time.perf_counter() - link_start) * 1000, 2)
                    err_line = str(exc).splitlines()[0]
                    report.internal_links.append(
                        LinkCheckResult(
                            url=link_url,
                            status="ERROR",
                            load_time_ms=link_ms,
                            is_broken=True,
                            notes=f"Request failed: {err_line}",
                        )
                    )

            # --- 3. Check Audio Elements & Audio Iframes ---
            audio_tag_results = _inspect_audio_elements(
                page, audio_wait_ms=audio_wait_ms, network_events=network_events
            )
            iframe_results, audio_iframe_urls = _inspect_audio_iframes(
                page, network_events=network_events, console_errors=console_errors
            )

            report.audio_results.extend(audio_tag_results)
            report.audio_results.extend(iframe_results)

            # Track all failed audio/embed network requests
            logged_urls = {
                urldefrag(r.source_url)[0].rstrip("/")
                for r in report.audio_results
                if r.source_url and r.source_url != "(none)"
            }
            seen_failed_net: set[str] = set()
            for ev in network_events:
                if ev.is_failure and is_audio_or_embed_request(
                    ev.url, ev.resource_type, ev.content_type, audio_iframe_urls
                ):
                    report.failed_audio_requests.append(ev)
                    norm_ev_url = urldefrag(ev.url)[0].rstrip("/")
                    if norm_ev_url not in logged_urls and norm_ev_url not in seen_failed_net:
                        seen_failed_net.add(norm_ev_url)
                        report.audio_results.append(
                            AudioCheckResult(
                                element_type="network_request",
                                provider=detect_audio_provider(ev.url) or "audio_network",
                                source_url=ev.url,
                                http_status=ev.status_label,
                                ready_state="N/A",
                                media_error="N/A",
                                width="N/A",
                                height="N/A",
                                console_errors=0,
                                passed=False,
                                notes=f"Failed audio/embed network request ({ev.status_label})",
                            )
                        )

        report.page_console_errors = console_errors
        desktop_ctx.close()

        # --- 4. Mobile Pass (Mobile Screenshot) ---
        mobile_ctx = browser.new_context(
            viewport=MOBILE_VIEWPORT,
            user_agent=MOBILE_USER_AGENT,
            is_mobile=True,
            has_touch=True,
        )
        mobile_page = mobile_ctx.new_page()
        try:
            mobile_page.goto(url, wait_until="load", timeout=timeout_ms)
            try:
                mobile_page.wait_for_load_state("networkidle", timeout=min(3000, timeout_ms))
            except PlaywrightError:
                pass
        except PlaywrightError:
            pass

        mobile_shot_path = screenshots_dir / f"mobile_{file_timestamp}.png"
        try:
            mobile_page.screenshot(path=str(mobile_shot_path), full_page=True)
            report.mobile_screenshot = str(mobile_shot_path)
        except PlaywrightError as exc:
            report.page_notes = f"{report.page_notes}; mobile screenshot failed: {exc}".strip("; ")
        mobile_ctx.close()
        browser.close()

    # --- 5. Write site_check_log.csv ---
    site_rows: list[dict[str, Any]] = [
        {
            "timestamp": report.timestamp,
            "url": report.target_url,
            "check_type": "page",
            "status": report.page_status,
            "load_time_ms": report.page_load_time_ms,
            "result": "PASS" if report.page_ok else "FAIL",
            "notes": report.page_notes,
        }
    ]
    for link in report.internal_links:
        site_rows.append(
            {
                "timestamp": report.timestamp,
                "url": link.url,
                "check_type": "internal_link",
                "status": link.status,
                "load_time_ms": link.load_time_ms,
                "result": "FAIL" if link.is_broken else "PASS",
                "notes": link.notes,
            }
        )
    append_csv_rows(out_path / "site_check_log.csv", SITE_LOG_COLUMNS, site_rows)

    # --- 6. Write audio_check_log.csv ---
    audio_rows: list[dict[str, Any]] = [
        {
            "timestamp": report.timestamp,
            "page_url": report.final_url,
            "element_type": item.element_type,
            "provider": item.provider,
            "source_url": item.source_url,
            "http_status": item.http_status,
            "ready_state": item.ready_state,
            "media_error": item.media_error,
            "width": item.width,
            "height": item.height,
            "console_errors": item.console_errors,
            "result": "PASS" if item.passed else "FAIL",
            "notes": item.notes,
        }
        for item in report.audio_results
    ]
    append_csv_rows(out_path / "audio_check_log.csv", AUDIO_LOG_COLUMNS, audio_rows)

    return report


def print_summary(report: MonitorReport, output_dir: Path) -> None:
    broken_links = [l for l in report.internal_links if l.is_broken]
    audio_passed = [a for a in report.audio_results if a.passed]
    audio_failed = [a for a in report.audio_results if not a.passed]

    print("=" * 72)
    print(f"SITE MONITOR SUMMARY  ({report.timestamp})")
    print("=" * 72)
    print(f"Target URL        : {report.target_url}")
    print(f"HTTP Status       : {report.page_status} ({'PASS' if report.page_ok else 'FAIL'})")
    print(f"Load Time         : {report.page_load_time_ms:.2f} ms")
    if report.page_notes:
        print(f"Notes             : {report.page_notes}")
    print(f"Desktop Screenshot: {report.desktop_screenshot or 'N/A'}")
    print(f"Mobile Screenshot : {report.mobile_screenshot or 'N/A'}")
    print(
        f"Internal Links    : {len(report.internal_links)} checked, "
        f"{len(broken_links)} broken"
    )
    for b in broken_links:
        print(f"  [BROKEN] {b.status} | {b.url} ({b.load_time_ms:.1f} ms) - {b.notes}")

    print("-" * 72)
    print("AUDIO PLAYER & EMBED SUMMARY")
    print("-" * 72)
    print(
        f"Audio Items Found : {len(report.audio_results)} "
        f"({len(audio_passed)} PASS, {len(audio_failed)} FAIL)"
    )
    print(f"Failed Audio Reqs : {len(report.failed_audio_requests)}")
    if not report.audio_results:
        print("  (No <audio> tags or audio <iframe> embeds detected on page.)")
    for item in report.audio_results:
        badge = "PASS" if item.passed else "FAIL"
        dims = (
            f"{item.width}x{item.height}"
            if item.width != "N/A" and item.height != "N/A"
            else "N/A"
        )
        print(
            f"  [{badge}] {item.element_type:<15} | {item.provider:<12} | "
            f"HTTP {item.http_status:<10} | dims={dims:<9} | {item.source_url}"
        )
        if item.notes:
            print(f"         -> {item.notes}")

    print("-" * 72)
    print(f"Site Log CSV      : {output_dir / 'site_check_log.csv'}")
    print(f"Audio Log CSV     : {output_dir / 'audio_check_log.csv'}")
    print("=" * 72)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Monitor site health, internal links, screenshots, and embedded audio players."
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"Target URL to monitor (default: {DEFAULT_URL})",
    )
    parser.add_argument(
        "--output-dir",
        default=str(Path(__file__).resolve().parent),
        help="Directory for screenshots/, site_check_log.csv, and audio_check_log.csv",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=30000,
        help="Navigation and link check timeout in milliseconds (default: 30000)",
    )
    parser.add_argument(
        "--audio-wait",
        type=int,
        default=5000,
        help="Max wait for HTML5 <audio> metadata in milliseconds (default: 5000)",
    )
    parser.add_argument(
        "--max-links",
        type=int,
        default=100,
        help="Maximum internal links to check per run (default: 100)",
    )
    args = parser.parse_args(argv)

    out_dir = Path(args.output_dir).resolve()
    report = run_monitor(
        url=args.url,
        output_dir=out_dir,
        timeout_ms=args.timeout,
        audio_wait_ms=args.audio_wait,
        max_links=args.max_links,
    )
    print_summary(report, out_dir)

    has_broken_links = any(l.is_broken for l in report.internal_links)
    has_audio_failures = any(not a.passed for a in report.audio_results)
    if not report.page_ok or has_broken_links or has_audio_failures:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

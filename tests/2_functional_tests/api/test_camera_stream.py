"""Tests for CameraStreamProxy (single-upstream fan-out) and camera routes."""

from __future__ import annotations

import asyncio
from typing import ClassVar

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.api.routes import camera as camera_route
from src.core.camera_stream import CameraStreamProxy, _format_mjpeg_part, _MjpegFrameParser


def _mjpeg_part(
    jpeg: bytes,
    *,
    boundary: bytes = b"frame",
    include_content_length: bool = True,
) -> bytes:
    header = b"--" + boundary + b"\r\nContent-Type: image/jpeg\r\n"
    if include_content_length:
        header += b"Content-Length: " + str(len(jpeg)).encode("ascii") + b"\r\n"
    return header + b"\r\n" + jpeg + b"\r\n"


_JPEG_1 = b"\xff\xd8frame1\xff\xd9"
_JPEG_2 = b"\xff\xd8frame2\xff\xd9"
_JPEG_3 = b"\xff\xd8frame3\xff\xd9"


async def test_cancel_during_camera_startup_releases_subscription():
    proxy = CameraStreamProxy("http://fake/stream", startup_wait_sec=10)
    started = asyncio.Event()

    async def upstream():
        started.set()
        await asyncio.Event().wait()

    proxy._run_upstream = upstream
    opening = asyncio.create_task(proxy.open_subscription())
    await started.wait()
    opening.cancel()
    await asyncio.gather(opening, return_exceptions=True)
    try:
        assert proxy.viewer_count == 0
        assert proxy._upstream_task is None
    finally:
        await proxy.aclose()


async def test_camera_shutdown_ends_full_subscriber_queue():
    proxy = CameraStreamProxy("http://fake/stream", subscriber_queue_size=1)
    queue = asyncio.Queue(maxsize=1)
    queue.put_nowait(b"old frame")
    proxy._subscribers.add(queue)
    proxy._broadcast_end()
    chunks = []

    async def consume():
        async for chunk in proxy.stream_queue(queue):
            chunks.append(chunk)

    await asyncio.wait_for(consume(), 0.1)
    assert proxy.viewer_count == 0


async def test_camera_new_subscriber_waits_for_old_upstream_close():
    proxy = CameraStreamProxy("http://fake/stream", startup_wait_sec=0.2)
    closing, release = asyncio.Event(), asyncio.Event()
    starts = []

    async def upstream():
        starts.append(1)
        proxy._content_type_ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()
            proxy._broadcast_end()

    proxy._run_upstream = upstream
    old_queue = await proxy.open_subscription()
    removing = asyncio.create_task(proxy._remove_subscriber(old_queue))
    await closing.wait()
    opening = asyncio.create_task(proxy.open_subscription())
    await asyncio.sleep(0.01)
    try:
        assert len(starts) == 1
        release.set()
        await removing
        new_queue = await opening
        assert new_queue.empty()
        assert len(starts) == 2
    finally:
        release.set()
        await asyncio.gather(removing, opening, return_exceptions=True)
        await proxy.aclose()


class _FakeResponse:
    """Mimics an httpx streaming response over a fixed set of byte chunks."""

    def __init__(self, chunks, content_type="multipart/x-mixed-replace; boundary=frame"):
        self._chunks = chunks
        self.headers = {"content-type": content_type}

    def raise_for_status(self):
        pass

    async def aiter_bytes(self, chunk_size):
        for chunk in self._chunks:
            yield chunk
            await asyncio.sleep(0)


class _FakeStreamCtx:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc):
        return False


class _FakeAsyncClient:
    """Drop-in replacement for httpx.AsyncClient used by CameraStreamProxy."""

    chunks: ClassVar[list[bytes]] = [
        _mjpeg_part(_JPEG_1),
        _mjpeg_part(_JPEG_2),
        _mjpeg_part(_JPEG_3),
    ]
    content_type: ClassVar[str] = "multipart/x-mixed-replace; boundary=frame"

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url):
        return _FakeStreamCtx(_FakeResponse(self.chunks, content_type=self.content_type))


@pytest.fixture(autouse=True)
def _patch_httpx(monkeypatch):
    monkeypatch.setattr("src.core.camera_stream.httpx.AsyncClient", _FakeAsyncClient)


async def _collect(proxy: CameraStreamProxy, queue, n: int):
    chunks = []
    async for chunk in proxy.stream_queue(queue):
        chunks.append(chunk)
        if len(chunks) >= n:
            break
    return chunks


async def test_single_subscriber_receives_frames():
    proxy = CameraStreamProxy("http://fake/stream", reconnect_interval_sec=0.05, startup_wait_sec=1.0)
    try:
        queue = await proxy.open_subscription()
        assert proxy.viewer_count == 1
        assert proxy.content_type == "multipart/x-mixed-replace; boundary=frame"

        chunks = await asyncio.wait_for(_collect(proxy, queue, 3), timeout=2)
        assert chunks == [
            _format_mjpeg_part(_JPEG_1),
            _format_mjpeg_part(_JPEG_2),
            _format_mjpeg_part(_JPEG_3),
        ]
    finally:
        await proxy.aclose()


async def test_multiple_subscribers_fan_out_from_single_upstream():
    proxy = CameraStreamProxy("http://fake/stream", reconnect_interval_sec=0.05, startup_wait_sec=1.0)
    try:
        q1 = await proxy.open_subscription()
        q2 = await proxy.open_subscription()
        assert proxy.viewer_count == 2

        c1, c2 = await asyncio.gather(
            asyncio.wait_for(_collect(proxy, q1, 3), timeout=2),
            asyncio.wait_for(_collect(proxy, q2, 3), timeout=2),
        )
        valid_frames = {
            _format_mjpeg_part(_JPEG_1),
            _format_mjpeg_part(_JPEG_2),
            _format_mjpeg_part(_JPEG_3),
        }
        # Both viewers share the same single upstream connection (fan-out), so each
        # must observe 3 valid complete MJPEG parts — never torn mid-frame chunks.
        assert len(c1) == 3 and set(c1) <= valid_frames
        assert len(c2) == 3 and set(c2) <= valid_frames
    finally:
        await proxy.aclose()


def test_mjpeg_parser_reconstructs_frames_split_across_small_chunks():
    # Upstream uses a non-default boundary and includes an embedded EXIF thumbnail EOI
    # inside frame 1 — Content-Length must keep frame 1 intact.
    jpeg_with_exif_eoi = b"\xff\xd8\xff\xe1\xff\xd8thumb\xff\xd9main_body\xff\xd9"
    raw_stream = (
        b"preamble noise"
        + _mjpeg_part(jpeg_with_exif_eoi, boundary=b"boundarydonotcross")
        + _mjpeg_part(_JPEG_2, boundary=b"boundarydonotcross")
    )
    parser = _MjpegFrameParser('multipart/x-mixed-replace; boundary="--boundarydonotcross"')

    extracted: list[bytes] = []
    for i in range(0, len(raw_stream), 7):
        extracted.extend(parser.feed(raw_stream[i : i + 7]))

    assert extracted == [jpeg_with_exif_eoi, _JPEG_2]


def test_mjpeg_parser_handles_missing_content_length_and_raw_jpeg_fallback():
    no_cl_stream = (
        _mjpeg_part(_JPEG_1, boundary=b"cam", include_content_length=False)
        + _mjpeg_part(_JPEG_2, boundary=b"cam", include_content_length=False)
        + b"--cam--"
    )
    multipart_parser = _MjpegFrameParser("multipart/x-mixed-replace; boundary=cam")
    assert multipart_parser.feed(no_cl_stream) == [_JPEG_1, _JPEG_2]

    raw_parser = _MjpegFrameParser("image/jpeg")
    assert raw_parser.feed(b"junk" + _JPEG_1[:5]) == []
    assert raw_parser.feed(_JPEG_1[5:] + _JPEG_2) == [_JPEG_1, _JPEG_2]


async def test_slow_subscriber_drops_whole_frames_without_corruption():
    proxy = CameraStreamProxy("http://fake/stream", subscriber_queue_size=1)
    q = asyncio.Queue(maxsize=1)
    proxy._subscribers.add(q)

    part1 = _format_mjpeg_part(_JPEG_1)
    part2 = _format_mjpeg_part(_JPEG_2)
    proxy._broadcast(part1)
    proxy._broadcast(part2)

    assert q.get_nowait() == part2
    assert proxy._dropped_frame_count == 1


async def test_late_subscriber_seeded_with_latest_complete_frame():
    proxy = CameraStreamProxy("http://fake/stream", startup_wait_sec=0.5)
    proxy._connected = True
    proxy._latest_frame = _format_mjpeg_part(_JPEG_2)
    proxy._content_type_ready.set()
    proxy._upstream_task = asyncio.create_task(asyncio.Event().wait())
    try:
        q = await proxy.open_subscription()
        assert q.get_nowait() == _format_mjpeg_part(_JPEG_2)
    finally:
        await proxy.aclose()


async def test_last_error_clears_when_last_viewer_unsubscribes():
    proxy = CameraStreamProxy("http://fake/stream", startup_wait_sec=0.2)
    proxy._last_error = "transient upstream timeout"
    proxy._content_type_ready.set()
    proxy._upstream_task = asyncio.create_task(asyncio.Event().wait())
    q = await proxy.open_subscription()
    await proxy.close_subscription(q)
    assert proxy.viewer_count == 0
    assert proxy.last_error is None


async def test_camera_stream_route_sets_no_cache_headers_and_cleans_up():
    app = FastAPI()
    app.include_router(camera_route.router, prefix="/api/camera")
    proxy = CameraStreamProxy("http://fake/stream", reconnect_interval_sec=0.05, startup_wait_sec=1.0)
    app.state.camera_proxy = proxy

    start_msg: dict | None = None
    body_chunks: list[bytes] = []
    disconnect_event = asyncio.Event()

    async def receive():
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal start_msg
        if message["type"] == "http.response.start":
            start_msg = message
        elif message["type"] == "http.response.body" and message.get("body"):
            body_chunks.append(message["body"])
            disconnect_event.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/camera/stream",
        "raw_path": b"/api/camera/stream",
        "query_string": b"",
        "headers": [],
    }

    try:
        await asyncio.wait_for(app(scope, receive, send), timeout=2)
        assert start_msg is not None
        assert start_msg["status"] == 200
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start_msg["headers"]}
        assert headers["content-type"] == "multipart/x-mixed-replace; boundary=frame"
        assert "no-store" in headers["cache-control"]
        assert "no-cache" in headers["cache-control"]
        assert headers["pragma"] == "no-cache"
        assert headers["expires"] == "0"
        assert headers["x-accel-buffering"] == "no"

        assert body_chunks
        assert body_chunks[0].startswith(b"--frame\r\nContent-Type: image/jpeg\r\n")
        assert _JPEG_1 in body_chunks[0]
        assert proxy.viewer_count == 0
    finally:
        await proxy.aclose()


async def test_camera_stream_route_cleans_up_if_client_already_disconnected():
    app = FastAPI()
    app.include_router(camera_route.router, prefix="/api/camera")
    proxy = CameraStreamProxy("http://fake/stream", reconnect_interval_sec=0.05, startup_wait_sec=1.0)
    app.state.camera_proxy = proxy

    sent: list[dict] = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/camera/stream",
        "raw_path": b"/api/camera/stream",
        "query_string": b"",
        "headers": [],
    }

    try:
        await asyncio.wait_for(app(scope, receive, send), timeout=2)
        assert proxy.viewer_count == 0
    finally:
        await proxy.aclose()


async def test_viewer_count_decrements_on_unsubscribe():
    proxy = CameraStreamProxy("http://fake/stream", reconnect_interval_sec=0.05, startup_wait_sec=1.0)
    try:
        queue = await proxy.open_subscription()
        assert proxy.viewer_count == 1
        await proxy._remove_subscriber(queue)
        assert proxy.viewer_count == 0
    finally:
        await proxy.aclose()


def test_track_fps_counts_jpeg_eoi_markers_and_logs(caplog):
    proxy = CameraStreamProxy("http://fake/stream", fps_log_interval_sec=0.0)
    proxy._fps_window_start -= 1.0  # force elapsed > 0 so fps computation doesn't divide by ~0

    with caplog.at_level("INFO", logger="src.core.camera_stream"):
        # 2 full frames in one chunk
        proxy._track_fps(b"\xff\xd8...\xff\xd9\xff\xd8...\xff\xd9")

    assert proxy.fps > 0
    assert any("Camera upstream FPS" in r.message for r in caplog.records)


def test_track_fps_detects_marker_split_across_chunks():
    proxy = CameraStreamProxy("http://fake/stream", fps_log_interval_sec=100.0)
    # marker 0xFF 0xD9 split across two consecutive chunks
    proxy._track_fps(b"\xff\xd8...\xff")
    proxy._track_fps(b"\xd9\xff\xd8...")
    assert proxy._frame_count == 1


async def test_camera_status_route_reports_viewer_count():
    app = FastAPI()
    app.include_router(camera_route.router, prefix="/api/camera")

    class _FakeProxy:
        stream_url = "http://192.168.2.119:8080/stream"
        connected = True
        viewer_count = 2
        last_error = None

    app.state.camera_proxy = _FakeProxy()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.get("/api/camera/status")

    assert resp.status_code == 200
    data = resp.json()
    assert data["viewer_count"] == 2
    assert data["connected"] is True
    assert data["stream_url"] == "http://192.168.2.119:8080/stream"


async def test_camera_status_route_503_when_not_configured():
    app = FastAPI()
    app.include_router(camera_route.router, prefix="/api/camera")
    app.state.camera_proxy = None

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.get("/api/camera/status")

    assert resp.status_code == 503

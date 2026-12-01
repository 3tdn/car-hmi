"""Proxy MJPEG camera stream — use a single upstream connection and fan-out to many clients.

Context
-------
The camera (via CarPC) streams MJPEG from a fixed URL, for example::

    http://192.168.2.119:8080/stream

The upstream MJPG server allows only **ONE simultaneous connection** — there is
mutex behavior on the source server, so if two clients open direct connections
to the camera, the second one is rejected or hangs.

Meanwhile, the HMI must allow many end devices (each device is one user) to view
the stream at the same time. Solution: CarPC (backend) opens **exactly one**
connection to the camera, parses complete JPEG frames from the MJPEG upstream,
re-frames each frame with a canonical multipart boundary, and fans out complete
frames to all connected clients over HTTP.

`CameraStreamProxy` is responsible for:
    * Opening/maintaining a single upstream connection (start when the first client arrives,
      stop when the last client leaves).
    * Automatically reconnecting when the upstream fails or drops.
    * Extracting complete JPEG frames and broadcasting whole multipart parts so slow
      Wi-Fi clients only drop whole stale frames (reducing FPS cleanly) and never receive
      corrupted/half-torn JPEGs or broken boundaries.
    * Seeding newly joined clients with the latest complete frame when available so they
      start on a clean frame boundary immediately.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator

import httpx

logger = logging.getLogger(__name__)

_OUTBOUND_BOUNDARY = b"frame"
_DEFAULT_CONTENT_TYPE = "multipart/x-mixed-replace; boundary=frame"
_JPEG_SOI_MARKER = b"\xff\xd8"
_JPEG_EOI_MARKER = b"\xff\xd9"  # JPEG End-Of-Image marker
_MAX_FRAME_BYTES = 10 * 1024 * 1024  # 10 MiB safety cap per single JPEG frame
_MAX_PART_HEADER_BYTES = 16 * 1024
_MAX_SUBSCRIBER_FRAME_QUEUE = 4


def _extract_boundary(content_type: str) -> bytes | None:
    """Extract the multipart boundary token from an HTTP Content-Type header."""
    for part in content_type.split(";")[1:]:
        key, sep, value = part.partition("=")
        if not sep or key.strip().lower() != "boundary":
            continue
        token = value.strip().strip('"').strip()
        if token.startswith("--"):
            token = token[2:]
        if token:
            return token.encode("latin-1", errors="ignore")
    return None


def _format_mjpeg_part(frame: bytes) -> bytes:
    """Wrap one complete JPEG payload into a canonical multipart/x-mixed-replace part."""
    return (
        b"--"
        + _OUTBOUND_BOUNDARY
        + b"\r\nContent-Type: image/jpeg\r\nContent-Length: "
        + str(len(frame)).encode("ascii")
        + b"\r\n\r\n"
        + frame
        + b"\r\n"
    )


def _parse_content_length(raw_headers: bytes) -> int | None:
    """Return a valid positive Content-Length from part headers, or None."""
    for line in raw_headers.split(b"\n"):
        key, sep, value = line.strip(b"\r").partition(b":")
        if not sep or key.strip().lower() != b"content-length":
            continue
        raw_val = value.strip()
        if raw_val.isdigit():
            length = int(raw_val)
            if 0 <= length <= _MAX_FRAME_BYTES:
                return length
        return None
    return None


class _MjpegFrameParser:
    """Incremental parser that extracts complete frames from an MJPEG byte stream.

    When the upstream Content-Type specifies a multipart boundary, frames are extracted
    using the boundary + Content-Length (preferred, immune to EXIF thumbnail EOI markers)
    or boundary-to-boundary framing. When no boundary is present, falls back to raw
    JPEG SOI (0xFFD8) .. EOI (0xFFD9) extraction.
    """

    def __init__(self, content_type: str) -> None:
        boundary = _extract_boundary(content_type)
        self._delimiter: bytes | None = (b"--" + boundary) if boundary else None
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        if not chunk:
            return []
        self._buf.extend(chunk)
        if self._delimiter is not None:
            return self._drain_multipart()
        return self._drain_raw_jpeg()

    def _drain_multipart(self) -> list[bytes]:
        assert self._delimiter is not None
        delim = self._delimiter
        delim_len = len(delim)
        frames: list[bytes] = []

        while True:
            start = self._buf.find(delim)
            if start == -1:
                if len(self._buf) > delim_len:
                    del self._buf[:-delim_len]
                break
            if start > 0:
                del self._buf[:start]

            if len(self._buf) < delim_len + 2:
                break

            # Closing boundary marker (e.g. --frame--)
            if self._buf[delim_len : delim_len + 2] == b"--":
                del self._buf[: delim_len + 2]
                continue

            line_end = self._buf.find(b"\n", delim_len)
            if line_end == -1:
                if len(self._buf) > _MAX_PART_HEADER_BYTES:
                    del self._buf[:delim_len]
                    continue
                break

            headers_start = line_end + 1
            rn = self._buf.find(b"\r\n\r\n", max(0, line_end - 1))
            nn = self._buf.find(b"\n\n", line_end)

            if rn != -1 and (nn == -1 or rn < nn):
                header_end = rn
                body_start = rn + 4
            elif nn != -1:
                header_end = nn
                body_start = nn + 2
            else:
                if len(self._buf) > _MAX_PART_HEADER_BYTES:
                    del self._buf[:delim_len]
                    continue
                break

            raw_headers = bytes(self._buf[headers_start:header_end])
            content_length = _parse_content_length(raw_headers)

            if content_length is not None:
                if content_length == 0:
                    del self._buf[:body_start]
                    continue
                frame_end = body_start + content_length
                if len(self._buf) < frame_end:
                    break
                frame = bytes(self._buf[body_start:frame_end])
                del self._buf[:frame_end]
                frames.append(frame)
                continue

            next_delim = self._buf.find(delim, body_start)
            if next_delim == -1:
                if len(self._buf) - body_start > _MAX_FRAME_BYTES:
                    del self._buf[:-delim_len]
                break

            body = self._buf[body_start:next_delim]
            if body.endswith(b"\r\n"):
                body = body[:-2]
            elif body.endswith(b"\n"):
                body = body[:-1]
            del self._buf[:next_delim]
            if body:
                frames.append(bytes(body))

        return frames

    def _drain_raw_jpeg(self) -> list[bytes]:
        frames: list[bytes] = []
        while True:
            soi = self._buf.find(_JPEG_SOI_MARKER)
            if soi == -1:
                if len(self._buf) > 1:
                    del self._buf[:-1]
                break
            if soi > 0:
                del self._buf[:soi]

            eoi = self._buf.find(_JPEG_EOI_MARKER, 2)
            if eoi == -1:
                if len(self._buf) > _MAX_FRAME_BYTES:
                    self._buf.clear()
                break

            frame_end = eoi + 2
            frames.append(bytes(self._buf[:frame_end]))
            del self._buf[:frame_end]

        return frames


class CameraStreamProxy:
    """Manage one upstream MJPEG connection and fan out complete frames to many subscribers."""

    def __init__(
        self,
        stream_url: str,
        *,
        reconnect_interval_sec: float = 3.0,
        connect_timeout_sec: float = 5.0,
        read_timeout_sec: float = 10.0,
        chunk_size: int = 4096,
        subscriber_queue_size: int = _MAX_SUBSCRIBER_FRAME_QUEUE,
        startup_wait_sec: float = 5.0,
        fps_log_interval_sec: float = 5.0,
    ) -> None:
        self.stream_url = stream_url
        self._reconnect_interval_sec = reconnect_interval_sec
        self._connect_timeout_sec = connect_timeout_sec
        self._read_timeout_sec = read_timeout_sec
        self._chunk_size = chunk_size
        # Cap per-subscriber frame queue depth so legacy chunk-oriented configs (e.g. 64)
        # cannot buffer seconds of full JPEG frames and waste RAM on slow Wi-Fi clients.
        self._subscriber_queue_size = max(
            1, min(int(subscriber_queue_size), _MAX_SUBSCRIBER_FRAME_QUEUE)
        )
        self._startup_wait_sec = startup_wait_sec
        self._fps_log_interval_sec = fps_log_interval_sec

        self._subscribers: set[asyncio.Queue[bytes | None]] = set()
        self._lock = asyncio.Lock()
        self._upstream_task: asyncio.Task | None = None
        self._content_type = _DEFAULT_CONTENT_TYPE
        self._content_type_ready = asyncio.Event()
        self._connected = False
        self._last_error: str | None = None
        self._stopping = False
        self._latest_frame: bytes | None = None

        # FPS tracking — updated from parsed upstream frames (and `_track_fps` helper).
        self._fps: float = 0.0
        self._frame_count = 0
        self._dropped_frame_count = 0
        self._fps_window_start = time.monotonic()
        self._prev_chunk_last_byte = b""

    # ── Status ─────────────────────────────────────────────────────────
    @property
    def viewer_count(self) -> int:
        return len(self._subscribers)

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def content_type(self) -> str:
        return self._content_type

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def fps(self) -> float:
        """Approximate upstream FPS, recalculated every `fps_log_interval_sec` seconds."""
        return self._fps

    # ── Public route API ─────────────────────────────────────────────
    async def open_subscription(self) -> asyncio.Queue[bytes | None]:
        """Register a new client; start the upstream if needed and then return the queue.

        If the upstream is already connected and has a cached latest frame, seed the
        queue with that complete frame so the client starts cleanly on a frame boundary.
        """
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=self._subscriber_queue_size)
        async with self._lock:
            if self._connected and self._latest_frame is not None:
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(self._latest_frame)
            self._subscribers.add(queue)
            if self._upstream_task is None or self._upstream_task.done():
                self._stopping = False
                self._content_type_ready.clear()
                self._upstream_task = asyncio.create_task(
                    self._run_upstream(), name="camera-upstream"
                )

        try:
            await asyncio.wait_for(self._content_type_ready.wait(), timeout=self._startup_wait_sec)
        except TimeoutError:
            logger.debug("Camera upstream not ready within startup timeout; continuing stream")
        except asyncio.CancelledError:
            await self._remove_subscriber(queue)
            raise
        return queue

    async def close_subscription(self, queue: asyncio.Queue[bytes | None]) -> None:
        """Unregister a client queue if it will not be consumed by `stream_queue`."""
        await self._remove_subscriber(queue)

    async def stream_queue(self, queue: asyncio.Queue[bytes | None]) -> AsyncIterator[bytes]:
        """Async generator that emits complete MJPEG parts to a subscribed client."""
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:  # sentinel — upstream has stopped
                    break
                yield chunk
        finally:
            await self._remove_subscriber(queue)

    async def aclose(self) -> None:
        """Stop the upstream task completely — called on application shutdown."""
        async with self._lock:
            await self._stop_upstream()

    # ── Internal helpers ─────────────────────────────────────────────────────
    async def _remove_subscriber(self, queue: asyncio.Queue[bytes | None]) -> None:
        async with self._lock:
            self._subscribers.discard(queue)
            if not self._subscribers and self._upstream_task is not None:
                await self._stop_upstream()

    async def _stop_upstream(self) -> None:
        """Called under the lock so a replacement waits for upstream cleanup."""
        self._stopping = True
        task = self._upstream_task
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            self._upstream_task = None
        self._latest_frame = None
        if not self._subscribers:
            self._last_error = None
        self._broadcast_end()

    def _broadcast(self, framed_part: bytes) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(framed_part)
            except asyncio.QueueFull:
                # Slow client: drop the oldest complete frame and enqueue the freshest one
                # so the client smoothly reduces FPS without corrupting JPEG/boundary framing.
                with contextlib.suppress(asyncio.QueueEmpty, asyncio.QueueFull):
                    q.get_nowait()
                    q.put_nowait(framed_part)
                    self._dropped_frame_count += 1

    def _broadcast_end(self) -> None:
        for q in list(self._subscribers):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(None)

    def _reset_fps_counter(self) -> None:
        self._frame_count = 0
        self._dropped_frame_count = 0
        self._fps_window_start = time.monotonic()
        self._prev_chunk_last_byte = b""

    def _record_frames(self, count: int) -> None:
        if count <= 0:
            return
        self._frame_count += count
        now = time.monotonic()
        elapsed = now - self._fps_window_start
        if elapsed >= self._fps_log_interval_sec:
            self._fps = self._frame_count / elapsed if elapsed > 0 else 0.0
            logger.info(
                "Camera upstream FPS: %.1f (%d frames / %.1fs, viewers=%d, dropped=%d)",
                self._fps,
                self._frame_count,
                elapsed,
                self.viewer_count,
                self._dropped_frame_count,
            )
            self._frame_count = 0
            self._dropped_frame_count = 0
            self._fps_window_start = now

    def _track_fps(self, chunk: bytes) -> None:
        """Estimate the number of JPEG frames in `chunk` and log FPS periodically.

        Counts JPEG End-Of-Image (0xFFD9) markers found in the chunk, including the
        case where the marker is split across two consecutive chunks (0xFF at the end
        of the previous chunk + 0xD9 at the start of the current chunk).
        """
        if not chunk:
            return

        frame_count_in_chunk = chunk.count(_JPEG_EOI_MARKER)
        if self._prev_chunk_last_byte == b"\xff" and chunk[:1] == b"\xd9":
            frame_count_in_chunk += 1
        self._prev_chunk_last_byte = chunk[-1:]
        self._record_frames(frame_count_in_chunk)

    async def _run_upstream(self) -> None:
        """Loop that maintains exactly one upstream connection and auto-reconnects on errors."""
        timeout = httpx.Timeout(
            connect=self._connect_timeout_sec,
            read=self._read_timeout_sec,
            write=self._read_timeout_sec,
            pool=self._read_timeout_sec,
        )
        try:
            while self._subscribers and not self._stopping:
                try:
                    async with (
                        httpx.AsyncClient(timeout=timeout) as client,
                        client.stream("GET", self.stream_url) as resp,
                    ):
                        resp.raise_for_status()
                        upstream_ct = resp.headers.get("content-type", _DEFAULT_CONTENT_TYPE)
                        parser = _MjpegFrameParser(upstream_ct)
                        self._connected = True
                        self._last_error = None
                        self._content_type_ready.set()
                        self._reset_fps_counter()
                        logger.info(
                            "Camera upstream connected: %s (content-type=%s)",
                            self.stream_url,
                            upstream_ct,
                        )
                        async for chunk in resp.aiter_bytes(self._chunk_size):
                            if not self._subscribers or self._stopping:
                                break
                            if not chunk:
                                continue
                            frames = parser.feed(chunk)
                            if frames:
                                for frame in frames:
                                    part = _format_mjpeg_part(frame)
                                    self._latest_frame = part
                                    self._broadcast(part)
                                self._record_frames(len(frames))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._stopping:
                        break
                    self._last_error = str(exc)
                    logger.warning("Camera upstream error (%s): %s", self.stream_url, exc)
                finally:
                    self._connected = False
                    self._latest_frame = None

                if not self._subscribers or self._stopping:
                    break
                await asyncio.sleep(self._reconnect_interval_sec)
        finally:
            self._connected = False
            self._latest_frame = None
            self._fps = 0.0
            self._content_type_ready.set()  # release any subscribers waiting for startup
            self._broadcast_end()

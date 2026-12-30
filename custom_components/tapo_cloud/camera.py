"""Camera platform: live view through the Tapo cloud relay.

Ported from https://github.com/GizzyUwU/tapo-ha (GPL-3.0), live view only.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl
from collections.abc import AsyncIterator
from urllib.parse import urlparse

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.stream import Stream
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .audio import SoundConverter
from .const import CONF_TERM_ID, DOMAIN
from .coordinator import TapoCloudCoordinator
from .entity import TapoCloudEntity

_LOGGER = logging.getLogger(__name__)

CLIENT_BOUNDARY = "--client-stream-boundary--"
DEVICE_BOUNDARY = "--device-stream-boundary--"
# Seconds without a media part before the relay is considered finished.
IDLE_TIMEOUT = 15.0
MAX_PART_SIZE = 64 << 20
READ_LIMIT = 1 << 20
# Media parts buffered per viewer before it is considered too slow.
STREAM_QUEUE_SIZE = 64
# Keep the relay running briefly across viewer reconnects.
RELAY_STOP_GRACE = 5.0


def _preview_request(resolution: str) -> str:
    """The control frame that starts a live preview in the given resolution."""
    return json.dumps(
        {
            "type": "request",
            "seq": 1,
            "params": {
                "preview": {
                    "audio": ["default"],
                    "channels": [0],
                    "resolutions": [resolution],
                },
                "method": "get",
            },
        },
        separators=(",", ":"),
    )


def _control_frame(payload: str, window_size: int = 40) -> bytes:
    """One client multipart part carrying a JSON request."""
    body = payload.encode()
    return (
        f"--{CLIENT_BOUNDARY}\r\n"
        "Content-Type: application/json\r\n"
        f"X-Data-Window-Size: {window_size}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body + b"\r\n"


def _relay_head(
    relay: dict,
    track_id: str,
    request_path: str,
    host: str,
    term_id: str,
) -> str:
    """The HTTP head that opens a relay media session."""
    keep_relay = relay.get("preConnIdleTime")
    if not isinstance(keep_relay, int) or keep_relay <= 0:
        keep_relay = 3600
    cookie = relay.get("elbCookie")
    if not isinstance(cookie, str):
        cookie = ""
    fields = (host, request_path, relay["relayToken"], track_id, term_id, cookie)
    if any("\r" in value or "\n" in value for value in fields):
        raise ValueError("Relay parameters contain control characters")
    cookie_line = f"Cookie: {cookie}\r\n" if cookie else ""
    return (
        f"POST {request_path} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        "User-Agent: Client=TP-Link_Tapo_Android Android 3.20.753/1.3\r\n"
        "Accept: */*\r\n"
        f"Keep-Relay: {keep_relay}\r\n"
        f"Content-Type: multipart/mixed;boundary={CLIENT_BOUNDARY}\r\n"
        "Content-Length: 9223372036854775807\r\n"
        f"X-token: {relay['relayToken']}\r\n"
        "X-Client-Model: tapo_cloud\r\n"
        f"X-Client-UUID: {term_id}\r\n"
        f"X-Track-Id: {track_id}\r\n"
        "X-Redirect-Times: 0\r\n"
        "X-Pull-Mode: 2\r\n"
        "X-Compete: 1\r\n"
        "X-Version: 2.0\r\n"
        "X-Arrive-Latency: 0\r\n"
        f"{cookie_line}"
        "\r\n"
    )


async def _read_line(reader: asyncio.StreamReader) -> str:
    return (await reader.readuntil(b"\n")).decode("latin-1")


async def _read_status(reader: asyncio.StreamReader) -> int:
    line = (await _read_line(reader)).strip()
    parts = line.split(" ", 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise ValueError(f"Bad relay status line: {line!r}")
    return int(parts[1])


async def _read_headers(reader: asyncio.StreamReader) -> dict[str, str]:
    headers: dict[str, str] = {}
    while True:
        line = (await _read_line(reader)).rstrip("\r\n")
        if not line:
            return headers
        key, _, value = line.partition(":")
        if key:
            headers[key.strip().lower()] = value.strip()


async def _read_part(reader: asyncio.StreamReader) -> tuple[str, bytes]:
    """Read one device multipart part: boundary, headers, payload."""
    headers, payload = await _read_part_ex(reader)
    return headers.get("content-type", ""), payload


async def _read_part_ex(reader: asyncio.StreamReader) -> tuple[dict[str, str], bytes]:
    """Read one device multipart part and keep all of its headers."""
    while True:
        line = await _read_line(reader)
        if DEVICE_BOUNDARY in line:
            break
    headers = await _read_headers(reader)
    length_text = headers.get("content-length", "")
    if not length_text.isdigit():
        raise ValueError(f"Invalid multipart Content-Length {length_text!r}")
    length = int(length_text)
    if length > MAX_PART_SIZE:
        raise ValueError(f"Oversized multipart Content-Length {length}")
    payload = await reader.readexactly(length) if length else b""
    return headers, payload


def _control_error(payload: bytes) -> int:
    """The device's error code from a JSON control answer, or 0."""
    try:
        message = json.loads(payload.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return 0
    if not isinstance(message, dict) or message.get("type") != "response":
        return 0
    params = message.get("params")
    if not isinstance(params, dict):
        return 0
    code = params.get("error_code", 0)
    return code if isinstance(code, int) else 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: TapoCloudCoordinator = hass.data[DOMAIN][entry.entry_id]
    ssl_context: ssl.SSLContext | None = hass.data[DOMAIN].get("ssl_context")
    known: set[str] = set()

    @callback
    def _sync_entities() -> None:
        new_entities = [
            TapoCloudCamera(coordinator, ssl_context, device_id)
            for device_id, device in (coordinator.data or {}).items()
            if device.is_camera and device_id not in known
        ]
        known.update(entity._device_id for entity in new_entities)
        if new_entities:
            async_add_entities(new_entities)

    _sync_entities()
    entry.async_on_unload(coordinator.async_add_listener(_sync_entities))


class TapoCloudCamera(TapoCloudEntity, Camera):
    """Live view of a Tapo camera or doorbell over the cloud relay.

    The relay carries the same MPEG-TS the app receives, so no local address
    or camera password is needed. The stream is served to Home Assistant on
    a local TCP port: each viewer (the HLS worker, or go2rtc for WebRTC)
    connects like to an ordinary camera and can reconnect without touching
    the relay session.
    """

    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_translation_key = "live_view"

    def __init__(
        self,
        coordinator: TapoCloudCoordinator,
        ssl_context: ssl.SSLContext | None,
        device_id: str,
    ) -> None:
        # CoordinatorEntity's init does not chain to Camera's, so both
        # bases are initialized explicitly.
        TapoCloudEntity.__init__(self, coordinator, device_id)
        Camera.__init__(self)
        self._attr_unique_id = f"{device_id}_camera"
        self._ssl_context = ssl_context
        self._server: asyncio.AbstractServer | None = None
        self._server_port: int | None = None
        self._viewers: set[asyncio.Queue[bytes | None]] = set()
        self._relay_task: asyncio.Task | None = None
        self._relay_stop_task: asyncio.Task | None = None
        self._relay_lock = asyncio.Lock()

    @property
    def use_stream_for_stills(self) -> bool:
        """Let Home Assistant pull stills from the live stream."""
        return True

    @property
    def available(self) -> bool:
        """Not gated on device.online: the device list can wrongly report
        cameras as offline; the relay itself is the real test."""
        return self.coordinator.last_update_success and self.device is not None

    async def stream_source(self) -> str | None:
        await self._async_ensure_server()
        if self._server_port is None:
            return None
        return f"tcp://127.0.0.1:{self._server_port}"

    async def async_create_stream(self) -> Stream | None:
        await self._async_ensure_server()
        return await super().async_create_stream()

    async def async_will_remove_from_hass(self) -> None:
        await super().async_will_remove_from_hass()
        await self._async_stop_relay()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
            self._server_port = None

    async def _async_ensure_server(self) -> None:
        """Start the local media server viewers connect to."""
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._async_handle_viewer, "127.0.0.1", 0
        )
        self._server_port = self._server.sockets[0].getsockname()[1]
        _LOGGER.debug(
            "Live view server for %s on port %s", self.entity_id, self._server_port
        )

    async def _async_handle_viewer(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Forward relay media to one connected viewer."""
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(STREAM_QUEUE_SIZE)
        self._viewers.add(queue)
        self._cancel_relay_stop()
        await self._async_ensure_relay()
        _LOGGER.debug("Live view viewer connected for %s", self.entity_id)
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                writer.write(chunk)
                await writer.drain()
        except (ConnectionError, OSError, asyncio.QueueShutDown):
            pass
        finally:
            self._viewers.discard(queue)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            _LOGGER.debug("Live view viewer disconnected for %s", self.entity_id)
            if not self._viewers:
                self._schedule_relay_stop()

    def _broadcast(self, payload: bytes) -> None:
        for queue in list(self._viewers):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                # A viewer that cannot keep up must not stall the relay.
                _LOGGER.debug(
                    "Dropping a slow live view viewer for %s", self.entity_id
                )
                queue.shutdown()

    def _end_viewers(self) -> None:
        for queue in list(self._viewers):
            queue.shutdown()

    def _schedule_relay_stop(self) -> None:
        self._cancel_relay_stop()
        self._relay_stop_task = asyncio.get_running_loop().create_task(
            self._async_delayed_stop()
        )

    async def _async_delayed_stop(self) -> None:
        await asyncio.sleep(RELAY_STOP_GRACE)
        if not self._viewers:
            await self._async_stop_relay_task()

    def _cancel_relay_stop(self) -> None:
        if self._relay_stop_task is not None:
            self._relay_stop_task.cancel()
            self._relay_stop_task = None

    async def _async_stop_relay_task(self) -> None:
        if self._relay_task is not None:
            self._relay_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._relay_task
            self._relay_task = None

    async def _async_stop_relay(self) -> None:
        self._cancel_relay_stop()
        await self._async_stop_relay_task()

    async def _async_ensure_relay(self) -> None:
        async with self._relay_lock:
            await self._async_ensure_relay_locked()

    async def _async_ensure_relay_locked(self) -> None:
        if self._relay_task is not None and not self._relay_task.done():
            return
        self._relay_task = asyncio.get_running_loop().create_task(
            self._async_relay()
        )

    async def _async_relay(self) -> None:
        """Send relay media to the viewers until the session ends."""
        try:
            sound: SoundConverter | None = SoundConverter()
            async for payload in self._async_media_parts():
                if sound is not None:
                    try:
                        payload = sound.feed(payload)
                    except Exception:  # noqa: BLE001 - never lose the picture
                        _LOGGER.exception("Camera sound conversion stopped")
                        sound = None
                if payload:
                    self._broadcast(payload)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - a stream failure is not fatal
            _LOGGER.info(
                "Live view for %s ended: %s: %s",
                self.entity_id,
                type(err).__name__,
                err,
            )
        else:
            _LOGGER.debug(
                "Live view for %s ended",
                self.entity_id,
            )
        finally:
            # A restarted session has fresh timestamps, so viewers are
            # ended and reconnect to the new one instead of mixing both.
            self._end_viewers()

    async def _async_media_parts(self) -> AsyncIterator[bytes]:
        """Yield the MPEG-TS parts of one relay session."""
        device = self.device
        if device is None or self._ssl_context is None:
            return
        term_id = self.coordinator.entry.data[CONF_TERM_ID]
        track_id = f"preview-{device.device_id}"
        relay = await self.coordinator.bridge.async_request_relay(
            device.device_id, device.device_type or "SMART.IPCAMERA", track_id
        )
        url = urlparse(relay["relayUrl"])
        host = url.hostname or ""
        request_path = f"{url.path}?{url.query}&retryTime=0"
        head = _relay_head(relay, track_id, request_path, host, term_id)
        # The certificate is checked against the relay's name, also when
        # TP-Link names an address to dial.
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                relay.get("relayIp") or host,
                443,
                ssl=self._ssl_context,
                server_hostname=host,
                limit=READ_LIMIT,
            ),
            IDLE_TIMEOUT,
        )
        try:
            writer.write(head.encode())
            writer.write(_control_frame(_preview_request("HD")))
            await writer.drain()
            status = await asyncio.wait_for(_read_status(reader), IDLE_TIMEOUT)
            await asyncio.wait_for(_read_headers(reader), IDLE_TIMEOUT)
            if status != 200:
                _LOGGER.warning(
                    "Cloud relay answered HTTP %s for %s", status, self.entity_id
                )
                return
            while True:
                content_type, payload = await asyncio.wait_for(
                    _read_part(reader), IDLE_TIMEOUT
                )
                if "video/mp2t" in content_type:
                    yield payload
                elif "application/json" in content_type:
                    if code := _control_error(payload):
                        _LOGGER.warning(
                            "Camera refused live view for %s (error code %s)",
                            self.entity_id,
                            code,
                        )
                        return
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

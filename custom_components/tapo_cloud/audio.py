"""Give the camera's sound a format Home Assistant's players know.

Tapo cameras put G.711 sound into the MPEG-TS under TP-Link's own stream
types, which the HLS worker and go2rtc skip. This rewrites that one track to
AAC and passes everything else through unchanged.
"""
from __future__ import annotations

import logging

import av

_LOGGER = logging.getLogger(__name__)

TS_SIZE = 188
SYNC = 0x47
TAPO_CODECS = {0x90: "pcm_alaw", 0x91: "pcm_mulaw"}
STREAM_TYPE_AAC = 0x0F
RATE = 8000
FRAME = 1024
PTS_CLOCK = 90000
PTS_MASK = (1 << 33) - 1
# A gap this large (in samples) restarts the sound clock at the camera's.
MAX_DRIFT = RATE // 4


def crc32_mpeg(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7 if crc & 0x80000000 else crc << 1) & 0xFFFFFFFF
    return crc


def _payload(packet: bytes) -> bytes:
    """The payload of one TS packet, after any adaptation field."""
    control = packet[3] >> 4 & 3
    if not control & 1:
        return b""
    start = 4 + (1 + packet[4] if control & 2 else 0)
    return packet[start:]


def _pts_bytes(pts: int) -> bytes:
    return bytes(
        (
            0x21 | (pts >> 29 & 0x0E),
            pts >> 22 & 0xFF,
            0x01 | (pts >> 14 & 0xFE),
            pts >> 7 & 0xFF,
            0x01 | (pts << 1 & 0xFE),
        )
    )


def _adts(length: int) -> bytes:
    """ADTS header: AAC-LC, 8 kHz (index 11), mono."""
    full = length + 7
    return bytes(
        (0xFF, 0xF1, 0x40 | 11 << 2, 0x40 | full >> 11, full >> 3 & 0xFF,
         (full & 7) << 5 | 0x1F, 0xFC)
    )


class SoundConverter:
    """Rewrites one MPEG-TS session; feed it the parts in order."""

    def __init__(self) -> None:
        self._rest = b""
        self._pmt_pid: int | None = None
        self._audio_pid: int | None = None
        self._codec: str | None = None
        self._pes = bytearray()
        self._counter = 0
        self._decoder = self._encoder = self._resampler = None
        self._samples = 0
        self._frames = 0
        self._base: int | None = None

    def feed(self, data: bytes) -> bytes:
        data = self._rest + data
        out = bytearray()
        pos = 0
        while len(data) - pos >= TS_SIZE:
            if data[pos] != SYNC:
                found = data.find(b"\x47", pos + 1)
                pos = found if found >= 0 else len(data)
                continue
            out += self._packet(data[pos : pos + TS_SIZE])
            pos += TS_SIZE
        self._rest = data[pos:]
        return bytes(out)

    def _packet(self, packet: bytes) -> bytes:
        pid = (packet[1] & 0x1F) << 8 | packet[2]
        first = bool(packet[1] & 0x40)
        if pid == 0 and first:
            self._read_pat(_payload(packet))
        elif pid == self._pmt_pid and first:
            return self._rewrite_pmt(packet)
        elif pid == self._audio_pid:
            out = b""
            if first:
                out = self._convert(bytes(self._pes))
                self._pes.clear()
            self._pes += _payload(packet)
            return out + self._finish_if_complete()
        return packet

    def _read_pat(self, body: bytes) -> None:
        section = body[1 + body[0] :] if body else b""
        if len(section) < 12 or section[0] != 0:
            return
        end = 3 + ((section[1] & 0x0F) << 8 | section[2]) - 4
        for i in range(8, min(end, len(section) - 3), 4):
            if section[i] << 8 | section[i + 1]:
                self._pmt_pid = (section[i + 2] & 0x1F) << 8 | section[i + 3]
                return

    def _rewrite_pmt(self, packet: bytes) -> bytes:
        body = _payload(packet)
        if not body:
            return packet
        start = TS_SIZE - len(body) + 1 + body[0]
        section = bytearray(packet[start:])
        if len(section) < 16 or section[0] != 2:
            return packet
        size = 3 + ((section[1] & 0x0F) << 8 | section[2])
        if size > len(section):
            return packet
        pcr_pid = (section[8] & 0x1F) << 8 | section[9]
        i = 12 + ((section[10] & 0x0F) << 8 | section[11])
        while i + 5 <= size - 4:
            pid = (section[i + 1] & 0x1F) << 8 | section[i + 2]
            codec = TAPO_CODECS.get(section[i])
            if codec and pid != pcr_pid:
                self._use(pid, codec)
                section[i] = STREAM_TYPE_AAC
                section[size - 4 : size] = crc32_mpeg(section[: size - 4]).to_bytes(4)
                return packet[:start] + bytes(section)
            i += 5 + ((section[i + 3] & 0x0F) << 8 | section[i + 4])
        return packet

    def _use(self, pid: int, codec: str) -> None:
        if (pid, codec) == (self._audio_pid, self._codec):
            return
        self._audio_pid, self._codec = pid, codec
        self._decoder = av.CodecContext.create(codec, "r")
        self._decoder.sample_rate = RATE
        self._decoder.layout = "mono"
        self._encoder = av.CodecContext.create("aac", "w")
        self._encoder.sample_rate = RATE
        self._encoder.layout = "mono"
        self._encoder.format = "fltp"
        self._encoder.bit_rate = 24000
        self._resampler = av.AudioResampler("fltp", "mono", RATE, frame_size=FRAME)
        self._samples = 0
        self._frames = 0
        self._base = None
        _LOGGER.debug("Camera sound is %s; converting it to AAC", codec)

    def _finish_if_complete(self) -> bytes:
        """Convert as soon as a sized PES is whole, not at the next one."""
        if len(self._pes) < 6:
            return b""
        size = self._pes[4] << 8 | self._pes[5]
        if not size or len(self._pes) < 6 + size:
            return b""
        out = self._convert(bytes(self._pes[: 6 + size]))
        self._pes.clear()
        return out

    def _convert(self, pes: bytes) -> bytes:
        if len(pes) < 14 or pes[:3] != b"\x00\x00\x01":
            return b""
        sound = pes[9 + pes[8] :]
        if pes[7] & 0x80:
            pts = (
                (pes[9] & 0x0E) << 29 | pes[10] << 22 | (pes[11] & 0xFE) << 14
                | pes[12] << 7 | pes[13] >> 1
            )
            if self._base is None:
                self._base = pts
            clock = self._base + self._samples * PTS_CLOCK // RATE
            drift = (pts - clock + (1 << 32) & PTS_MASK) - (1 << 32)
            if abs(drift) > MAX_DRIFT * PTS_CLOCK // RATE:
                self._base += drift
        if self._base is None or not sound:
            return b""
        out = bytearray()
        try:
            for frame in self._decoder.decode(av.Packet(sound)):
                self._samples += frame.samples
                frame.pts = None
                for ready in self._resampler.resample(frame):
                    ready.pts = None
                    for packet in self._encoder.encode(ready):
                        out += self._emit(bytes(packet))
        except av.FFmpegError as err:
            _LOGGER.debug("A piece of camera sound was skipped: %s", err)
        return bytes(out)

    def _emit(self, aac: bytes) -> bytes:
        """One AAC frame as a PES in TS packets."""
        # The encoder's first frame is its priming, one frame before the sound.
        pts = self._base + (self._frames - 1) * FRAME * PTS_CLOCK // RATE & PTS_MASK
        self._frames += 1
        body = _adts(len(aac)) + aac
        pes = (
            b"\x00\x00\x01\xc0"
            + (len(body) + 8).to_bytes(2)
            + b"\x80\x80\x05"
            + _pts_bytes(pts)
            + body
        )
        out = bytearray()
        for pos in range(0, len(pes), TS_SIZE - 4):
            chunk = pes[pos : pos + TS_SIZE - 4]
            fill = TS_SIZE - 4 - len(chunk)
            out += bytes(
                (
                    SYNC,
                    (0 if pos else 0x40) | self._audio_pid >> 8,
                    self._audio_pid & 0xFF,
                    (0x30 if fill else 0x10) | self._counter,
                )
            )
            if fill:
                out.append(fill - 1)
                if fill > 1:
                    out += b"\x00" + b"\xff" * (fill - 2)
            out += chunk
            self._counter = self._counter + 1 & 15
        return bytes(out)

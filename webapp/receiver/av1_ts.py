"""AV1 in a transport stream, for the receivers of QOCAST. GPL-3.0-or-later.

FFmpeg's MPEG-TS demuxer does not read AV1 (it reports the picture as "data": sound, no picture), also not with
the AV01 label. FFmpeg muxes AV1 as private data (stream type 0x06): every video PES is one temporal unit of OBUs
with size fields, the audio is ADTS AAC (stream type 0x0F). This module reads that stream and writes it as
Matroska (segment and clusters of unknown size), which FFmpeg reads live.

    converter = Av1Converter()
    for block in transport_stream_blocks:
        chunks = converter.push(block)      # decision: None (not yet), "av1" or "other"

Only an AV1 stream is touched; for any other stream ``decision`` becomes "other" and the caller passes the
transport stream on unchanged. Ported from DH1RK's Open Tuner (Transport/Av1TsToMatroska.cs, GPL-3.0), R01.01.
"""
import struct
import time

TS = 188
PTS_RANGE = 1 << 33
AAC_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)
UNKNOWN = b'\x01\xff\xff\xff\xff\xff\xff\xff'
KNOWN_VIDEO = (0x01, 0x02, 0x10, 0x1B, 0x24, 0x33)       # MPEG-1/2/4, H.264, H.265, H.266: not AV1, no conversion


# ---- Matroska (EBML) writing

def _id(value):
    return value.to_bytes((value.bit_length() + 7) // 8, 'big')


def _size(size):
    length = 1
    while length < 8 and size >= (1 << (7 * length)) - 1:
        length += 1
    return (size | (1 << (7 * length))).to_bytes(length, 'big')


def _element(ident, payload):
    return _id(ident) + _size(len(payload)) + payload


def _uint(ident, value):
    length = max(1, (value.bit_length() + 7) // 8)
    return _element(ident, value.to_bytes(length, 'big'))


def _text(ident, value):
    return _element(ident, value.encode('ascii'))


# ---- the AV1 sequence header

class _Bits:
    def __init__(self, data, start=0):
        self.data, self.at, self.overrun = data, start * 8, False

    def u(self, count):
        value = 0
        for _ in range(count):
            byte = self.at >> 3
            if byte >= len(self.data):
                self.overrun = True
                return 0
            value = value << 1 | (self.data[byte] >> (7 - (self.at & 7)) & 1)
            self.at += 1
        return value


def sequence_header(obu):
    """(profile, level, tier, width, height) from a sequence header OBU (with its header and size field), or None."""
    pos = 1 + (1 if obu[0] & 0x04 else 0)
    while pos < len(obu) and obu[pos] & 0x80:
        pos += 1
    pos += 1                                                 # the leb128 size field
    r = _Bits(obu, pos)
    profile = r.u(3)
    r.u(1)                                                   # still picture
    reduced = r.u(1)
    level = tier = 0
    delay_bits = 0
    if reduced:
        level = r.u(5)
    else:
        decoder_model = 0
        if r.u(1):                                           # timing info
            r.u(32); r.u(32)
            if r.u(1):                                       # equal picture interval: uvlc
                zeros = 0
                while zeros < 32 and r.u(1) == 0 and not r.overrun:
                    zeros += 1
                if zeros < 32:
                    r.u(zeros)
            decoder_model = r.u(1)
            if decoder_model:
                delay_bits = r.u(5) + 1
                r.u(32); r.u(5); r.u(5)
        display_delay = r.u(1)
        for index in range(r.u(5) + 1):                      # operating points
            r.u(12)
            point_level = r.u(5)
            point_tier = r.u(1) if point_level > 7 else 0
            if index == 0:
                level, tier = point_level, point_tier
            if decoder_model and r.u(1):
                r.u(delay_bits); r.u(delay_bits); r.u(1)
            if display_delay and r.u(1):
                r.u(4)
    width_bits, height_bits = r.u(4) + 1, r.u(4) + 1
    width, height = r.u(width_bits) + 1, r.u(height_bits) + 1
    if r.overrun or width <= 1 or height <= 1:
        return None
    return profile, level, tier, width, height


class Av1Converter:
    """Feed it the transport stream; ``push`` returns the Matroska bytes to hand on once ``decision`` is "av1"."""

    DECIDE_SECONDS = 4

    def __init__(self):
        self.decision = None                 # None: not yet, "av1", "other"
        self.width = self.height = 0
        self.pending = b''
        self.pmt_pid = self.candidate = None
        self.video_pid = self.audio_pid = None
        self.video = {'data': bytearray(), 'active': False, 'length': 0}
        self.audio = {'data': bytearray(), 'active': False, 'length': 0}
        self.started = time.monotonic()
        self.header_written = False
        self.waiting_for_key = True
        self.sequence = None
        self.format = None
        self.audio_config = None             # (rate, channels, AudioSpecificConfig)
        self.pending_key = None              # (temporal unit, pts) waiting for the audio format
        self.key_seen_at = None
        self.last = {1: None, 2: None}       # last pts per track, for the 33 bit wrap
        self.unwrapped = {1: 0, 2: 0}
        self.base = None
        self.cluster_ms = None
        self.out = []

    # ---- transport stream

    def push(self, block):
        """Matroska chunks (a list of bytes); empty until decided, and always for a stream that is not AV1."""
        if self.decision == 'other':
            return []
        if self.decision is None and time.monotonic() - self.started > self.DECIDE_SECONDS:
            self.decision = 'other'
            return []
        data = self.pending + block
        start = 0
        while start + TS <= len(data):
            if data[start] != 0x47 or (start + 2 * TS <= len(data) and data[start + TS] != 0x47):
                start += 1
                continue
            self.packet(data, start)
            start += TS
            if self.decision == 'other':
                self.pending = b''
                return []
        self.pending = data[start:]
        out, self.out = self.out, []
        return out

    def packet(self, d, o):
        if d[o + 1] & 0x80:
            return
        pid = (d[o + 1] & 0x1F) << 8 | d[o + 2]
        pusi = bool(d[o + 1] & 0x40)
        control = d[o + 3] >> 4 & 3
        start = o + 4 + (1 + d[o + 4] if control & 2 else 0)
        if not control & 1 or start >= o + TS:
            return
        payload = d[start:o + TS]
        if pid == 0:
            if self.pmt_pid is None:
                self.read_pat(payload, pusi)
            return
        if self.decision is None:
            if pid == self.pmt_pid:
                self.read_pmt(payload, pusi)
            elif pid == self.candidate and pusi:
                self.check_candidate(payload)
            return
        if self.decision != 'av1':
            return
        if pid == self.video_pid:
            self.pes(self.video, payload, pusi, True)
        elif pid == self.audio_pid:
            self.pes(self.audio, payload, pusi, False)

    def read_pat(self, payload, pusi):
        if not pusi or not payload:
            return
        section = payload[1 + payload[0]:]
        if len(section) < 12 or section[0] != 0:
            return
        end = min(3 + ((section[1] & 0x0F) << 8 | section[2]) - 4, len(section))
        for i in range(8, end - 3, 4):
            if section[i] << 8 | section[i + 1]:
                self.pmt_pid = (section[i + 2] & 0x1F) << 8 | section[i + 3]
                return

    def read_pmt(self, payload, pusi):
        if not pusi or not payload:
            return
        section = payload[1 + payload[0]:]
        if len(section) < 12 or section[0] != 2:
            return
        end = 3 + ((section[1] & 0x0F) << 8 | section[2]) - 4
        if end > len(section):
            return                                           # a PMT longer than one packet: wait, or time out
        i = 12 + ((section[10] & 0x0F) << 8 | section[11])
        video = audio = candidate = None
        known_video = False
        while i + 5 <= end:
            kind = section[i]
            pid = (section[i + 1] & 0x1F) << 8 | section[i + 2]
            info = (section[i + 3] & 0x0F) << 8 | section[i + 4]
            d, d_end, labelled = i + 5, min(i + 5 + info, end), False
            while d + 2 <= d_end:
                tag, length = section[d], section[d + 1]
                if tag == 0x05 and length >= 4 and section[d + 2:d + 6] == b'AV01':
                    labelled = True
                d += 2 + length
            if kind in KNOWN_VIDEO:
                known_video = True
            elif kind == 0x06 and labelled and video is None:
                video = pid
            elif kind == 0x06 and info == 0 and candidate is None:
                candidate = pid
            elif kind == 0x0F and audio is None:
                audio = pid
            i += 5 + info
        if known_video:
            self.decision = 'other'
        elif video is not None:
            self.video_pid, self.audio_pid, self.decision = video, audio, 'av1'
        elif candidate is not None:
            self.candidate, self.audio_pid = candidate, audio
        else:
            self.decision = 'other'

    def check_candidate(self, payload):
        """A private stream without label: AV1 if it starts with a temporal delimiter and a plausible OBU."""
        if len(payload) < 16 or payload[:3] != b'\x00\x00\x01':
            return
        s = 9 + payload[8]
        if s + 3 > len(payload):
            return
        av1 = False
        if payload[s] == 0x12 and payload[s + 1] == 0x00:
            header = payload[s + 2]
            av1 = not header & 0x80 and bool(header & 0x02) and (header >> 3 & 0x0F) in (1, 3, 6, 7)
        if av1:
            self.video_pid, self.decision = self.candidate, 'av1'
        else:
            self.decision = 'other'

    # ---- PES

    def pes(self, pes, payload, pusi, is_video):
        if pusi:
            self.flush(pes, is_video)
            pes['data'].clear()
            pes['active'] = False
            if len(payload) < 9 or payload[:3] != b'\x00\x00\x01':
                return
            length = payload[4] << 8 | payload[5]
            pes['length'] = length + 6 if length else 0
            pes['active'] = True
        elif not pes['active']:
            return
        pes['data'] += payload
        if pes['length'] and len(pes['data']) >= pes['length']:
            self.flush(pes, is_video)
            pes['data'].clear()
            pes['active'] = False

    def flush(self, pes, is_video):
        data = bytes(pes['data'])
        if not pes['active'] or len(data) < 9:
            return
        if pes['length'] and len(data) > pes['length']:
            data = data[:pes['length']]
        flags, header = data[7], data[8]
        first = 9 + header
        if first > len(data) or not flags & 0x80 or header < 5:
            return
        pts = ((data[9] & 0x0E) << 29 | data[10] << 22 | (data[11] & 0xFE) << 14 | data[12] << 7 | data[13] >> 1)
        try:
            if is_video:
                self.video_unit(data, first, pts)
            else:
                self.audio_pes(data, first, pts)
        except (ValueError, IndexError):
            pass                                             # a damaged unit is dropped

    def unwrap(self, track, pts):
        last = self.last[track]
        if last is None:
            self.unwrapped[track] = pts
        else:
            delta = pts - last
            if delta < -PTS_RANGE // 2:
                delta += PTS_RANGE
            elif delta > PTS_RANGE // 2:
                delta -= PTS_RANGE
            self.unwrapped[track] += delta
        self.last[track] = pts
        return self.unwrapped[track]

    # ---- video

    def video_unit(self, d, start, pts):
        time_90k = self.unwrap(1, pts)
        unit, sequence, p = bytearray(), None, start
        while p < len(d):
            obu_start = p
            header = d[p]
            p += 1
            if header & 0x80:
                raise ValueError('no OBU')
            kind = header >> 3 & 0x0F
            if header & 0x04:
                p += 1
            if not header & 0x02:
                raise ValueError('OBU without size field')
            size = 0
            for i in range(8):
                b = d[p]
                p += 1
                size |= (b & 0x7F) << (7 * i)
                if not b & 0x80:
                    break
            obu_end = p + size
            if obu_end > len(d):
                raise ValueError('OBU too long')
            if kind != 2:                                    # the temporal delimiter is not in Matroska
                unit += d[obu_start:obu_end]
                if kind == 1:
                    sequence = bytes(d[obu_start:obu_end])
            p = obu_end
        if not unit:
            return
        key = sequence is not None
        unit = bytes(unit)
        if not self.header_written:
            if not key:
                return                                       # the start is in the middle of a GOP
            fmt = sequence_header(sequence)
            if fmt is None:
                return
            self.sequence, self.format = sequence, fmt
            self.width, self.height = fmt[3], fmt[4]
            self.pending_key = (unit, time_90k)
            if self.key_seen_at is None:
                self.key_seen_at = time.monotonic()
            # the audio format comes from the first ADTS frame; without audio for 3 s the picture starts alone
            if self.audio_config or self.audio_pid is None or time.monotonic() - self.key_seen_at > 3:
                self.start_output()
            return
        if self.waiting_for_key and not key:
            return
        self.waiting_for_key = False
        self.block(1, time_90k, key, unit, key)

    # ---- audio

    def audio_pes(self, d, start, pts):
        time_90k = self.unwrap(2, pts)
        p, index = start, 0
        while p + 7 <= len(d):
            if d[p] != 0xFF or d[p + 1] & 0xF0 != 0xF0:
                p += 1
                continue
            header = 7 if d[p + 1] & 1 else 9
            profile = d[p + 2] >> 6 & 3
            rate_index = d[p + 2] >> 2 & 0x0F
            channels = (d[p + 2] & 1) << 2 | d[p + 3] >> 6
            length = (d[p + 3] & 3) << 11 | d[p + 4] << 3 | d[p + 5] >> 5
            if length < header or p + length > len(d) or rate_index >= len(AAC_RATES):
                break
            if self.audio_config is None:
                config = (profile + 1) << 11 | rate_index << 7 | channels << 3
                self.audio_config = (AAC_RATES[rate_index], channels or 2, struct.pack('>H', config))
                if not self.header_written and self.pending_key:
                    self.start_output()
            if self.header_written and self.audio_in_header and not self.waiting_for_key:
                frame = time_90k + index * 1024 * 90000 // max(1, self.audio_config[0])
                if frame >= self.base:
                    self.block(2, frame, True, d[p + header:p + length], False)
            index += 1
            p += length

    # ---- Matroska

    def start_output(self):
        unit, pts = self.pending_key
        self.pending_key = None
        self.base = pts
        self.out.append(self.matroska_header())
        self.header_written = True
        self.waiting_for_key = False
        self.block(1, pts, True, unit, True)

    def block(self, track, pts_90k, key, payload, new_cluster):
        ms = max(0, (pts_90k - self.base) // 90)
        rel = ms - (self.cluster_ms if self.cluster_ms is not None else 0)
        chunk = bytearray()
        if self.cluster_ms is None or (track == 1 and new_cluster) or abs(rel) > 30000:
            self.cluster_ms, rel = ms, 0
            chunk += _id(0x1F43B675) + UNKNOWN + _uint(0xE7, ms)
        chunk += _id(0xA3) + _size(4 + len(payload))
        chunk += bytes((0x80 | track, rel >> 8 & 0xFF, rel & 0xFF, 0x80 if key else 0))
        chunk += payload
        self.out.append(bytes(chunk))

    def matroska_header(self):
        ebml = (_uint(0x4286, 1) + _uint(0x42F7, 1) + _uint(0x42F2, 4) + _uint(0x42F3, 8)
                + _text(0x4282, 'matroska') + _uint(0x4287, 4) + _uint(0x4285, 2))
        out = _element(0x1A45DFA3, ebml) + _id(0x18538067) + UNKNOWN
        out += _element(0x1549A966, _uint(0x2AD7B1, 1000000) + _text(0x4D80, 'QOCAST') + _text(0x5741, 'QOCAST'))
        profile, level, tier, width, height = self.format
        av1c = bytes((0x81, profile << 5 | level & 0x1F, tier << 7 | 0x0C, 0)) + self.sequence
        video = (_uint(0xD7, 1) + _uint(0x73C5, 1) + _uint(0x83, 1) + _uint(0x9C, 0) + _text(0x86, 'V_AV1')
                 + _element(0x63A2, av1c) + _element(0xE0, _uint(0xB0, width) + _uint(0xBA, height)))
        tracks = _element(0xAE, video)
        self.audio_in_header = self.audio_config is not None
        if self.audio_config:
            rate, channels, config = self.audio_config
            audio = (_uint(0xD7, 2) + _uint(0x73C5, 2) + _uint(0x83, 2) + _uint(0x9C, 0) + _text(0x86, 'A_AAC')
                     + _element(0x63A2, config)
                     + _element(0xE1, _element(0xB5, struct.pack('>d', float(rate))) + _uint(0x9F, channels)))
            tracks += _element(0xAE, audio)
        return out + _element(0x1654AE6B, tracks)

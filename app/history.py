"""Decode WHOOP 4.0 onboard-history frames (downloaded by the phone) into readings.

Frame: [AA][len u16 LE][crc8(len)][type][seq][cmd][data...][crc32 LE]
  len counts everything after the 4-byte header, CRC-32 included.
History records are packet type 47 (HISTORICAL_DATA); the seq byte carries the
record layout version. One record = one stored second.

Layouts follow the community protocol notes (scandolo/openwhoop docs/protocol.md,
johnmiddleton12/wearable FINDINGS.md); this is an independent implementation.
"""
import time
import zlib

T_RAW = 43                   # REALTIME_RAW_DATA; one source says history can arrive as this
T_HISTORICAL = 47
T_EVENT = 48
T_METADATA = 49
T_CONSOLE = 50               # the band's debug text ("BLE: History burst success. Trim: ...")

MIN_TS = 1577836800          # 2020-01-01: anything earlier is an unset strap clock
SENSOR_ONLY = {25}           # v25 = 24 Hz optical (PPG) burst, no HR/RR in it: known, skipped


def crc8(data):
    c = 0
    for b in data:
        c ^= b
        for _ in range(8):
            c = ((c << 1) ^ 0x07) & 0xFF if c & 0x80 else (c << 1) & 0xFF
    return c


class FrameError(ValueError):
    pass


def parse_frame(frame):
    """bytes -> (type, seq, cmd, data). Raises FrameError on bad framing/CRC."""
    if len(frame) < 11 or frame[0] != 0xAA:
        raise FrameError("bad start or too short")
    if crc8(frame[1:3]) != frame[3]:
        raise FrameError("header CRC-8 mismatch")
    total = int.from_bytes(frame[1:3], "little") + 4
    if len(frame) < total:
        raise FrameError("truncated frame")
    inner = frame[4:total - 4]
    if zlib.crc32(inner) & 0xFFFFFFFF != int.from_bytes(frame[total - 4:total], "little"):
        raise FrameError("payload CRC-32 mismatch")
    return inner[0], inner[1], inner[2], inner[3:]


def _u16(d, i):
    return d[i] | (d[i + 1] << 8)


def _u32(d, i):
    return int.from_bytes(d[i:i + 4], "little")


def _rr(d, count_at, at):
    n = d[count_at]
    if n > 4:
        return []
    out = []
    for k in range(n):
        if at + 2 * k + 2 > len(d):
            break
        x = _u16(d, at + 2 * k)
        if 200 <= x <= 2500:
            out.append(x)
    return out


def decode_record(version, d):
    """Type-47 data -> {'ts': unix s, 'hr': bpm (0 = off wrist), 'rr': [ms]} or None."""
    if len(d) < 16:
        return None
    ts = _u32(d, 4)
    if version in (12, 24) and len(d) >= 85:
        return {"ts": ts, "hr": d[14], "rr": _rr(d, 15, 16)}
    if version == 10 and len(d) >= 1188:          # IMU burst; still carries HR/RR
        return {"ts": ts, "hr": d[14], "rr": _rr(d, 15, 16)}
    if version == 9 and len(d) >= 24:
        return {"ts": ts, "hr": d[14], "rr": _rr(d, 15, 16)}
    if version == 7 and len(d) >= 25:
        return {"ts": ts, "hr": d[24], "rr": []}
    return None


def decode_batch(hex_frames):
    """Decode one batch of frames (hex strings). Returns (readings, stats).

    readings: [(ts_ms, hr or None, [rr ms])] for records with a sane timestamp and
    either a heart rate or beat intervals. stats summarise what came in, so the
    phone can refuse to let the band free a batch that didn't decode sensibly.
    """
    now = time.time()
    stats = {"frames": 0, "crc_errors": 0, "records": 0, "plausible": 0, "off_wrist": 0,
             "bad_ts": 0, "undecoded": 0, "unknown": 0, "sensor": 0, "archived": 0, "new_versions": [], "versions": {}, "types": {}, "first_ts": None, "last_ts": None}
    readings = []
    for h in hex_frames:
        stats["frames"] += 1
        try:
            ptype, seq, _cmd, d = parse_frame(bytes.fromhex(h))
        except (FrameError, ValueError):
            stats["crc_errors"] += 1
            continue
        stats["types"][str(ptype)] = stats["types"].get(str(ptype), 0) + 1
        if ptype in (T_EVENT, T_CONSOLE):
            continue
        if ptype == T_RAW:
            rec = _decode_raw(d)              # same HR header offsets as the v24 record, if present
        elif ptype == T_HISTORICAL:
            stats["versions"][str(seq)] = stats["versions"].get(str(seq), 0) + 1
            if seq in SENSOR_ONLY:
                stats["sensor"] += 1
                continue
            rec = decode_record(seq, d)
            if rec is None and len(d) >= 8 and MIN_TS <= _u32(d, 4) <= now + 86400:
                # A record layout we don't know yet but with a sane timestamp: the server
                # keeps its raw bytes, so it can be decoded later and need not block.
                stats["archived"] += 1
                if seq not in stats["new_versions"]:
                    stats["new_versions"].append(seq)
                continue
        else:
            stats["unknown"] += 1
            continue
        if rec is None:
            stats["undecoded"] += 1
            continue
        stats["records"] += 1
        if not (MIN_TS <= rec["ts"] <= now + 86400):
            stats["bad_ts"] += 1
            continue
        hr = rec["hr"]
        if hr == 0:
            stats["off_wrist"] += 1
        elif 25 <= hr <= 220:
            stats["plausible"] += 1
        ts_ms = rec["ts"] * 1000
        stats["first_ts"] = ts_ms if stats["first_ts"] is None else min(stats["first_ts"], ts_ms)
        stats["last_ts"] = ts_ms if stats["last_ts"] is None else max(stats["last_ts"], ts_ms)
        if (25 <= hr <= 220) or rec["rr"]:
            readings.append((ts_ms, hr if 25 <= hr <= 220 else None, rec["rr"]))
    return readings, stats


def _decode_raw(d):
    if len(d) < 24:
        return None
    rec = {"ts": _u32(d, 4), "hr": d[14], "rr": _rr(d, 15, 16)}
    return rec if MIN_TS <= rec["ts"] and (rec["hr"] == 0 or 25 <= rec["hr"] <= 220) else None


def batch_looks_right(stats):
    """True if it is safe to tell the band it may free this batch.

    Damaged or unparseable packets block the ack, so the band keeps the data.
    Records in an unknown layout don't block: their raw frames are archived."""
    if stats["crc_errors"] or stats["unknown"] or stats["undecoded"]:
        return False
    n = stats["records"]
    if n == 0:
        return True                              # empty batch or events only
    good = stats["plausible"] + stats["off_wrist"]
    return good / n >= 0.8 and stats["bad_ts"] / n <= 0.2


# ---- encoders (tests and the simulated band use these to make byte-exact frames)
def build_frame(ptype, seq, cmd, data):
    body = bytes([ptype, seq, cmd]) + bytes(data)
    body += b"\x00" * (-len(body) % 4)                       # payload padded to 4 bytes
    length = (len(body) + 4).to_bytes(2, "little")
    return (b"\xaa" + length + bytes([crc8(length)]) + body
            + (zlib.crc32(body) & 0xFFFFFFFF).to_bytes(4, "little"))


def encode_record(ts, hr, rr, counter=0, version=24):
    d = bytearray(93)
    d[0:4] = counter.to_bytes(4, "little")
    d[4:8] = int(ts).to_bytes(4, "little")
    d[14] = hr
    rr = [int(x) for x in rr][:4]
    d[15] = len(rr)
    for k, x in enumerate(rr):
        d[16 + 2 * k: 18 + 2 * k] = x.to_bytes(2, "little")
    d[73:77] = bytes.fromhex("010c020c")                        # constant in real captures
    return build_frame(T_HISTORICAL, version, 5, d)


def encode_history_end(ts, trim, wrap):
    d = bytearray(21)
    d[0:4] = int(ts).to_bytes(4, "little")
    d[10:14] = trim.to_bytes(4, "little")
    d[14:18] = wrap.to_bytes(4, "little")
    return build_frame(T_METADATA, 16, 2, d)

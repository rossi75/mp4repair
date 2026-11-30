#!/usr/bin/env python3
"""
mp4scan.py - very verbose MP4 box scanner (step 1 of the dashcam repair tool).

Usage:  python3 mp4scan.py good.mp4 broken.mp4

Stdlib only. Prints the box tree, codec info, sample counts and probes the
start of the mdat payload for length-prefixed NAL units (H.264 / H.265).
"""
import sys
import os
import struct
import logging

logging.basicConfig(level=logging.DEBUG, format="%(asctime)s %(levelname)-7s %(message)s")
log = logging.getLogger("mp4scan")

CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf", b"udta"}

if len(sys.argv) < 2:
    print("usage: mp4scan.py file1.mp4 [file2.mp4 ...]")
    sys.exit(1)

for path in sys.argv[1:]:
    size_total = os.path.getsize(path)
    log.info("=" * 78)
    log.info("Scanning %s (%d bytes)", path, size_total)
    top_level_seen = []
    mdat_payload_start = None
    mdat_payload_end = None

    with open(path, "rb") as f:
        # stack frames: [current position, end position, depth]
        stack = [[0, size_total, 0]]
        while stack:
            frame = stack[-1]
            pos, end, depth = frame
            if pos >= end:
                stack.pop()
                continue
            if end - pos < 8:
                log.warning("%sTrailing %d bytes at offset %d are too short for a box header",
                            "  " * depth, end - pos, pos)
                stack.pop()
                continue

            f.seek(pos)
            header = f.read(8)
            box_size, box_type = struct.unpack(">I4s", header)
            header_len = 8
            if box_size == 1:
                box_size = struct.unpack(">Q", f.read(8))[0]
                header_len = 16
            elif box_size == 0:
                box_size = end - pos
                log.info("%s'%s' declares size 0 -> extends to end of enclosing range",
                         "  " * depth, box_type.decode("latin1"))

            declared_end = pos + box_size
            truncated = declared_end > end
            if truncated:
                log.warning("%s'%s' at %d declares %d bytes but only %d are available -> TRUNCATED",
                            "  " * depth, box_type.decode("latin1"), pos, box_size, end - pos)
                declared_end = end
            if box_size < header_len:
                log.error("%sInvalid box size %d for '%s' at offset %d, aborting this range",
                          "  " * depth, box_size, box_type.decode("latin1"), pos)
                stack.pop()
                continue

            frame[0] = declared_end
            payload_start = pos + header_len
            name = box_type.decode("latin1")
            log.info("%s[%s] offset=%d size=%d payload=%d..%d", "  " * depth, name, pos, box_size,
                     payload_start, declared_end)
            if depth == 0:
                top_level_seen.append(name)

            if box_type in CONTAINERS:
                stack.append([payload_start, declared_end, depth + 1])

            elif box_type == b"ftyp":
                f.seek(payload_start)
                data = f.read(declared_end - payload_start)
                major = data[0:4].decode("latin1")
                minor = struct.unpack(">I", data[4:8])[0]
                compat = [data[i:i + 4].decode("latin1") for i in range(8, len(data), 4)]
                log.info("%s  major_brand=%s minor_version=%d compatible=%s", "  " * depth, major, minor, compat)

            elif box_type in (b"mvhd", b"mdhd"):
                f.seek(payload_start)
                data = f.read(32)
                version = data[0]
                if version == 0:
                    timescale, duration = struct.unpack(">II", data[12:20])
                else:
                    timescale = struct.unpack(">I", data[20:24])[0]
                    duration = struct.unpack(">Q", data[24:32])[0]
                log.info("%s  version=%d timescale=%d duration=%d (%.2f s)", "  " * depth, version,
                         timescale, duration, duration / timescale if timescale else 0)

            elif box_type == b"hdlr":
                f.seek(payload_start)
                data = f.read(12)
                log.info("%s  handler_type=%s", "  " * depth, data[8:12].decode("latin1"))

            elif box_type == b"stsd":
                f.seek(payload_start)
                data = f.read(declared_end - payload_start)
                entry_count = struct.unpack(">I", data[4:8])[0]
                entry_size, entry_type = struct.unpack(">I4s", data[8:16])
                log.info("%s  entries=%d first_entry='%s' size=%d", "  " * depth, entry_count,
                         entry_type.decode("latin1"), entry_size)
                if entry_type in (b"avc1", b"avc3", b"hvc1", b"hev1", b"mp4v", b"jpeg", b"mjpa"):
                    width, height = struct.unpack(">HH", data[16 + 24:16 + 28])
                    log.info("%s  VIDEO codec=%s resolution=%dx%d", "  " * depth,
                             entry_type.decode("latin1"), width, height)
                elif entry_type in (b"mp4a", b"ac-3", b"sowt", b"twos", b"ulaw", b"alaw"):
                    channels, sample_bits = struct.unpack(">HH", data[16 + 16:16 + 20])
                    rate = struct.unpack(">I", data[16 + 24:16 + 28])[0] >> 16
                    log.info("%s  AUDIO codec=%s channels=%d bits=%d samplerate=%d", "  " * depth,
                             entry_type.decode("latin1"), channels, sample_bits, rate)
                else:
                    log.info("%s  unknown sample entry type, raw head: %s", "  " * depth, data[8:48].hex())

            elif box_type == b"stts":
                f.seek(payload_start)
                data = f.read(declared_end - payload_start)
                count = struct.unpack(">I", data[4:8])[0]
                total = 0
                for i in range(min(count, 8)):
                    n, delta = struct.unpack(">II", data[8 + i * 8:16 + i * 8])
                    total += n
                    log.info("%s  entry %d: %d samples x delta %d", "  " * depth, i, n, delta)
                log.info("%s  stts entries=%d (showing max 8)", "  " * depth, count)

            elif box_type == b"stsz":
                f.seek(payload_start)
                data = f.read(12)
                fixed, count = struct.unpack(">II", data[4:12])
                log.info("%s  fixed_sample_size=%d sample_count=%d", "  " * depth, fixed, count)

            elif box_type in (b"stco", b"co64", b"stss", b"stsc", b"ctts"):
                f.seek(payload_start)
                data = f.read(8)
                log.info("%s  entry_count=%d", "  " * depth, struct.unpack(">I", data[4:8])[0])

            elif box_type == b"mdat":
                mdat_payload_start = payload_start
                mdat_payload_end = declared_end
                log.info("%s  mdat payload: %d bytes (%s)", "  " * depth, declared_end - payload_start,
                         "truncated/declared size too big" if truncated else "size looks consistent")

            elif box_type in (b"free", b"skip", b"wide"):
                log.info("%s  padding box", "  " * depth)

            else:
                f.seek(payload_start)
                log.info("%s  unhandled box, first bytes: %s", "  " * depth, f.read(min(24, declared_end - payload_start)).hex())

        log.info("Top level order: %s", " -> ".join(top_level_seen))
        if "moov" not in top_level_seen:
            log.warning("NO moov box found -> file cannot be played, it must be rebuilt")
        if top_level_seen and top_level_seen[0] == "ftyp" and "moov" in top_level_seen:
            log.info("moov is %s mdat", "after" if top_level_seen.index("moov") > top_level_seen.index("mdat") else "before")

        # Probe mdat for length-prefixed NAL units
        if mdat_payload_start is not None:
            log.info("-" * 78)
            log.info("Probing mdat payload at offset %d for 4-byte length-prefixed NAL units", mdat_payload_start)
            p = mdat_payload_start
            for n in range(40):
                if p + 5 > mdat_payload_end:
                    log.info("NAL #%d: reached end of data at offset %d", n, p)
                    break
                f.seek(p)
                head = f.read(5)
                nal_len = struct.unpack(">I", head[:4])[0]
                b0 = head[4]
                h264_type = b0 & 0x1F
                h265_type = (b0 >> 1) & 0x3F
                forbidden = b0 >> 7
                valid = 0 < nal_len <= (mdat_payload_end - p - 4) and forbidden == 0
                log.info("NAL #%d @%d len=%d first_byte=0x%02x h264_type=%d h265_type=%d %s",
                         n, p, nal_len, b0, h264_type, h265_type, "ok" if valid else "INVALID/END")
                if not valid:
                    log.info("  raw bytes here: %s", head.hex())
                    break
                p += 4 + nal_len

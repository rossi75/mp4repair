#!/usr/bin/env python3
"""
mp4probe.py - step 2 of the dashcam repair tool: deep probe.

Usage:  python3 mp4probe.py good1.mp4 [good2.mp4 ...] broken.mp4

Give the intact files FIRST: the SPS/PPS and NAL layout learned from them are
searched for in the broken file afterwards.
Stdlib only, no helper functions, verbose on purpose, log output in English.
"""
import sys
import os
import re
import mmap
import struct
import logging

logging.basicConfig(level=logging.DEBUG, format="%(asctime)s %(levelname)-7s %(message)s")
log = logging.getLogger("mp4probe")

CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}

if len(sys.argv) < 2:
    print("usage: mp4probe.py good1.mp4 [good2.mp4 ...] broken.mp4")
    sys.exit(1)

ref_sps = None
ref_pps = None
ref_len_size = 4

for path in sys.argv[1:]:
    size_total = os.path.getsize(path)
    log.info("=" * 78)
    log.info("Probing %s (%d bytes, size mod 4096 = %d)", path, size_total, size_total % 4096)

    tracks = []
    gps_payload = None
    mdat_start = None
    mdat_end = None
    has_moov = False

    f = open(path, "rb")

    # ---------------------------------------------------------------- parse boxes
    stack = [[0, size_total, 0]]
    while stack:
        frame = stack[-1]
        pos, end, depth = frame
        if pos + 8 > end:
            stack.pop()
            continue
        f.seek(pos)
        box_size, box_type = struct.unpack(">I4s", f.read(8))
        header_len = 8
        if box_size == 1:
            box_size = struct.unpack(">Q", f.read(8))[0]
            header_len = 16
        elif box_size == 0 or box_size < header_len:
            log.warning("Box '%s' at %d has size field %d -> assuming it extends to the end",
                        box_type.decode("latin1"), pos, box_size)
            box_size = end - pos
        box_end = min(pos + box_size, end)
        truncated = pos + box_size > end
        frame[0] = box_end
        payload_start = pos + header_len
        name = box_type.decode("latin1")

        if depth == 0:
            log.info("top-level [%s] offset=%d declared_size=%d%s", name, pos, box_size,
                     "  <-- TRUNCATED" if truncated else "")
        if box_type == b"mdat":
            mdat_start = payload_start
            mdat_end = box_end
            log.info("  mdat payload range %d..%d", mdat_start, mdat_end)
        elif box_type == b"moov":
            has_moov = True

        if box_type in CONTAINERS:
            stack.append([payload_start, box_end, depth + 1])
            if box_type == b"trak":
                tracks.append({"handler": None, "stsd": b"", "stsz": [], "off": [],
                               "stss": [], "stts": [], "stsc": []})
            continue

        if box_type in (b"hdlr", b"stsd", b"stsz", b"stco", b"co64", b"stss", b"stts", b"stsc", b"gps "):
            f.seek(payload_start)
            data = f.read(box_end - payload_start)
            if box_type == b"gps ":
                gps_payload = data
            elif tracks:
                trk = tracks[-1]
                if box_type == b"hdlr" and trk["handler"] is None:
                    trk["handler"] = data[8:12].decode("latin1")
                elif box_type == b"stsd":
                    trk["stsd"] = data
                elif box_type == b"stsz":
                    fixed, count = struct.unpack(">II", data[4:12])
                    if fixed:
                        trk["stsz"] = [fixed] * count
                    else:
                        trk["stsz"] = list(struct.unpack(">%dI" % count, data[12:12 + 4 * count]))
                elif box_type == b"stco":
                    count = struct.unpack(">I", data[4:8])[0]
                    trk["off"] = list(struct.unpack(">%dI" % count, data[8:8 + 4 * count]))
                elif box_type == b"co64":
                    count = struct.unpack(">I", data[4:8])[0]
                    trk["off"] = list(struct.unpack(">%dQ" % count, data[8:8 + 8 * count]))
                elif box_type == b"stss":
                    count = struct.unpack(">I", data[4:8])[0]
                    trk["stss"] = list(struct.unpack(">%dI" % count, data[8:8 + 4 * count]))
                elif box_type == b"stts":
                    count = struct.unpack(">I", data[4:8])[0]
                    trk["stts"] = [struct.unpack(">II", data[8 + 8 * i:16 + 8 * i]) for i in range(count)]
                elif box_type == b"stsc":
                    count = struct.unpack(">I", data[4:8])[0]
                    trk["stsc"] = [struct.unpack(">III", data[8 + 12 * i:20 + 12 * i]) for i in range(count)]

    if mdat_start is None:
        log.error("No mdat box found in %s, nothing to probe", path)
        continue

    # ---------------------------------------------------------------- intact file
    if has_moov:
        log.info("moov present -> treating %s as an INTACT reference file", path)
        len_size = 4
        for ti, trk in enumerate(tracks):
            log.info("-" * 78)
            log.info("Track %d: handler=%s samples=%d chunk_offsets=%d sync_samples=%d",
                     ti, trk["handler"], len(trk["stsz"]), len(trk["off"]), len(trk["stss"]))
            log.info("  stsd raw (%d bytes): %s", len(trk["stsd"]), trk["stsd"].hex())
            log.info("  stts (count, delta): %s", trk["stts"][:8])
            log.info("  stsc (first_chunk, samples_per_chunk, desc): %s", trk["stsc"][:8])
            log.info("  first 12 sample sizes: %s", trk["stsz"][:12])
            log.info("  first 12 chunk offsets: %s", trk["off"][:12])
            log.info("  first 12 sync samples (1-based): %s", trk["stss"][:12])
            if trk["stss"]:
                log.info("  distinct GOP lengths: %s",
                         sorted(set(trk["stss"][i + 1] - trk["stss"][i] for i in range(len(trk["stss"]) - 1))))
            if trk["stsz"]:
                log.info("  sample size min=%d max=%d sum=%d", min(trk["stsz"]), max(trk["stsz"]), sum(trk["stsz"]))

            avcc = trk["stsd"].find(b"avcC")
            if avcc >= 0:
                b = trk["stsd"][avcc + 4:]
                len_size = (b[4] & 3) + 1
                n_sps = b[5] & 0x1F
                p = 6
                sps_list = []
                for _ in range(n_sps):
                    sl = struct.unpack(">H", b[p:p + 2])[0]
                    sps_list.append(b[p + 2:p + 2 + sl])
                    p += 2 + sl
                n_pps = b[p]
                p += 1
                pps_list = []
                for _ in range(n_pps):
                    pl = struct.unpack(">H", b[p:p + 2])[0]
                    pps_list.append(b[p + 2:p + 2 + pl])
                    p += 2 + pl
                log.info("  avcC: profile=%d compat=0x%02x level=%d nal_length_size=%d",
                         b[1], b[2], b[3], len_size)
                for s in sps_list:
                    log.info("  avcC SPS (%d bytes): %s", len(s), s.hex())
                for s in pps_list:
                    log.info("  avcC PPS (%d bytes): %s", len(s), s.hex())
                if ref_sps is None and sps_list:
                    ref_sps = sps_list[0]
                    ref_pps = pps_list[0] if pps_list else None
                    ref_len_size = len_size
                    log.info("  -> stored SPS/PPS/nal_length_size as reference for broken-file search")
            esds = trk["stsd"].find(b"esds")
            if esds >= 0:
                log.info("  esds payload: %s", trk["stsd"][esds + 4:].hex())

        # interleaving map: expand stsc/chunk offsets/sample sizes into absolute sample offsets
        samples = []
        for ti, trk in enumerate(tracks):
            trk["soff"] = []
            si = 0
            ei = 0
            for ci in range(len(trk["off"])):
                while ei + 1 < len(trk["stsc"]) and trk["stsc"][ei + 1][0] <= ci + 1:
                    ei += 1
                off = trk["off"][ci]
                for _ in range(trk["stsc"][ei][1]):
                    if si >= len(trk["stsz"]):
                        break
                    trk["soff"].append(off)
                    samples.append((off, trk["stsz"][si], ti, si))
                    off += trk["stsz"][si]
                    si += 1
            log.info("Track %d: %d chunks expanded to %d sample offsets (stsz has %d)%s", ti, len(trk["off"]),
                     len(trk["soff"]), len(trk["stsz"]),
                     "" if si == len(trk["stsz"]) else "  <-- MISMATCH, stsc/stco/stsz inconsistent")
        samples.sort()

        log.info("-" * 78)
        log.info("Interleaving map, first 40 samples in file order:")
        prev_end = mdat_start
        gap_sizes = {}
        gap_examples = []
        for n, (off, size, ti, si) in enumerate(samples):
            gap = off - prev_end
            if gap != 0:
                gap_sizes[gap] = gap_sizes.get(gap, 0) + 1
                if len(gap_examples) < 6:
                    gap_examples.append((prev_end, gap))
            if n < 40:
                f.seek(off)
                head = f.read(min(size, 16))
                log.info("  #%d track=%d(%s) sample=%d offset=%d (mdat+%d) size=%d gap_before=%d head=%s",
                         n, ti, tracks[ti]["handler"], si, off, off - mdat_start, size, gap, head.hex())
            prev_end = off + size
        log.info("Gaps between samples: %d distinct sizes, most frequent (size, count): %s",
                 len(gap_sizes), sorted(gap_sizes.items(), key=lambda kv: -kv[1])[:10])
        log.info("Last sample ends at %d, mdat payload ends at %d (difference %d)",
                 prev_end, mdat_end, mdat_end - prev_end)
        for g_off, g_len in gap_examples:
            f.seek(g_off)
            log.info("  gap example at %d, %d bytes: %s", g_off, g_len, f.read(max(0, min(g_len, 64))).hex())

        # NAL structure of the first video samples
        for ti, trk in enumerate(tracks):
            if trk["handler"] != "vide":
                continue
            log.info("-" * 78)
            log.info("NAL structure of the first 20 video samples (type:length), nal_length_size=%d", len_size)
            for si in range(min(20, len(trk["stsz"]))):
                f.seek(trk["soff"][si])
                data = f.read(trk["stsz"][si])
                p = 0
                nals = []
                while p + len_size <= len(data):
                    nl = int.from_bytes(data[p:p + len_size], "big")
                    if nl == 0 or p + len_size + nl > len(data):
                        nals.append("BAD(len=%d)" % nl)
                        break
                    nals.append("%d:%d" % (data[p + len_size] & 0x1F, nl))
                    p += len_size + nl
                log.info("  video sample %d: size=%d consumed=%d sync=%s NALs=[%s]", si, len(data), p,
                         (si + 1) in trk["stss"], " ".join(nals))

        # gps box
        if gps_payload is not None:
            log.info("-" * 78)
            log.info("gps box payload: %d bytes", len(gps_payload))
            words = struct.unpack(">%dI" % (len(gps_payload) // 4), gps_payload[:len(gps_payload) // 4 * 4])
            log.info("  first 40 big-endian 32-bit words: %s", list(words[:40]))
            shown = 0
            for wi, w in enumerate(words):
                if 1024 <= w < size_total - 32 and shown < 8:
                    f.seek(w)
                    log.info("  word[%d]=%d could be a file offset, bytes there: %s", wi, w, f.read(32).hex())
                    shown += 1

    # ---------------------------------------------------------------- broken file
    else:
        log.warning("NO moov -> treating %s as a BROKEN file", path)
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        log.info("first 128 bytes of mdat payload: %s", mm[mdat_start:mdat_start + 128].hex())
        head_block = mm[mdat_start:mdat_start + 65536]
        log.info("zero bytes at the very start of the mdat payload: %d", len(head_block) - len(head_block.lstrip(b"\x00")))
        tail_block = mm[max(0, size_total - 65536):]
        log.info("last 64 bytes of file: %s", tail_block[-64:].hex())
        log.info("trailing zero bytes (checked within last 64 KiB): %d", len(tail_block) - len(tail_block.rstrip(b"\x00")))

        if ref_sps is None:
            log.warning("No reference SPS known (pass an intact file before the broken one) -> skipping SPS search")
        else:
            hits = []
            p = mdat_start
            while True:
                p = mm.find(ref_sps, p)
                if p < 0:
                    break
                hits.append(p)
                p += 1
            log.info("Reference SPS (%d bytes) found %d times in the broken file", len(ref_sps), len(hits))
            for i, h in enumerate(hits[:12]):
                log.info("  SPS hit #%d at %d (mdat+%d), distance to previous hit %d, 8 bytes before: %s",
                         i, h, h - mdat_start, h - hits[i - 1] if i else 0, mm[max(0, h - 8):h].hex())
            if ref_pps is not None:
                pps_count = 0
                p = mdat_start
                while True:
                    p = mm.find(ref_pps, p)
                    if p < 0:
                        break
                    pps_count += 1
                    p += 1
                log.info("Reference PPS found %d times", pps_count)
            if not hits:
                log.warning("SPS is not repeated in-band -> must sync on IDR slices instead (see candidates below)")

        # IDR slice candidates: 4-byte length (< 1 MiB) followed by NAL header 0x65
        rx = re.compile(rb"\x00[\x00-\x0f]..\x65", re.DOTALL)
        cands = []
        for m in rx.finditer(mm, mdat_start):
            i = m.start()
            nl = int.from_bytes(mm[i:i + 4], "big")
            if 200 < nl and i + 4 + nl <= size_total:
                cands.append((i, nl))
        log.info("IDR slice candidates (length prefix + 0x65): %d", len(cands))
        for i, (c_off, c_len) in enumerate(cands[:20]):
            log.info("  candidate #%d at %d (mdat+%d) nal_len=%d distance to previous %d",
                     i, c_off, c_off - mdat_start, c_len, c_off - cands[i - 1][0] if i else 0)

    f.close()

log.info("Done.")

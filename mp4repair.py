#!/usr/bin/env python3
"""
mp4repair.py - rebuild the missing 'moov' box of a truncated Novatek dashcam MP4.

Usage:
    python3 mp4repair.py --reference intact.mp4 broken.mp4 [-o fixed.mp4] [--decode-test]

How it works
    1. Parse the intact reference file: codec setup (stsd), timescales, frame deltas,
       audio sample size, position of the first sample, 'gps ' block table.
    2. Scan the mdat of the REFERENCE with the same scanner that is used for the broken
       file and compare the result with the reference's own index (self-test).
    3. Scan the mdat of the broken file sample by sample: video samples (4-byte length +
       H.264 NAL), fixed-size audio samples, embedded 'free' blocks (8 KiB info, 16 KiB GPS),
       4-byte alignment padding. Scanning stops at the first incomplete/unknown element.
    4. Rebuild stts/stss/stsz/co64/gps tables and durations on top of the reference moov,
       fix the mdat size, cut the garbage tail, append the new moov.

Stdlib only, no helper functions, very verbose on purpose. Log output is English.
"""
import argparse
import os
import sys
import struct
import mmap
import shutil
import logging
import subprocess

ap = argparse.ArgumentParser(description="Rebuild the moov box of a truncated dashcam MP4 using an intact reference file.")
ap.add_argument("broken", help="truncated MP4 file without moov")
ap.add_argument("-r", "--reference", required=True, help="intact MP4 from the same camera with the same settings")
ap.add_argument("-o", "--output", help="output file (default: <broken>.repaired.mp4)")
ap.add_argument("--first-offset", type=int, help="absolute offset of the first video sample in the broken file (default: taken from the reference)")
ap.add_argument("--decode-test", action="store_true", help="after writing, decode the whole file with ffmpeg and report errors")
ap.add_argument("--force", action="store_true", help="continue even if the self-test on the reference file fails")
ap.add_argument("-q", "--quiet", action="store_true", help="do not log every single sample")
args = ap.parse_args()

logging.basicConfig(level=logging.INFO if args.quiet else logging.DEBUG,
                    format="%(asctime)s %(levelname)-7s %(message)s")
log = logging.getLogger("mp4repair")

DESCEND = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}

# =============================================================================
# STEP 1: parse the reference file
# =============================================================================
ref_path = args.reference
ref_size = os.path.getsize(ref_path)
log.info("=" * 78)
log.info("STEP 1: parsing reference file %s (%d bytes)", ref_path, ref_size)

ref = open(ref_path, "rb")
boxes = []          # flat pre-order list of all boxes inside moov (incl. moov itself)
tracks = []
ref_mdat = None     # (box start, payload start, payload end)
ref_gps = None
ref_mvhd_ts = None
stack = [[0, ref_size, 0, -1, False]]   # pos, end, depth, track index, inside moov
while stack:
    frame = stack[-1]
    pos, end, depth, tidx, in_moov = frame
    if pos + 8 > end:
        stack.pop()
        continue
    ref.seek(pos)
    size, typ = struct.unpack(">I4s", ref.read(8))
    hl = 8
    if size == 1:
        size = struct.unpack(">Q", ref.read(8))[0]
        hl = 16
    elif size == 0:
        size = end - pos
    if size < hl or pos + size > end:
        log.error("reference: invalid box '%s' at offset %d (size %d)", typ.decode("latin1"), pos, size)
        sys.exit(1)
    box_end = pos + size
    frame[0] = box_end
    name = typ.decode("latin1")

    if depth == 0:
        log.info("reference top-level [%s] offset=%d size=%d", name, pos, size)
        if typ == b"mdat":
            ref_mdat = (pos, pos + hl, box_end)
    if not (in_moov or (typ == b"moov" and depth == 0)):
        continue

    if typ == b"trak":
        tracks.append({"handler": None, "mdhd_ts": None, "stsd": b"", "stts": [], "stsz": [],
                       "off": [], "stss": [], "stsc": []})
        tidx = len(tracks) - 1
    boxes.append({"type": typ, "start": pos, "hl": hl, "end": box_end, "track": tidx})
    if typ in DESCEND:
        stack.append([pos + hl, box_end, depth + 1, tidx, True])
        continue

    ref.seek(pos + hl)
    data = ref.read(box_end - pos - hl)
    if typ == b"gps ":
        ref_gps = data
    elif typ == b"mvhd":
        ref_mvhd_ts = struct.unpack(">I", data[12:16])[0]
    elif tidx >= 0:
        trk = tracks[tidx]
        if typ == b"hdlr" and trk["handler"] is None:
            trk["handler"] = data[8:12].decode("latin1")
        elif typ == b"mdhd":
            trk["mdhd_ts"] = struct.unpack(">I", data[12:16])[0]
        elif typ == b"stsd":
            trk["stsd"] = data
        elif typ == b"stts":
            n = struct.unpack(">I", data[4:8])[0]
            trk["stts"] = [struct.unpack(">II", data[8 + 8 * i:16 + 8 * i]) for i in range(n)]
        elif typ == b"stsc":
            n = struct.unpack(">I", data[4:8])[0]
            trk["stsc"] = [struct.unpack(">III", data[8 + 12 * i:20 + 12 * i]) for i in range(n)]
        elif typ == b"stsz":
            fixed, n = struct.unpack(">II", data[4:12])
            trk["stsz"] = [fixed] * n if fixed else list(struct.unpack(">%dI" % n, data[12:12 + 4 * n]))
        elif typ == b"stco":
            n = struct.unpack(">I", data[4:8])[0]
            trk["off"] = list(struct.unpack(">%dI" % n, data[8:8 + 4 * n]))
        elif typ == b"co64":
            n = struct.unpack(">I", data[4:8])[0]
            trk["off"] = list(struct.unpack(">%dQ" % n, data[8:8 + 8 * n]))
        elif typ == b"stss":
            n = struct.unpack(">I", data[4:8])[0]
            trk["sync"] = list(struct.unpack(">%dI" % n, data[8:8 + 4 * n]))
            trk["stss"] = trk["sync"]

if ref_mdat is None or not tracks or ref_gps is None or ref_mvhd_ts is None:
    log.error("reference file lacks mdat, tracks, mvhd or the 'gps ' box - is it an intact Novatek file?")
    sys.exit(1)

# =============================================================================
# STEP 2: learn parameters from the reference
# =============================================================================
log.info("=" * 78)
log.info("STEP 2: learning stream parameters from the reference")
vt = [i for i, t in enumerate(tracks) if t["handler"] == "vide"]
at = [i for i, t in enumerate(tracks) if t["handler"] == "soun"]
if len(vt) != 1 or len(at) != 1:
    log.error("expected exactly one video and one audio track, found video=%d audio=%d", len(vt), len(at))
    sys.exit(1)
vt = vt[0]
at = at[0]
V = tracks[vt]
A = tracks[at]
for t in (V, A):
    if t["stsc"] != [(1, 1, 1)]:
        log.error("reference uses chunk layout %s instead of one sample per chunk - not supported", t["stsc"])
        sys.exit(1)
    if len(t["stts"]) != 1:
        log.error("reference has %d stts entries (expected 1: constant frame duration) - not supported", len(t["stts"]))
        sys.exit(1)
    if len(t["off"]) != len(t["stsz"]):
        log.error("reference: chunk count %d != sample count %d", len(t["off"]), len(t["stsz"]))
        sys.exit(1)

delta_v = V["stts"][0][1]
delta_a = A["stts"][0][1]
audio_sizes = sorted(set(A["stsz"]))
if len(audio_sizes) != 1:
    log.error("audio samples have varying sizes %s - not supported", audio_sizes[:10])
    sys.exit(1)
audio_size = audio_sizes[0]
max_video = max(2 * max(V["stsz"]), 1 << 20)
audio_first = set()
for off in A["off"]:
    ref.seek(off)
    audio_first.add(ref.read(1)[0])
log.info("movie timescale=%d, video: track=%d timescale=%d frame_delta=%d (%.3f fps) samples=%d sync=%d",
         ref_mvhd_ts, vt, V["mdhd_ts"], delta_v, V["mdhd_ts"] / delta_v, len(V["stsz"]), len(V["stss"]))
log.info("audio: track=%d timescale=%d frame_delta=%d fixed_sample_size=%d samples=%d",
         at, A["mdhd_ts"], delta_a, audio_size, len(A["stsz"]))
log.info("audio sample first-byte values seen in reference: %s", sorted("0x%02x" % b for b in audio_first))
ref_sps = None
ref_pps = None
avcc_pos = V["stsd"].find(b"avcC")
if avcc_pos >= 0:
    avcc = V["stsd"][avcc_pos + 4:]
    sps_len = struct.unpack(">H", avcc[6:8])[0]
    ref_sps = avcc[8:8 + sps_len]
    pps_len = struct.unpack(">H", avcc[9 + sps_len:11 + sps_len])[0]
    ref_pps = avcc[11 + sps_len:11 + sps_len + pps_len]
    log.info("reference avcC: profile=%d level=%d nal_length_size=%d", avcc[1], avcc[3], (avcc[4] & 3) + 1)
    log.info("reference avcC SPS (%d bytes): %s", len(ref_sps), ref_sps.hex())
    log.info("reference avcC PPS (%d bytes): %s", len(ref_pps), ref_pps.hex())
else:
    log.warning("no avcC box found in the reference video stsd - cannot cross-check SPS/PPS")
log.info("largest video sample in reference: %d bytes -> accepting video samples up to %d bytes", max(V["stsz"]), max_video)
log.info("first video sample in reference at absolute offset %d", V["off"][0])
log.info("reference mdat: box at %d, payload %d..%d", ref_mdat[0], ref_mdat[1], ref_mdat[2])

ref_gps_words = struct.unpack(">%dI" % (len(ref_gps) // 4), ref_gps[:len(ref_gps) // 4 * 4])
ref_gps_pairs = [(ref_gps_words[2 + 2 * i], ref_gps_words[3 + 2 * i]) for i in range((len(ref_gps_words) - 2) // 2)]
log.info("reference gps box: header words %s, declared count %d, %d (offset,size) pairs, first pairs %s",
         ref_gps_words[:2], ref_gps_words[1], len(ref_gps_pairs), ref_gps_pairs[:4])
gps_ok = 0
for g_off, g_len in ref_gps_pairs:
    ref.seek(g_off)
    g_head = ref.read(12)
    if len(g_head) == 12 and struct.unpack(">I", g_head[:4])[0] == g_len and g_head[4:8] == b"free" and g_head[8:12] == b"GPS ":
        gps_ok += 1
log.info("reference gps table check: %d of %d entries point to a 'free' box tagged 'GPS ' with matching size", gps_ok, len(ref_gps_pairs))
if gps_ok != len(ref_gps_pairs):
    log.warning("gps table semantics differ from expectation; the rebuilt gps box may be wrong")

# =============================================================================
# STEP 3: top-level structure of the broken file
# =============================================================================
broken_path = args.broken
broken_size = os.path.getsize(broken_path)
log.info("=" * 78)
log.info("STEP 3: top-level structure of the broken file %s (%d bytes, mod 4096 = %d)",
         broken_path, broken_size, broken_size % 4096)
bf = open(broken_path, "rb")
pos = 0
b_mdat_hdr = None
b_mdat_payload = None
while pos + 8 <= broken_size:
    bf.seek(pos)
    size, typ = struct.unpack(">I4s", bf.read(8))
    log.info("broken top-level [%s] offset=%d size_field=%d", typ.decode("latin1"), pos, size)
    if typ == b"mdat":
        b_mdat_hdr = pos
        b_mdat_payload = pos + 8
        log.info("  mdat found; its size field is ignored and will be rewritten")
        break
    if typ == b"moov":
        log.error("the file already contains a moov box - nothing to repair")
        sys.exit(1)
    if size < 8:
        log.error("invalid box size %d before mdat", size)
        sys.exit(1)
    pos += size
if b_mdat_hdr is None:
    log.error("no mdat box found in the broken file")
    sys.exit(1)

# =============================================================================
# STEP 4: scan mdat of reference (self-test) and of the broken file
# =============================================================================
targets = [("REFERENCE", ref_path, V["off"][0], ref_mdat[2]),
           ("BROKEN", broken_path, args.first_offset if args.first_offset is not None else V["off"][0], broken_size)]
scans = {}
for label, spath, start_off, limit in targets:
    log.info("=" * 78)
    log.info("STEP 4 [%s]: scanning %s from offset %d up to %d", label, spath, start_off, limit)
    sf = open(spath, "rb")
    mm = mmap.mmap(sf.fileno(), 0, access=mmap.ACCESS_READ)

    if label == "BROKEN":
        l0 = int.from_bytes(mm[start_off:start_off + 4], "big")
        n0 = mm[start_off + 4]
        if 0 < l0 <= max_video and (n0 & 0x1F) == 5:
            log.info("first sample check at %d: IDR NAL of %d bytes - OK", start_off, l0)
        else:
            log.warning("no IDR sample at %d (length field %d, NAL byte 0x%02x); searching for the first IDR sample", start_off, l0, n0)
            found = None
            for q in range((b_mdat_payload + 3) & ~3, min(limit, b_mdat_payload + 16 * 1024 * 1024) - 8, 4):
                if mm[q + 4] == 0x65 and mm[q] == 0:
                    lq = int.from_bytes(mm[q:q + 4], "big")
                    if 10000 <= lq <= max_video:
                        found = q
                        break
            if found is None:
                log.error("could not locate the first IDR sample; use --first-offset")
                sys.exit(1)
            start_off = found
            log.warning("using first IDR candidate at offset %d", start_off)

    vid = []        # (offset, size, is_idr)
    aud = []        # offset
    gps = []        # (offset, size)
    infos = []      # (offset, size, tag)
    p = start_off
    valid_end = start_off
    stop_reason = None
    while True:
        prev_end = p
        p = (p + 3) & ~3
        if p + 8 > limit:
            stop_reason = "end of scan range reached (%d bytes left)" % (limit - p)
            break
        length = int.from_bytes(mm[p:p + 4], "big")
        fourcc = bytes(mm[p + 4:p + 8])
        pad = p - prev_end

        if fourcc == b"free" and 16 <= length <= (1 << 20):
            if p + length > limit:
                stop_reason = "incomplete 'free' block at %d (declares %d bytes, only %d left) - dropped" % (p, length, limit - p)
                break
            tag = bytes(mm[p + 8:p + 12])
            if tag == b"GPS ":
                gps.append((p, length))
                log.debug("F GPS  #%d offset=%d size=%d pad=%d", len(gps), p, length, pad)
            else:
                infos.append((p, length, tag))
                log.debug("F info #%d offset=%d size=%d tag=%s pad=%d", len(infos), p, length, tag.hex(), pad)
            p += length
            valid_end = p
            continue

        nal = mm[p + 4]
        if 0 < length <= max_video and (nal & 0x80) == 0 and (nal & 0x1F) in (1, 5):
            if p + 4 + length > limit:
                stop_reason = "incomplete video sample at %d (declares %d bytes, only %d left) - dropped" % (p, 4 + length, limit - p)
                break
            vid.append((p, 4 + length, (nal & 0x1F) == 5))
            log.debug("V #%d offset=%d size=%d nal=0x%02x %s pad=%d", len(vid), p, 4 + length, nal,
                      "IDR" if (nal & 0x1F) == 5 else "P", pad)
            p += 4 + length
            valid_end = p
            continue

        if mm[p] in audio_first and bytes(mm[p:p + 4]) != b"\x00\x00\x00\x00":
            if p + audio_size > limit:
                stop_reason = "incomplete audio sample at %d (needs %d bytes, only %d left) - dropped" % (p, audio_size, limit - p)
                break
            aud.append(p)
            log.debug("A #%d offset=%d size=%d head=%s pad=%d", len(aud), p, audio_size, bytes(mm[p:p + 4]).hex(), pad)
            p += audio_size
            valid_end = p
            continue

        stop_reason = "unrecognised data at %d (length field %d, next bytes %s)" % (p, length, bytes(mm[p:p + 32]).hex())
        break

    log.info("SCAN %s finished: %s", label, stop_reason)
    log.info("SCAN %s result: %d video samples (%d IDR), %d audio samples, %d GPS blocks, %d info blocks, valid data ends at %d",
             label, len(vid), sum(1 for v in vid if v[2]), len(aud), len(gps), len(infos), valid_end)
    log.info("SCAN %s: %d bytes after the last valid element are discarded", label, limit - valid_end)
    scans[label] = {"vid": vid, "aud": aud, "gps": gps, "end": valid_end, "start": start_off}

    # ---- self-test against the reference index
    if label == "REFERENCE":
        problems = 0
        nv = len(V["stsz"])
        na = len(A["stsz"])
        if len(vid) < nv:
            log.error("SELF-TEST: scanner found only %d video samples, the index lists %d", len(vid), nv)
            problems += 1
        for i in range(min(nv, len(vid))):
            if vid[i][0] != V["off"][i] or vid[i][1] != V["stsz"][i]:
                log.error("SELF-TEST: video sample %d differs: scanned offset=%d size=%d, index offset=%d size=%d",
                          i, vid[i][0], vid[i][1], V["off"][i], V["stsz"][i])
                problems += 1
                break
        scan_sync = [i + 1 for i, v in enumerate(vid[:nv]) if v[2]]
        if scan_sync != V["stss"]:
            log.error("SELF-TEST: sync sample list differs (scanned %d, index %d entries)", len(scan_sync), len(V["stss"]))
            problems += 1
        if len(aud) < na:
            log.error("SELF-TEST: scanner found only %d audio samples, the index lists %d", len(aud), na)
            problems += 1
        for i in range(min(na, len(aud))):
            if aud[i] != A["off"][i]:
                log.error("SELF-TEST: audio sample %d differs: scanned offset=%d, index offset=%d", i, aud[i], A["off"][i])
                problems += 1
                break
        if gps[:len(ref_gps_pairs)] != ref_gps_pairs:
            log.error("SELF-TEST: GPS block list differs from the gps table (scanned %d, table %d)", len(gps), len(ref_gps_pairs))
            problems += 1
        if len(vid) > nv or len(aud) > na or len(gps) > len(ref_gps_pairs):
            log.warning("SELF-TEST: scanner found MORE data after the indexed samples: +%d video, +%d audio, +%d gps",
                        len(vid) - nv, len(aud) - na, len(gps) - len(ref_gps_pairs))
            for v in vid[nv:nv + 5]:
                log.warning("  extra video sample offset=%d size=%d idr=%s", v[0], v[1], v[2])
        if problems == 0:
            log.info("SELF-TEST PASSED: the scanner reproduces the reference index exactly (video, audio, sync, gps)")
        elif args.force:
            log.warning("SELF-TEST FAILED with %d problem(s) but --force was given, continuing", problems)
        else:
            log.error("SELF-TEST FAILED with %d problem(s); aborting (use --force to continue anyway)", problems)
            sys.exit(2)
    # ---- cross-check: SPS stored in the embedded 'free' blocks vs. SPS in the reference avcC
    if ref_sps is not None:
        sps_same = 0
        sps_diff = []
        sps_none = 0
        for fo, fl in gps + [(o, l) for o, l, _ in infos]:
            blk = bytes(mm[fo:fo + fl])
            ix = blk.find(b"\x00\x00\x00\x01\x67")
            if ix < 0:
                sps_none += 1
                continue
            ex = blk.find(b"\x00\x00\x00\x01", ix + 4)
            found = blk[ix + 4:ex if ex >= 0 else len(blk)]
            if found == ref_sps:
                sps_same += 1
            else:
                sps_diff.append((fo, found[:48].hex()))
        log.info("SPS cross-check %s: in-band SPS identical to reference avcC in %d block(s), different in %d, absent in %d",
                 label, sps_same, len(sps_diff), sps_none)
        for fo, hx in sps_diff[:3]:
            log.warning("  block at %d holds a DIFFERENT SPS: %s", fo, hx)
        if sps_diff and label == "BROKEN" and not args.force:
            log.error("the broken file was recorded with a different SPS than the reference (other resolution/profile/camera setting). "
                      "Use a reference recorded with the same settings, or --force to continue anyway.")
            sys.exit(4)
        if not sps_same and not sps_diff:
            log.info("SPS cross-check %s: no in-band SPS found, cannot verify the codec parameters", label)
    mm.close()
    sf.close()

B = scans["BROKEN"]
if not B["vid"] or not B["vid"][0][2]:
    log.error("broken file contains no decodable video start (first video sample is not an IDR frame)")
    sys.exit(3)

# =============================================================================
# STEP 5: rebuild the moov
# =============================================================================
log.info("=" * 78)
log.info("STEP 5: building the new moov")
nv = len(B["vid"])
na = len(B["aud"])
sync = [i + 1 for i, v in enumerate(B["vid"]) if v[2]]
dur_media = {vt: nv * delta_v, at: na * delta_a}
dur_track = {vt: dur_media[vt] * ref_mvhd_ts // V["mdhd_ts"], at: dur_media[at] * ref_mvhd_ts // A["mdhd_ts"]}
dur_movie = max(dur_track.values())
log.info("video: %d samples, %d sync samples, media duration %d (%.2f s)", nv, len(sync), dur_media[vt], dur_media[vt] / V["mdhd_ts"])
log.info("audio: %d samples, media duration %d (%.2f s)", na, dur_media[at], dur_media[at] / A["mdhd_ts"])
log.info("movie duration %d (%.2f s)", dur_movie, dur_movie / ref_mvhd_ts)

out = bytearray()
open_stack = []
for b in boxes:
    while open_stack and open_stack[-1][1] <= b["start"]:
        hp, _ = open_stack.pop()
        struct.pack_into(">I", out, hp, len(out) - hp)
    typ = b["type"]
    tix = b["track"]
    if typ in DESCEND:
        open_stack.append([len(out), b["end"]])
        out += struct.pack(">I4s", 0, typ)
        continue
    if b["hl"] != 8:
        log.error("moov child '%s' uses a 64-bit box header - not supported", typ.decode("latin1"))
        sys.exit(1)
    ref.seek(b["start"] + 8)
    payload = bytearray(ref.read(b["end"] - b["start"] - 8))
    if typ in (b"mvhd", b"tkhd", b"mdhd") and payload[0] != 0:
        log.error("'%s' version %d not supported (only version 0)", typ.decode("latin1"), payload[0])
        sys.exit(1)
    if typ == b"mvhd":
        struct.pack_into(">I", payload, 16, dur_movie)
    elif typ == b"tkhd":
        struct.pack_into(">I", payload, 20, dur_track[tix])
    elif typ == b"mdhd":
        struct.pack_into(">I", payload, 16, dur_media[tix])
    elif typ == b"stts":
        payload = bytearray(struct.pack(">IIII", 0, 1, nv if tix == vt else na, delta_v if tix == vt else delta_a))
    elif typ == b"stss":
        payload = bytearray(struct.pack(">II", 0, len(sync)) + struct.pack(">%dI" % len(sync), *sync))
    elif typ == b"stsc":
        payload = bytearray(struct.pack(">IIIII", 0, 1, 1, 1, 1))
    elif typ == b"stsz":
        sizes = [v[1] for v in B["vid"]] if tix == vt else [audio_size] * na
        payload = bytearray(struct.pack(">III", 0, 0, len(sizes)) + struct.pack(">%dI" % len(sizes), *sizes))
    elif typ == b"co64":
        offs = [v[0] for v in B["vid"]] if tix == vt else B["aud"]
        payload = bytearray(struct.pack(">II", 0, len(offs)) + struct.pack(">%dQ" % len(offs), *offs))
    elif typ == b"stco":
        offs = [v[0] for v in B["vid"]] if tix == vt else B["aud"]
        payload = bytearray(struct.pack(">II", 0, len(offs)) + struct.pack(">%dI" % len(offs), *offs))
    elif typ == b"gps ":
        payload = bytearray(struct.pack(">II", ref_gps_words[0], len(B["gps"])))
        for g_off, g_len in B["gps"]:
            payload += struct.pack(">II", g_off, g_len)
    out += struct.pack(">I4s", 8 + len(payload), typ) + payload
    log.debug("moov: wrote [%s] track=%d payload=%d bytes", typ.decode("latin1"), tix, len(payload))
while open_stack:
    hp, _ = open_stack.pop()
    struct.pack_into(">I", out, hp, len(out) - hp)
log.info("new moov: %d bytes (reference moov had %d bytes)", len(out), boxes[0]["end"] - boxes[0]["start"])

# =============================================================================
# STEP 6: write the repaired file
# =============================================================================
out_path = args.output
if out_path is None:
    out_path = os.path.splitext(broken_path)[0] + ".repaired.mp4"
log.info("=" * 78)
log.info("STEP 6: writing %s", out_path)
new_mdat_size = B["end"] - b_mdat_hdr
if new_mdat_size > 0xFFFFFFFF:
    log.error("mdat larger than 4 GiB not supported")
    sys.exit(1)
log.info("copying bytes 0..%d (ftyp, skip) unchanged", b_mdat_hdr)
log.info("new mdat header: size=%d (payload %d bytes), data ends at original offset %d", new_mdat_size, new_mdat_size - 8, B["end"])
with open(out_path, "wb") as of:
    bf.seek(0)
    remaining = b_mdat_hdr
    while remaining > 0:
        chunk = bf.read(min(remaining, 8 << 20))
        of.write(chunk)
        remaining -= len(chunk)
    of.write(struct.pack(">I4s", new_mdat_size, b"mdat"))
    bf.seek(b_mdat_payload)
    remaining = B["end"] - b_mdat_payload
    copied = 0
    while remaining > 0:
        chunk = bf.read(min(remaining, 8 << 20))
        if not chunk:
            log.error("unexpected end of input while copying")
            sys.exit(1)
        of.write(chunk)
        remaining -= len(chunk)
        copied += len(chunk)
        log.debug("copied %d MiB of mdat payload", copied >> 20)
    log.info("appending moov at offset %d", of.tell())
    of.write(out)
out_size = os.path.getsize(out_path)
log.info("written %s: %d bytes (input was %d bytes)", out_path, out_size, broken_size)

# =============================================================================
# STEP 7: verification
# =============================================================================
log.info("=" * 78)
log.info("STEP 7: verification")
vf = open(out_path, "rb")
pos = 0
while pos + 8 <= out_size:
    vf.seek(pos)
    size, typ = struct.unpack(">I4s", vf.read(8))
    log.info("output top-level [%s] offset=%d size=%d", typ.decode("latin1"), pos, size)
    if size < 8:
        break
    pos += size
log.info("output ends at %d (file size %d) -> %s", pos, out_size, "structure consistent" if pos == out_size else "STRUCTURE MISMATCH")

if shutil.which("ffprobe"):
    log.info("running ffprobe")
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_type,codec_name,width,height,r_frame_rate,duration:format=duration",
                        "-of", "default=nw=1", out_path], capture_output=True, text=True)
    for line in (r.stdout + r.stderr).splitlines():
        log.info("ffprobe: %s", line)
    log.info("ffprobe exit code %d", r.returncode)
else:
    log.warning("ffprobe not found (apt install ffmpeg) - skipping external verification")

if args.decode_test:
    if shutil.which("ffmpeg"):
        log.info("decoding the complete file with ffmpeg (this can take a while)")
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", out_path, "-f", "null", "-"], capture_output=True, text=True)
        lines = (r.stdout + r.stderr).splitlines()
        for line in lines[:50]:
            log.info("ffmpeg: %s", line)
        log.info("ffmpeg decode finished: exit code %d, %d error line(s)", r.returncode, len(lines))
    else:
        log.warning("ffmpeg not found (apt install ffmpeg) - cannot run the decode test")

log.info("DONE: %d video frames (%.2f s), %d audio frames recovered", nv, dur_media[vt] / V["mdhd_ts"], na)

# mp4repair
repairs my (and yours?) dashcam videos


# mp4repair – repair truncated dashcam MP4 files (Novatek layout)

Dashcams record video until the power is cut. When you switch off the ignition, the last file is
simply cut off: the player shows nothing, VLC and Windows Media Player cannot even read the
resolution, and the file seems lost – although almost all of the video is still on the card.

`mp4repair.py` rebuilds the missing index of such files, using one intact file from the same
camera as a template. It is a single Python script without dependencies, and it is **very**
talkative on purpose, so you can see exactly what it finds and decides.

> **Tested on:** my own dashcam with a Novatek chipset. A file that ended abruptly after
> ignition-off was repaired and plays in VLC. I have not tested other cameras. If yours writes
> the same layout (see [What the files look like](#what-the-files-look-like)), it should work as well.
> The built-in self-test tells you quickly whether it does.

## Table of contents

- [Quick start](#quick-start)
- [The problem in detail](#the-problem-in-detail)
- [Why copying the metadata of another file does not work](#why-copying-the-metadata-of-another-file-does-not-work)
- [Other tools: untrunc](#other-tools-untrunc)
- [How mp4repair works](#how-mp4repair-works)
- [What the files look like](#what-the-files-look-like)
- [Usage](#usage)
- [Example output](#example-output)
- [Limitations](#limitations)
- [Diagnostic tools](#diagnostic-tools)
- [Privacy note](#privacy-note)
- [License](#license)

## Quick start

You need Python 3 (standard library only). `ffmpeg`/`ffprobe` are optional and only used for
verification.

```
python3 mp4repair.py --reference intact.MP4 broken.MP4
```

- `intact.MP4`: any complete file from the **same camera with the same settings** (resolution,
  frame rate, audio on/off). The camera recorded it normally, so it has the index at its end.
- `broken.MP4`: the file that ends abruptly.

The result is written next to the broken file as `broken.repaired.mp4` (change with `-o`).
The original is never modified.

Optional, for a full check of the result (needs `apt install ffmpeg`):

```
python3 mp4repair.py -r intact.MP4 broken.MP4 --decode-test
```

## The problem in detail

### How an MP4 file is organised

An MP4 file is a sequence of *boxes* (also called atoms). Each box starts with 4 bytes of size
and a 4-byte type. Three of them matter here:

| Box    | Content |
|--------|---------|
| `ftyp` | File type and brands. Tiny, at the very start. |
| `mdat` | The media data: all video frames and audio packets, one after another. There is **no** index inside. |
| `moov` | The "table of contents": codec (e.g. H.264), resolution, frame rate, duration, and – most importantly – the **sample tables** that tell a player where each frame starts and how long it is. |

Without the `moov` box a player has no idea what is inside the `mdat`: it does not know the
codec, the resolution or where the first frame begins.

### What a dashcam does

A camera that writes a file *while* recording does not know the final frame positions and the
duration until the recording ends. So many dashcams write `ftyp`, then `mdat` (growing during the
recording), and only **at the very end** the `moov` box. This is the order seen in these files:

```
ftyp | skip | mdat ............................. | moov
```

When the power is cut in the middle of a recording, the `moov` never gets written. What remains is
a `mdat` full of perfectly good video and audio, a `mdat` size field that was never updated (it
contains a meaningless value), and – at the end – half a frame that was being written at the
moment the power died. The camera's settings offer no way to change this.

On top of that, many cameras write to FAT file systems. After a power loss the file size is often
rounded up to a whole number of clusters, so the end of the file may also contain stale data of an
older recording.

### The goal

Find all complete frames in the `mdat`, throw away the half frame and the garbage at the end,
write a correct `mdat` size, and generate a new `moov` that describes exactly the frames that are
really there.

## Why copying the metadata of another file does not work

The obvious idea: "All files of my camera have nearly identical metadata, so I copy the `moov` of
a good file to the end of the broken one." This does not produce a playable file, although the
codec settings (resolution, frame rate, SPS/PPS) really are identical. The reason is the sample
tables inside the `moov`:

- `stsz` lists the **size** of every frame,
- `co64`/`stco` lists the **file offset** of every frame,
- `stts` lists the timing, `stss` lists which frames are keyframes.

These tables describe the frames of the *other* file. In the broken file the frames have different
sizes and sit at different offsets, so a player that follows the copied tables lands in the middle
of random data. In addition, the `mdat` size field of the broken file is still wrong, and the
copied `moov` claims a duration that the broken file does not have.

The tables have to be **rebuilt from the data of the broken file**: every frame must be found in
the `mdat`, its size and position recorded, and the keyframes marked. That is what `mp4repair.py`
does. Everything that does not depend on the individual recording (codec description, timescales,
frame duration, track layout) is taken from the reference file.

## Other tools: untrunc

[untrunc](https://github.com/anthwlock/untrunc) (an improved fork of
[ponchio/untrunc](https://github.com/ponchio/untrunc)) is the well-known tool for exactly this
problem: it takes a working file and a truncated file and tries to find the frames of the
truncated file. It is a general-purpose tool for many cameras and formats, written in C++, and if
it works for your camera you should certainly try it – it supports far more than this script does.

My own story: the first tool I tried for this was a reference-file based tool that extracted the
metadata of a good file and attached it to the broken file (I no longer remember which one).
The result was not playable – for the reasons described [above](#why-copying-the-metadata-of-another-file-does-not-work).
I did not run a systematic comparison with untrunc on these files, so I cannot say how it would
perform.

Why I wrote a camera-specific script anyway:

- A generic tool has to *guess* where frames start. The Novatek files contain things that make
  guessing harder: roughly 230 KB of filler at the beginning of the `mdat`, 8 KiB and 16 KiB `free`
  boxes (info and GPS data) embedded between the frames, 4-byte alignment padding, and a `mdat`
  size field with a meaningless value. Once you know these rules, the files are parsed
  deterministically.
- `mp4repair.py` **verifies itself**: before touching the broken file it runs its scanner over the
  intact reference file and compares the result with that file's real index. If the scanner does not
  reproduce the index exactly, it stops. This tells you immediately whether your camera uses the
  same layout.
- The log shows every frame, block and padding it finds, which makes problems easy to diagnose.

## How mp4repair works

1. **Parse the reference file.** Read its `moov`: codec description (`stsd`), timescales, constant
   frame duration, fixed audio packet size, the `gps` block table, and the offset of the first
   frame.
2. **Self-test.** Scan the `mdat` of the reference file with the same scanner that will be used on
   the broken file and compare the result with the reference's own sample tables (video offsets and
   sizes, keyframes, audio offsets, GPS blocks). Any mismatch aborts the run (unless `--force`).
3. **Scan the broken file.** Starting at the first frame, walk through the `mdat` element by element:
   - video sample: 4-byte length + one H.264 NAL unit (type 5 = keyframe, type 1 = other),
   - audio sample: fixed-size raw AAC packet,
   - embedded `free` blocks (info block and GPS block),
   - padding to the next multiple of 4 bytes.

   The scan stops at the first element that is incomplete or not recognised. That is where the
   recording was cut off; the half frame and any stale data behind it are dropped.
4. **Cross-check the codec parameters.** The camera stores SPS/PPS in the info blocks. They are
   compared with the SPS in the reference file. If they differ, the reference was recorded with
   other settings and the run is aborted (unless `--force`).
5. **Build the new `moov`.** Start from the reference `moov` and replace `stts`, `stss`, `stsz`,
   `co64`, the `gps` box and all durations with values computed from the frames that were found.
6. **Write the file.** Copy `ftyp`/`skip`, write a corrected `mdat` header, copy the media data up
   to the last complete element, append the new `moov`.
7. **Verify.** Check the box structure of the output and (if installed) run `ffprobe`; with
   `--decode-test` the whole file is decoded with `ffmpeg`.

## What the files look like

This is the layout of the files of my camera, as found with the diagnostic tools below:

```
ftyp   28 bytes, brands mp42 / isom / avc1 / mp42
skip   27-34 KB of padding (size varies from file to file)
mdat   ~230 KB of filler, then (first frame at absolute offset 262144 = 0x40000):
         video sample   4-byte big-endian length + 1 H.264 NAL (IDR = type 5, else type 1)
         audio sample   512 bytes of raw AAC (mono, 16 kHz)
         free box       8192 bytes, info block (contains SPS/PPS and stream parameters)
         free box       16384 bytes, tag "GPS " (GPS data block)
         ... every element starts on a 4-byte boundary ...
moov   mvhd, trak (video), trak (audio), udta (contains "NOVATEK"), gps
```

More details:

- Video: H.264 (`avc1`), 1920x1080, 30 fps, a keyframe every 15 frames, one frame per chunk.
- Audio: AAC, mono, 16 kHz, 1024 samples per packet, exactly 512 bytes per packet.
- One file covers 60 seconds (1800 video frames, 937 audio packets).
- The non-standard `gps ` box inside the `moov` contains a header word, a count and a list of
  `(offset, 16384)` pairs that point to the 16 KiB `GPS ` blocks inside the `mdat`. The script
  rebuilds this list for the repaired file.
- In the intact files, about one more second of frames (30 video frames, 15 audio packets) is
  stored behind the last frame listed in the index. The scanner finds these as well; for broken
  files all valid frames are kept anyway.

If your camera writes something different, run `mp4scan.py` and `mp4probe.py` (see below) on an
intact file to see how it is organised.

## Usage

```
python3 mp4repair.py --reference INTACT.mp4 BROKEN.mp4 [options]
```

| Option | Meaning |
|--------|---------|
| `-r`, `--reference FILE` | Intact file from the same camera and settings (required). |
| `-o`, `--output FILE` | Output file. Default: `<broken>.repaired.mp4`. |
| `--first-offset N` | Absolute offset of the first video frame in the broken file. Default: taken from the reference. If no keyframe is found there, the script searches for one. |
| `--decode-test` | After writing, decode the whole result with `ffmpeg` and report errors. |
| `--force` | Continue even if the self-test or the SPS cross-check fails. Use with care. |
| `-q`, `--quiet` | Do not log every single frame. |

Exit codes: `0` success, `1` unsupported or invalid input, `2` self-test failed, `3` the broken file
does not start with a keyframe, `4` codec parameters of the broken file differ from the reference.

Notes:

- Use a reference file recorded with the **same settings** (resolution, frame rate, audio). A file
  from the same drive is ideal.
- The reference file is only read, never modified. Make sure you have enough free disk space for
  a second copy of the broken file.
- Without `ffprobe` the script cannot run the external check; it will tell you
  (`apt install ffmpeg` on Debian/Ubuntu).

## Example output

Shortened output of a real run (reference: intact 60 s file, broken file: recording cut after
49 s):

```
STEP 4 [REFERENCE]: scanning ... from offset 262144 up to 79701628
SCAN REFERENCE finished: end of scan range reached (0 bytes left)
SCAN REFERENCE result: 1830 video samples (122 IDR), 952 audio samples, 62 GPS blocks, 61 info blocks, ...
SELF-TEST: scanner found MORE data after the indexed samples: +30 video, +15 audio, +0 gps
SELF-TEST PASSED: the scanner reproduces the reference index exactly (video, audio, sync, gps)
SPS cross-check REFERENCE: in-band SPS identical to reference avcC in 61 block(s), different in 0, absent in 62
STEP 4 [BROKEN]: scanning ... from offset 262144 up to 64225280
SCAN BROKEN finished: incomplete video sample at 64090996 (declares 136319 bytes, only 134284 left) - dropped
SCAN BROKEN result: 1470 video samples (98 IDR), 765 audio samples, 50 GPS blocks, 49 info blocks, ...
SPS cross-check BROKEN: in-band SPS identical to reference avcC in 49 block(s), different in 0, absent in 50
STEP 5: building the new moov
video: 1470 samples, 98 sync samples, media duration 2940000 (49.00 s)
audio: 765 samples, media duration 783360 (48.96 s)
STEP 6: writing ... -> structure consistent
DONE: 1470 video frames (49.00 s), 765 audio frames recovered
```

## Limitations

The script deliberately makes a few assumptions, all of which are checked against the reference
file; if one does not hold, it stops with an explanation instead of writing a broken result:

- One video track and one audio track, one sample per chunk (`stsc` = `1,1,1`).
- Constant frame duration (single `stts` entry) for both tracks.
- Audio packets of one fixed size.
- Video samples consist of one length-prefixed H.264 NAL unit; the NAL length field is 4 bytes.
- Version-0 `mvhd`/`tkhd`/`mdhd` boxes, 32-bit box sizes inside the `moov`, files smaller than 4 GiB.
- The camera embeds `free` boxes with a `GPS ` tag; the `gps ` box is rebuilt from them.

Other things to know:

- Only the index is rebuilt. If video data itself is damaged (e.g. a bad sector), the player will
  show artefacts at that point; the script does not repair the H.264 stream.
- The last, half-written frame cannot be recovered and is dropped.
- Audio and video end at slightly different times (here 48.96 s vs 49.00 s). That is normal.
- H.265, variable audio packet sizes and fragmented MP4 are not supported.

## Diagnostic tools

Two helper scripts show how a file is organised. They are useful to check whether your camera uses
the same layout, and to understand what `mp4repair.py` does.

- `mp4scan.py FILE...` prints the box tree (with codec, resolution, sample counts).
- `mp4probe.py INTACT... BROKEN` prints sample tables, the interleaving of video/audio/blocks inside
  the `mdat`, the NAL structure of the first frames, the `gps` box, and searches the broken file for
  the SPS of the intact files.

## Privacy note

Dashcam files contain **GPS tracks** (also inside the embedded `GPS ` blocks), number plates and
faces. Do not attach recordings or unredacted logs to issues. If you want to report a problem,
shorten the log or use a test recording.

## License

MIT, see [LICENSE](LICENSE). This script is an independent implementation and contains no code
from untrunc.

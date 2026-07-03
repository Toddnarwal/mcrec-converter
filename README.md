# mcrec-converter

Windows-friendly command-line utility for converting MeshCommander / MeshCentral `.mcrec` desktop recordings into MP4.

This project focuses on robust parsing plus practical video reconstruction:

- parse MeshCentral relay-session record headers,
- detect and print the JSON recording metadata,
- extract embedded PNG keyframes into a `frames/` folder,
- decode Intel AMT KVM protocol `200` framebuffer updates,
- reconstruct RAW and RLE rectangles onto an RGB framebuffer,
- preserve basic timing from recording timestamps,
- pipe reconstructed video frames to `ffmpeg`,
- keep embedded PNG-only conversion available as a fallback.

## Requirements

- Python 3.10 or newer
- `ffmpeg` installed and available on `PATH`

Install `ffmpeg` on Windows with one of these options:

```powershell
winget install Gyan.FFmpeg
```

or install it from the official download page and add its `bin` folder to `PATH`.

## Usage

From this project folder:

```powershell
python mcrec2mp4.py C:\Users\Thomas\Desktop\mcrec\reboot.mcrec -o reboot.mp4
```

Debug mode prints header metadata, packet offsets, packet sizes, record types, timestamps, and extracted-frame counts:

```powershell
python mcrec2mp4.py C:\Users\Thomas\Desktop\mcrec\reboot.mcrec --debug
```

To force the original PNG-keyframe-only fallback:

```powershell
python mcrec2mp4.py C:\Users\Thomas\Desktop\mcrec\reboot.mcrec --png-keyframes-only -o reboot-png-only.mp4
```

To change the reconstructed MP4 frame rate:

```powershell
python mcrec2mp4.py C:\Users\Thomas\Desktop\mcrec\reboot.mcrec -o reboot.mp4 --fps 15
```

To extract PNG frames only:

```powershell
python mcrec2mp4.py C:\Users\Thomas\Desktop\mcrec\reboot.mcrec --extract-only
```

By default, extracted frames are written to:

```text
frames/
```

You can override that folder:

```powershell
python mcrec2mp4.py C:\Users\Thomas\Desktop\mcrec\reboot.mcrec --frames-dir extracted_frames
```

## File Format Notes

The tested recording starts with 16-byte big-endian records:

```text
uint16 record_type
uint16 flags
uint32 payload_size
uint32 timestamp
uint32 reserved_or_aux
payload[payload_size]
```

The first record contains JSON metadata similar to:

```json
{
  "magic": "MeshCentralRelaySession",
  "ver": 1,
  "protocol": 200,
  "screenSize": [1920, 1080]
}
```

Observed record types in the sample:

- `1`: JSON metadata header
- `2`: MeshCommander / Intel AMT KVM protocol data
- `3`: image or binary payload; embedded PNG keyframes may appear here

## Current Limitations

Protocol `200` Intel AMT KVM reconstruction currently supports the AMT RFB path observed in the Proxmox reboot sample:

- server-init parsing,
- framebuffer update packets,
- RAW rectangles,
- RLE rectangles, including solid, packed palette, run-length, and palette-run subencodings,
- zlib-wrapped RLE payloads,
- desktop-size metadata rectangles.

The MP4 writer uses a fixed output FPS and duplicates the latest reconstructed framebuffer to preserve approximate elapsed duration. It does not yet emit true variable-frame-rate raw video.

The decoder has been verified against the included `reboot.mcrec` style of MeshCommander / Intel AMT KVM capture. Other MeshCentral desktop protocols or less common AMT encodings may still need additional decoder branches.

## Development Direction

Useful next steps:

- add tests with small synthetic AMT RFB streams,
- add optional variable-frame-rate muxing,
- add copy-rect support if a future protocol-200 sample uses it,
- add a dependency-backed PNG snapshot exporter for reconstructed frames.

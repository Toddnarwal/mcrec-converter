#!/usr/bin/env python3
"""Convert MeshCommander / MeshCentral .mcrec desktop recordings to MP4.

This first milestone parses MeshCentral relay-session recordings, extracts
embedded PNG keyframes, and builds an MP4 from the extracted full frames.
Intel AMT KVM protocol-200 incremental update packets are reported but not
fully decoded yet.
"""

from __future__ import annotations

import argparse
import json
import shutil
import struct
import subprocess
import sys
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


RECORD_HEADER = struct.Struct(">HHIII")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
DEFAULT_FPS = 1.0
VIDEO_FPS = 10.0


@dataclass(frozen=True)
class Record:
    index: int
    offset: int
    record_type: int
    flags: int
    size: int
    timestamp: int
    reserved: int
    payload_offset: int
    payload: bytes

    @property
    def label(self) -> str:
        if self.record_type == 1:
            return "metadata"
        if self.record_type == 2:
            return "protocol-data"
        if self.record_type == 3:
            return "image-or-binary"
        return f"unknown-{self.record_type}"


@dataclass(frozen=True)
class ExtractedFrame:
    path: Path
    timestamp: int
    source_record: int
    width: int | None
    height: int | None


class McrecFormatError(RuntimeError):
    """Raised when a recording cannot be parsed as an .mcrec relay session."""


class AmtKvmDecodeError(RuntimeError):
    """Raised when an Intel AMT KVM packet cannot be decoded."""


@dataclass(frozen=True)
class DecodedFrame:
    timestamp: int
    framebuffer: bytes


@dataclass(frozen=True)
class AmtDecodeResult:
    width: int
    height: int
    frames: list[DecodedFrame]
    rectangles: int
    framebuffer_updates: int
    raw_rectangles: int
    rle_rectangles: int
    desktop_size_rectangles: int


def parse_records(data: bytes) -> list[Record]:
    records: list[Record] = []
    offset = 0
    while offset < len(data):
        if offset + RECORD_HEADER.size > len(data):
            raise McrecFormatError(
                f"Trailing {len(data) - offset} byte(s) after record {len(records)} at offset {offset}."
            )

        record_type, flags, size, timestamp, reserved = RECORD_HEADER.unpack_from(data, offset)
        payload_offset = offset + RECORD_HEADER.size
        next_offset = payload_offset + size
        if next_offset > len(data):
            raise McrecFormatError(
                f"Record {len(records)} at offset {offset} declares {size} bytes, "
                f"but only {len(data) - payload_offset} remain."
            )

        records.append(
            Record(
                index=len(records),
                offset=offset,
                record_type=record_type,
                flags=flags,
                size=size,
                timestamp=timestamp,
                reserved=reserved,
                payload_offset=payload_offset,
                payload=data[payload_offset:next_offset],
            )
        )
        offset = next_offset
    return records


def detect_header(records: Iterable[Record]) -> dict:
    for record in records:
        if record.record_type != 1:
            continue
        payload = record.payload.rstrip(b"\x00")
        if not payload.startswith(b"{"):
            continue
        try:
            metadata = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise McrecFormatError(f"Record {record.index} looks like JSON metadata but is invalid: {exc}") from exc
        if metadata.get("magic") != "MeshCentralRelaySession":
            raise McrecFormatError(
                f"Unsupported recording magic {metadata.get('magic')!r}; expected MeshCentralRelaySession."
            )
        return metadata
    raise McrecFormatError("Could not find a MeshCentralRelaySession JSON header.")


def png_dimensions(png: bytes) -> tuple[int | None, int | None]:
    if not png.startswith(PNG_SIGNATURE) or len(png) < 24:
        return None, None
    try:
        width, height = struct.unpack(">II", png[16:24])
    except struct.error:
        return None, None
    return width, height


def extract_png_frames(records: Iterable[Record], frame_dir: Path, debug: bool = False) -> list[ExtractedFrame]:
    frame_dir.mkdir(parents=True, exist_ok=True)
    frames: list[ExtractedFrame] = []

    for record in records:
        payload = record.payload
        if not payload.startswith(PNG_SIGNATURE):
            continue

        width, height = png_dimensions(payload)
        output = frame_dir / f"frame_{len(frames):06d}_rec{record.index:06d}.png"
        output.write_bytes(payload)
        frames.append(
            ExtractedFrame(
                path=output,
                timestamp=record.timestamp,
                source_record=record.index,
                width=width,
                height=height,
            )
        )
        if debug:
            dims = f"{width}x{height}" if width and height else "unknown size"
            print(f"extracted PNG frame {len(frames)} from record {record.index} ({dims}) -> {output}")

    return frames


def duration_seconds(records: list[Record]) -> float:
    if len(records) < 2:
        return 1.0
    start = records[0].timestamp
    end = records[-1].timestamp
    if end <= start:
        return max(1.0, len(records) / DEFAULT_FPS)
    return max(1.0, (end - start) / 1000.0)


def rgb332_to_rgb(value: int, graymode: bool = False, lowcolor: bool = False) -> tuple[int, int, int]:
    if graymode:
        gray = (value << 4) if lowcolor else value
        return gray, gray, gray
    return value & 0xE0, (value & 0x1C) << 3, min(255, (value & 0x03) << 6)


def rgb565_to_rgb(value: int) -> tuple[int, int, int]:
    return (value >> 8) & 0xF8, (value >> 3) & 0xFC, (value & 0x1F) << 3


class AmtRfbDecoder:
    """Small Intel AMT RFB decoder matching MeshCentral's amt-desktop path."""

    def __init__(self, metadata: dict, debug: bool = False) -> None:
        screen = metadata.get("screenSize") or [640, 400]
        self.output_width = int(screen[0])
        self.output_height = int(screen[1])
        self.width = self.output_width
        self.height = self.output_height
        self.bpp = int(metadata.get("bpp") or 2)
        self.graymode = bool(metadata.get("graymode"))
        self.lowcolor = bool(metadata.get("lowcolor"))
        self.debug = debug
        self.acc = bytearray()
        self.state = 3
        self.expected_rects = 0
        self.frames: list[DecodedFrame] = []
        self.rectangles = 0
        self.framebuffer_updates = 0
        self.raw_rectangles = 0
        self.rle_rectangles = 0
        self.desktop_size_rectangles = 0
        self._inflate = zlib.decompressobj(-15)
        self.framebuffer = bytearray(self.width * self.height * 3)

    def feed(self, data: bytes, timestamp: int, record_index: int) -> None:
        if not data:
            return
        self.acc.extend(data)
        while True:
            before = len(self.acc)
            if self.state == 3:
                if len(self.acc) < 24:
                    return
                name_len = int.from_bytes(self.acc[20:24], "big")
                total = 24 + name_len
                if len(self.acc) < total:
                    return
                server_width = int.from_bytes(self.acc[0:2], "big")
                server_height = int.from_bytes(self.acc[2:4], "big")
                if (server_width, server_height) != (self.width, self.height):
                    self.width = server_width
                    self.height = server_height
                    self.framebuffer = bytearray(self.width * self.height * 3)
                if self.debug:
                    name = bytes(self.acc[24:total]).decode("latin1", errors="replace")
                    print(f"AMT server-init record={record_index} size={self.width}x{self.height} name={name!r}")
                del self.acc[:total]
                self.state = 4
            elif self.state == 4:
                if len(self.acc) < 1:
                    return
                msg_type = self.acc[0]
                if msg_type == 0:
                    if len(self.acc) < 4:
                        return
                    self.expected_rects = int.from_bytes(self.acc[2:4], "big")
                    self.framebuffer_updates += 1
                    del self.acc[:4]
                    self.state = 100 + self.expected_rects
                elif msg_type == 2:
                    del self.acc[:1]
                elif msg_type == 3:
                    if len(self.acc) < 8:
                        return
                    text_len = int.from_bytes(self.acc[4:8], "big")
                    if len(self.acc) < 8 + text_len:
                        return
                    del self.acc[: 8 + text_len]
                else:
                    raise AmtKvmDecodeError(f"Unsupported AMT RFB message type {msg_type} in record {record_index}.")
            elif self.state > 100:
                if len(self.acc) < 12:
                    return
                consumed = self._decode_rectangle(timestamp, record_index)
                if consumed is None:
                    return
                del self.acc[:consumed]
                self.state -= 1
                if self.state == 100:
                    self.state = 4
                    self.frames.append(DecodedFrame(timestamp=timestamp, framebuffer=bytes(self.framebuffer)))
            if len(self.acc) == before:
                return

    def _decode_rectangle(self, timestamp: int, record_index: int) -> int | None:
        x = int.from_bytes(self.acc[0:2], "big")
        y = int.from_bytes(self.acc[2:4], "big")
        width = int.from_bytes(self.acc[4:6], "big")
        height = int.from_bytes(self.acc[6:8], "big")
        encoding = int.from_bytes(self.acc[8:12], "big", signed=True)

        if encoding == -223:
            if self.debug:
                print(f"AMT desktop-size record={record_index} size={width}x{height}")
            self.desktop_size_rectangles += 1
            self.rectangles += 1
            return 12

        if width < 1 or height < 1:
            raise AmtKvmDecodeError(f"Invalid rectangle {width}x{height} in record {record_index}.")

        if encoding == 0:
            size = width * height * self.bpp
            if len(self.acc) < 12 + size:
                return None
            tile = self._decode_raw(self.acc[12 : 12 + size], width, height)
            self._blit(x, y, width, height, tile)
            self.raw_rectangles += 1
            self.rectangles += 1
            return 12 + size

        if encoding == 16:
            if len(self.acc) < 16:
                return None
            data_len = int.from_bytes(self.acc[12:16], "big")
            if len(self.acc) < 16 + data_len:
                return None
            payload = bytes(self.acc[16 : 16 + data_len])
            decoded = self._inflate_rle_payload(payload, data_len)
            tile = self._decode_rle(decoded, width, height)
            self._blit(x, y, width, height, tile)
            self.rle_rectangles += 1
            self.rectangles += 1
            return 16 + data_len

        raise AmtKvmDecodeError(f"Unsupported rectangle encoding {encoding} in record {record_index}.")

    def _inflate_rle_payload(self, payload: bytes, data_len: int) -> bytes:
        if data_len > 5 and payload[0] == 0 and int.from_bytes(payload[1:3], "little") == data_len - 5:
            return payload[5:]
        return self._inflate.decompress(payload)

    def _decode_raw(self, data: bytes | bytearray, width: int, height: int) -> bytearray:
        out = bytearray(width * height * 3)
        src = 0
        dst = 0
        for _ in range(width * height):
            if self.bpp == 2:
                value = data[src] | (data[src + 1] << 8)
                src += 2
                r, g, b = rgb565_to_rgb(value)
            else:
                r, g, b = rgb332_to_rgb(data[src], self.graymode, self.lowcolor)
                src += 1
            out[dst : dst + 3] = bytes((r, g, b))
            dst += 3
        return out

    def _decode_rle(self, data: bytes, width: int, height: int) -> bytearray:
        if not data:
            raise AmtKvmDecodeError("Empty RLE payload.")
        ptr = 0
        subencoding = data[ptr]
        ptr += 1
        pixels = width * height
        out = bytearray(width * height * 3)

        def read_color() -> tuple[int, int, int]:
            nonlocal ptr
            if self.bpp == 2:
                if ptr + 2 > len(data):
                    raise AmtKvmDecodeError("RLE color overruns payload.")
                value = data[ptr] | (data[ptr + 1] << 8)
                ptr += 2
                return rgb565_to_rgb(value)
            if ptr >= len(data):
                raise AmtKvmDecodeError("RLE color overruns payload.")
            value = data[ptr]
            ptr += 1
            return rgb332_to_rgb(value, self.graymode, self.lowcolor)

        def write_pixel(index: int, color: tuple[int, int, int]) -> None:
            dst = index * 3
            out[dst : dst + 3] = bytes(color)

        def write_run(start: int, run: int, color: tuple[int, int, int]) -> int:
            end = min(pixels, start + run)
            rgb = bytes(color)
            for idx in range(start, end):
                dst = idx * 3
                out[dst : dst + 3] = rgb
            return end

        if subencoding == 0:
            return self._decode_raw(data[ptr:], width, height)

        if subencoding == 1:
            color = read_color()
            write_run(0, pixels, color)
            return out

        if 1 < subencoding < 17:
            palette = [read_color() for _ in range(subencoding)]
            bits = 4
            mask = 15
            if subencoding == 2:
                bits, mask = 1, 1
            elif subencoding <= 4:
                bits, mask = 2, 3
            count = 0
            while count < pixels and ptr < len(data):
                value = data[ptr]
                ptr += 1
                for shift in range(8 - bits, -1, -bits):
                    if count >= pixels:
                        break
                    write_pixel(count, palette[(value >> shift) & mask])
                    count += 1
            return out

        if subencoding == 128:
            count = 0
            while count < pixels and ptr < len(data):
                color = read_color()
                run = 1
                while True:
                    if ptr >= len(data):
                        raise AmtKvmDecodeError("RLE run length overruns payload.")
                    delta = data[ptr]
                    ptr += 1
                    run += delta
                    if delta != 255:
                        break
                count = write_run(count, run, color)
            return out

        if subencoding > 129:
            palette = [read_color() for _ in range(subencoding - 128)]
            count = 0
            while count < pixels and ptr < len(data):
                index = data[ptr]
                ptr += 1
                run = 1
                if index > 127:
                    while True:
                        if ptr >= len(data):
                            raise AmtKvmDecodeError("Palette RLE run length overruns payload.")
                        delta = data[ptr]
                        ptr += 1
                        run += delta
                        if delta != 255:
                            break
                count = write_run(count, run, palette[index % 128])
            return out

        raise AmtKvmDecodeError(f"Unsupported RLE subencoding {subencoding}.")

    def _blit(self, x: int, y: int, width: int, height: int, tile: bytes | bytearray) -> None:
        if x >= self.width or y >= self.height:
            return
        copy_w = min(width, self.width - x)
        copy_h = min(height, self.height - y)
        for row in range(copy_h):
            src = row * width * 3
            dst = ((y + row) * self.width + x) * 3
            self.framebuffer[dst : dst + copy_w * 3] = tile[src : src + copy_w * 3]

    def result(self) -> AmtDecodeResult:
        return AmtDecodeResult(
            width=self.width,
            height=self.height,
            frames=self.frames,
            rectangles=self.rectangles,
            framebuffer_updates=self.framebuffer_updates,
            raw_rectangles=self.raw_rectangles,
            rle_rectangles=self.rle_rectangles,
            desktop_size_rectangles=self.desktop_size_rectangles,
        )


def decode_amt_kvm(records: Iterable[Record], metadata: dict, debug: bool = False) -> AmtDecodeResult:
    decoder = AmtRfbDecoder(metadata, debug=debug)
    for record in records:
        if record.record_type == 2 and (record.flags & 1):
            decoder.feed(record.payload, record.timestamp, record.index)
    return decoder.result()


def frame_durations(frames: list[ExtractedFrame], total_duration: float) -> list[float]:
    if not frames:
        return []
    if len(frames) == 1:
        return [total_duration]

    durations: list[float] = []
    for current, nxt in zip(frames, frames[1:]):
        delta = max(0.001, (nxt.timestamp - current.timestamp) / 1000.0)
        durations.append(delta)

    consumed = sum(durations)
    durations.append(max(0.001, total_duration - consumed))
    return durations


def write_concat_file(frames: list[ExtractedFrame], durations: list[float], concat_path: Path) -> None:
    lines: list[str] = []
    for frame, duration in zip(frames, durations):
        escaped = frame.path.resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
        lines.append(f"duration {duration:.6f}")
    if frames:
        escaped = frames[-1].path.resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_ffmpeg(frames: list[ExtractedFrame], durations: list[float], output: Path, work_dir: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "ffmpeg was not found on PATH. Install ffmpeg and rerun the command, "
            "or use --extract-only to only write PNG frames."
        )

    concat_path = work_dir / "frames.txt"
    write_concat_file(frames, durations, concat_path)
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_path),
        "-fps_mode",
        "vfr",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(output),
    ]
    subprocess.run(cmd, check=True)


def run_ffmpeg_rawvideo(decoded: AmtDecodeResult, output: Path, fps: float = VIDEO_FPS) -> int:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg was not found on PATH. Install ffmpeg and rerun the command.")

    if not decoded.frames:
        raise RuntimeError("No reconstructed AMT KVM frames were decoded.")

    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{decoded.width}x{decoded.height}",
        "-r",
        f"{fps:g}",
        "-i",
        "pipe:0",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(output),
    ]

    process = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert process.stdin is not None

    frame_interval_ms = 1000.0 / fps
    emitted = 0
    next_output_ms = 0.0
    start_ts = decoded.frames[0].timestamp
    last_frame = decoded.frames[-1]

    try:
        for frame in decoded.frames:
            elapsed_ms = max(0.0, frame.timestamp - start_ts)
            while next_output_ms <= elapsed_ms:
                process.stdin.write(frame.framebuffer)
                emitted += 1
                next_output_ms += frame_interval_ms

        end_elapsed_ms = max(next_output_ms, last_frame.timestamp - start_ts)
        while next_output_ms <= end_elapsed_ms:
            process.stdin.write(last_frame.framebuffer)
            emitted += 1
            next_output_ms += frame_interval_ms
    except BrokenPipeError as exc:
        raise RuntimeError("ffmpeg stopped while raw video frames were being written.") from exc
    finally:
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass

    return_code = process.wait()
    if return_code != 0:
        raise subprocess.CalledProcessError(return_code, cmd)
    return emitted


def describe_protocol_packet(payload: bytes) -> str:
    if len(payload) >= 4:
        command = int.from_bytes(payload[:4], "big")
        if command == 1:
            return "amt-kvm-command-1"
    if len(payload) >= 2:
        return f"starts-0x{payload[:2].hex()}"
    return "short-packet"


def print_debug(metadata: dict, records: list[Record], frames: list[ExtractedFrame]) -> None:
    print("Header metadata:")
    print(json.dumps(metadata, indent=2, sort_keys=True))
    print()
    print("Records:")
    for record in records:
        packet = ""
        if record.payload.startswith(PNG_SIGNATURE):
            width, height = png_dimensions(record.payload)
            packet = f" png={width}x{height}" if width and height else " png"
        elif record.record_type == 2:
            packet = f" packet={describe_protocol_packet(record.payload)}"
        elif record.payload.startswith(b"{"):
            packet = " json"
        print(
            f"#{record.index:05d} offset={record.offset} payload_offset={record.payload_offset} "
            f"type={record.record_type}({record.label}) flags={record.flags} size={record.size} "
            f"timestamp={record.timestamp} reserved={record.reserved}{packet}"
        )
    print()
    print(f"Extracted frames: {len(frames)}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert MeshCommander / MeshCentral .mcrec desktop recordings to MP4."
    )
    parser.add_argument("input", type=Path, help="Path to the .mcrec recording.")
    parser.add_argument("-o", "--output", type=Path, help="Output MP4 path. Defaults to input name with .mp4.")
    parser.add_argument("--frames-dir", type=Path, help="Directory for extracted PNG frames. Defaults to ./frames.")
    parser.add_argument("--debug", action="store_true", help="Print metadata, record offsets, sizes, types, and frames.")
    parser.add_argument("--extract-only", action="store_true", help="Extract PNG frames without invoking ffmpeg.")
    parser.add_argument(
        "--png-keyframes-only",
        action="store_true",
        help="Use only embedded PNG keyframes instead of decoding Intel AMT KVM protocol 200 updates.",
    )
    parser.add_argument("--fps", type=float, default=VIDEO_FPS, help=f"Output FPS for reconstructed AMT KVM video. Default: {VIDEO_FPS:g}.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    input_path = args.input
    output_path = args.output or input_path.with_suffix(".mp4")
    frames_dir = args.frames_dir or Path.cwd() / "frames"

    try:
        data = input_path.read_bytes()
        records = parse_records(data)
        metadata = detect_header(records)
        frames = extract_png_frames(records, frames_dir, debug=args.debug)

        if args.debug:
            print_debug(metadata, records, frames)

        protocol = metadata.get("protocol")
        incremental_packets = sum(1 for record in records if record.record_type == 2)

        print(f"Parsed {len(records)} records from {input_path}")
        print(f"Extracted {len(frames)} PNG frame(s) to {frames_dir}")
        total_duration = duration_seconds(records)
        print(f"Estimated recording duration: {total_duration:.3f}s")

        if args.extract_only:
            print("Extract-only mode requested; MP4 generation skipped.")
            return 0

        if protocol == 200 and incremental_packets and not args.png_keyframes_only:
            decoded = decode_amt_kvm(records, metadata, debug=args.debug)
            print(
                "Decoded AMT KVM stream: "
                f"{len(decoded.frames)} framebuffer update(s), {decoded.rectangles} rectangle(s), "
                f"{decoded.raw_rectangles} RAW, {decoded.rle_rectangles} RLE, "
                f"{decoded.desktop_size_rectangles} desktop-size."
            )
            emitted = run_ffmpeg_rawvideo(decoded, output_path, fps=args.fps)
            print(f"Wrote MP4: {output_path} ({emitted} video frame(s) at {args.fps:g} fps)")
            return 0

        if protocol == 200 and incremental_packets:
            print(
                "WARNING: --png-keyframes-only selected. Protocol 200 incremental packets are ignored, "
                "so the output may miss most screen changes."
            )

        if not frames:
            print("No embedded PNG frames were found; MP4 generation skipped.", file=sys.stderr)
            return 2

        durations = frame_durations(frames, total_duration)
        run_ffmpeg(frames, durations, output_path, frames_dir)
        print(f"Wrote MP4: {output_path}")
        return 0
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except (McrecFormatError, AmtKvmDecodeError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

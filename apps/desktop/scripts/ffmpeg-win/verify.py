"""Check installed Windows tools without PATH access to build dependencies."""
import json
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys
import sysconfig
import tempfile

REQUIRED_BINARIES = (
    "ffmpeg.exe", "ffprobe.exe", "avcodec-60.dll", "avdevice-60.dll", "avfilter-9.dll",
    "avformat-60.dll", "avutil-58.dll", "postproc-57.dll", "swresample-4.dll", "swscale-7.dll",
)
REQUIRED_LICENSES = ("LICENSE.ffmpeg.txt", "LICENSE.ffprobe.txt", "LICENSE.BtbN.txt")
REQUIRED_CAPABILITIES = {
    "encoders": {"libx264", "libx265", "aac", "libmp3lame", "libopus", "pcm_s16le", "png", "mjpeg"},
    "decoders": {"h264", "hevc", "aac", "mp3", "opus", "vp9", "libdav1d", "png", "mjpeg"},
    "filters": {"subtitles", "drawtext", "libvmaf", "zscale", "scale", "fps", "aresample", "overlay"},
    "muxers": {"mp4", "mp3", "wav", "matroska", "webm", "image2", "null"},
    "demuxers": {"mov,mp4,m4a,3gp,3g2,mj2", "mp3", "wav", "matroska,webm", "lavfi"},
}
MACHINE_BY_ARCH = {"AMD64": 0x8664, "X86_64": 0x8664, "ARM64": 0xAA64, "AARCH64": 0xAA64}
MACHINE_BY_PLATFORM = {"win-amd64": 0x8664, "win-arm64": 0xAA64}


def expected_pe_machine(plat: str | None = None) -> int:
    target = (plat or sysconfig.get_platform()).lower()
    if target in MACHINE_BY_PLATFORM:
        return MACHINE_BY_PLATFORM[target]
    return MACHINE_BY_ARCH[platform.machine().upper()]


def pe_machine(path: Path) -> int:
    data = path.read_bytes()
    assert len(data) >= 64 and data[:2] == b"MZ", path
    offset = struct.unpack_from("<I", data, 60)[0]
    assert len(data) >= offset + 6 and data[offset:offset + 4] == b"PE\x00\x00", path
    return struct.unpack_from("<H", data, offset + 4)[0]


def verify_pe_targets(media: Path, python_exe: Path, expected_machine: int) -> list[Path]:
    pe_targets = [media / name for name in REQUIRED_BINARIES] + [python_exe.resolve()]
    app_exe = media.parents[2] / "OpenDirector.exe" if len(media.parents) >= 3 else None
    if app_exe and app_exe.is_file():
        pe_targets.append(app_exe)
    for binary_path in pe_targets:
        assert binary_path.is_file(), binary_path
        actual = pe_machine(binary_path)
        assert actual == expected_machine, f"{binary_path.name}: expected 0x{expected_machine:04x}, got 0x{actual:04x}"
    return pe_targets


def run(tool, *args):
    return subprocess.check_output([tool, "-v", "error", *args], text=True, encoding="utf8")


def capabilities(tool, category):
    lines = run(tool, "-" + category).splitlines()
    if category in {"protocols", "hwaccels", "bsfs"}:
        section = ""
        for line in lines:
            if line.endswith(":"):
                section = line
            elif line.strip():
                yield section, line.strip()
    else:
        for line in lines:
            fields = line.split()
            if category == "pix_fmts" and len(fields) >= 3 and fields[2].isdigit():
                yield fields[0], fields[1]
            elif len(fields) >= 2 and fields[1] != "=" and line.startswith(" "):
                yield fields[0], fields[1]


def main():
    import numpy
    from PIL import Image
    from pillow_heif import register_heif_opener

    media = Path(sys.argv[1]).resolve()
    baseline = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else None
    os.environ["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32")
    expected_machine = expected_pe_machine()

    for license_name in REQUIRED_LICENSES:
        license_path = media / license_name
        assert license_path.is_file() and license_path.stat().st_size > 0, license_path

    pe_targets = verify_pe_targets(media, Path(sys.executable), expected_machine)
    print(f"Verified PE architecture 0x{expected_machine:04x} for {len(pe_targets)} binaries")

    ffmpeg = media / "ffmpeg.exe"
    missing = {}
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        Image.fromarray(numpy.zeros((96, 128, 3), dtype="uint8")).save("test.png")
        register_heif_opener()
        Image.new("RGB", (128, 96), "red").save("roundtrip.heic", quality=90)
        with Image.open("roundtrip.heic") as image:
            assert image.size == (128, 96) and image.convert("RGB").getpixel((64, 48))[0] > 230
        print("HEIF encode and decode passed")
        if baseline is not None:
            for category in "encoders decoders filters muxers demuxers protocols hwaccels bsfs pix_fmts".split():
                before = set(capabilities(baseline, category))
                after = set(capabilities(ffmpeg, category))
                print(category, len(before), "->", len(after), "missing", sorted(before - after))
                if not before or before - after:
                    missing[category] = sorted(before - after)
        else:
            for category, required in REQUIRED_CAPABILITIES.items():
                available = {name for _, name in capabilities(ffmpeg, category)}
                absent = sorted(required - available)
                print(category, len(available), "missing required", absent)
                if absent:
                    missing[category] = absent

        def check(file, codecs, pixel_format):
            streams = json.loads(run(media / "ffprobe.exe", "-show_streams", "-of", "json", file))["streams"]
            assert [s["codec_name"] for s in streams] == codecs, streams
            if pixel_format:
                assert streams[0]["pix_fmt"] == pixel_format, streams
            run(ffmpeg, "-xerror", "-i", file, "-f", "null", "-")

        run(ffmpeg, "-loop", "1", "-i", "test.png", "-f", "lavfi", "-i", "sine=frequency=440",
            "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "clip.mp4")
        check("clip.mp4", ["h264", "aac"], "yuv420p")
        run(ffmpeg, "-i", "clip.mp4", "-c:a", "libmp3lame", "clip.mp3")
        check("clip.mp3", ["mp3"], None)
        for fmt in ("yuv420p", "yuv420p10le", "yuv420p12le"):
            run(ffmpeg, "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=4", "-frames:v", "4",
                "-pix_fmt", fmt, "-c:v", "libx265", "-preset", "ultrafast",
                "-x265-params", "pools=none:log-level=error", fmt + ".mp4")
            check(fmt + ".mp4", ["hevc"], fmt)
        os.chdir(media)
    assert not missing, missing


if __name__ == "__main__":
    main()

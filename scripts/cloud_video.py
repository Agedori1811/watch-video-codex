"""Run a bounded, public-video analysis job using the existing CLI pipeline."""
import argparse
import json
import math
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
MAX_SECONDS = {"captions": 3600, "visual": 900}
MAX_MEDIA_BYTES = 96 * 1024 * 1024
MAX_RESULT_BYTES = 20 * 1024 * 1024
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}", re.ASCII)
X_PATH = re.compile(r"/(?:[A-Za-z0-9_]{1,15}/status|i/(?:web/)?status)/([1-9][0-9]{0,19})/?", re.ASCII)
LANGUAGE = re.compile(r"(?:auto|[a-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2})", re.ASCII)


class JobError(Exception):
    """An error safe to show in the workflow log."""


def canonical_url(raw):
    if len(raw) > 1024 or any(ord(char) <= 32 or ord(char) >= 127 for char in raw):
        raise JobError("Enter a single public YouTube or X video URL.")
    try:
        url = urlsplit(raw)
    except ValueError:
        raise JobError("Enter a valid public video URL.") from None
    # Compare the entire authority to exclude userinfo, IPs, ports and lookalike hosts.
    if url.scheme != "https":
        raise JobError("Use an HTTPS link.")
    host = url.netloc.lower()
    video_id = ""
    if host in {"www.youtube.com", "youtube.com", "m.youtube.com"}:
        if url.path == "/watch":
            ids = parse_qs(url.query).get("v", [])
            if len(ids) == 1:
                video_id = ids[0]
        elif url.path.startswith(("/shorts/", "/live/")):
            video_id = url.path.split("/")[2] if url.path.count("/") == 2 else ""
    elif host == "youtu.be":
        video_id = url.path.removeprefix("/")
    elif host in {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}:
        match = X_PATH.fullmatch(url.path)
        if match:
            return f"https://x.com/i/web/status/{match[1]}"
    if VIDEO_ID.fullmatch(video_id):
        return f"https://www.youtube.com/watch?v={video_id}"
    raise JobError("Supported links are individual YouTube videos and X video posts.")


def check_duration(info, limit):
    duration = info.get("duration")
    if info.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
        raise JobError("Live or still-processing streams are unavailable.")
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
        raise JobError("The video duration could not be verified. Check that the video is public and available.")
    if duration > limit:
        raise JobError(f"The video exceeds the {limit // 60}-minute limit for this mode.")
    return duration


def media_download(cli, source, scratch):
    command = [
        "yt-dlp", "--ignore-config", "--no-playlist", "--no-progress",
        "--socket-timeout", "15", "--retries", "1", "--fragment-retries", "1",
        "--extractor-retries", "1", "--max-filesize", str(MAX_MEDIA_BYTES),
        "-f", "bv*[height<=480]+ba/b[height<=480]",
        "--merge-output-format", "mp4", "-o", str(scratch / "media.%(ext)s"),
        *cli["_auth_args"](None, None), "--", source,
    ]
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    files = list(scratch.glob("media.*"))
    if result.returncode or len(files) != 1 or not files[0].is_file():
        raise JobError("Media download failed. The source may be unavailable, blocked, or over the size limit.")
    if files[0].stat().st_size > MAX_MEDIA_BYTES:
        raise JobError("The downloaded media exceeds 96 MiB.")
    check_duration({"duration": cli["duration_seconds"](files[0])}, MAX_SECONDS["visual"])
    return files[0]


def package(result, scratch):
    archive = scratch / "analysis.zip"
    candidates = [result / name for name in (
        "SUMMARY.md", "metadata.md", "metadata.json", "transcript.md", "timeline.md", "contact-sheet.jpg",
        "result.json", "frames/ocr-combined.md",
    )]
    candidates.extend(sorted((result / "frames").glob("*.jpg")))
    total = 0
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as output:
        for file in candidates:
            if not file.is_file():
                continue
            total += file.stat().st_size
            if total > MAX_RESULT_BYTES:
                raise JobError("The analysis exceeded the 20 MiB result limit.")
            output.write(file, file.relative_to(result))
    with archive.open("rb") as stream:
        shutil.copyfileobj(stream, sys.stdout.buffer)


def analyze(source, mode, language, scratch):
    cli = runpy.run_path(str(ROOT / "watch-video"))
    info = cli["probe_source"](source)
    if info.get("availability") not in (None, "public"):
        raise JobError("This mode accepts public videos only.")
    duration = check_duration(info, MAX_SECONDS[mode])
    result = scratch / "result"
    result.mkdir()
    caption = cli["download_caption"](source, scratch, info, language, None, None)
    transcript = cli["write_caption_transcript"](result, caption) if caption else None

    if mode == "visual":
        media = media_download(cli, source, scratch)
        command = [
            sys.executable, str(ROOT / "watch-video"), str(media), "--out", str(scratch / "visual"),
            "--device", "cpu", "--model", "tiny", "--max-frames", "20", "--periodic", "15",
        ]
        if transcript:
            command += ["--captions", str(caption["path"]), "--caption-language", caption["language"]]
        elif language.split("-", 1)[0] in {"ja", "en"}:
            command += ["--language", language.split("-", 1)[0]]
        if subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
            raise JobError("Visual analysis failed. Try captions mode or run watch-video in local Codex.")
        result = scratch / "visual"

    cli["write_metadata"](result, info, source)
    text_file = result / "transcript.txt"
    transcript_available = text_file.is_file() and bool(text_file.read_text(encoding="utf-8").strip())
    source_kind = (caption["kind"] if transcript else "local-whisper") if transcript_available else None
    frame_count = len(list((result / "frames").glob("*.jpg")))
    ocr_file = result / "frames" / "ocr-combined.md"
    ocr_available = ocr_file.is_file()
    (result / "SUMMARY.md").write_text(
        f"# watch-video\n\n- Source: {source}\n- Duration: {duration}s\n"
        f"- Transcript source: {source_kind or 'unavailable'}\n- Key frames: {frame_count}\n"
        f"- OCR file: {'available' if ocr_available else 'unavailable'}\n",
        encoding="utf-8",
    )
    (result / "result.json").write_text(json.dumps({
        "source": source,
        "mode": mode,
        "duration_seconds": duration,
        "transcript_source": source_kind,
        "transcript_available": transcript_available,
        "frame_count": frame_count,
        "ocr_available": ocr_available,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    package(result, scratch)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("mode", choices=MAX_SECONDS)
    parser.add_argument("language")
    args = parser.parse_args()
    try:
        source = canonical_url(args.url)
        if not LANGUAGE.fullmatch(args.language):
            raise JobError("Use auto or a language tag such as ja or en.")
        with tempfile.TemporaryDirectory(prefix="watch-video-") as folder:
            # Provider diagnostics may contain untrusted text and signed media links.
            with open(os.devnull, "w", encoding="utf-8") as quiet, redirect_stderr(quiet):
                analyze(source, args.mode, args.language, Path(folder))
    except JobError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, SystemExit):
        print("Analysis failed. Try again or use local Codex for more detailed diagnostics.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

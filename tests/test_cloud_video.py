"""Cloud entry-point limits and packaging, without contacting video providers."""
import io
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
MODULE = runpy.run_path(str(ROOT / "scripts" / "cloud_video.py"))
JobError = MODULE["JobError"]


class CloudVideoTests(unittest.TestCase):
    def test_canonicalization_keeps_only_public_video_identifiers(self):
        canonicalize = MODULE["canonical_url"]
        self.assertEqual(
            canonicalize("https://youtu.be/gBumdOWWMhY?si=tracking#t=20"),
            "https://www.youtube.com/watch?v=gBumdOWWMhY",
        )
        self.assertEqual(
            canonicalize("https://twitter.com/starwars/status/665052190608723968?s=20"),
            "https://x.com/i/web/status/665052190608723968",
        )
        for value in (
            "http://youtu.be/gBumdOWWMhY",
            "https://127.0.0.1/",
            "https://[::1]/",
            "https://www.youtube.com.example.com/watch?v=gBumdOWWMhY",
            "https://user:password@www.youtube.com/watch?v=gBumdOWWMhY",
            "https://www.youtube.com:443/watch?v=gBumdOWWMhY",
            "https://www.youtube.com/watch?v=gBumdOWWMhY&v=aircAruvnKk",
            "https://www.youtube.com/watch?v=gBumdOWWMhY\n",
            "https://www.youtube.com/playlist?list=anything",
            "file:///tmp/test.mp4",
        ):
            with self.subTest(value=value), self.assertRaises(JobError):
                canonicalize(value)

    def test_duration_limits_fail_closed(self):
        validate = MODULE["check_duration"]
        self.assertEqual(validate({"duration": 900}, 900), 900)
        for value in ({}, {"duration": float("nan")}, {"duration": 901}, {"duration": True},
                      {"duration": 10, "live_status": "is_live"}):
            with self.subTest(value=value), self.assertRaises(JobError):
                validate(value, 900)

    def test_caption_analysis_reuses_cli_parser_and_excludes_original_media(self):
        run = MODULE["analyze"]
        code = run.__globals__["runpy"]
        load = code.run_path
        with tempfile.TemporaryDirectory() as folder:
            scratch = Path(folder)
            vtt = scratch / "test.vtt"
            vtt.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nこんにちは\n", encoding="utf-8")
            cli = load(str(ROOT / "watch-video"))
            with patch.dict(cli, {
                "probe_source": lambda url: {"duration": 10, "title": "テスト"},
                "download_caption": lambda *args: {"path": vtt, "kind": "manual-caption", "language": "ja"},
            }):
                buffer = io.BytesIO()
                globals_ = run.__globals__
                with patch.object(code, "run_path", return_value=cli), patch.dict(
                    globals_, {"sys": SimpleNamespace(stdout=SimpleNamespace(buffer=buffer))}
                ):
                    run("https://www.youtube.com/watch?v=gBumdOWWMhY", "captions", "ja", scratch)
            with ZipFile(buffer) as archive:
                self.assertIn("こんにちは", archive.read("transcript.md").decode())
                self.assertEqual(json.loads(archive.read("result.json"))["transcript_source"], "manual-caption")
                self.assertNotIn("test.vtt", archive.namelist())


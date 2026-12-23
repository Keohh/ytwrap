"""Offline tests. Run with: python -m unittest"""
import http.client
import json
import os
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import ytwrap
from ytwrap import Options, WrapperError


def pretend(system: str, machine: str, musl: bool = False):
    return (mock.patch.multiple(ytwrap, WINDOWS=system == "windows", MACOS=system == "macos",
                                LINUX=system == "linux", EXE=".exe" if system == "windows" else "",
                                is_musl=lambda: musl),
            mock.patch("platform.machine", lambda: machine))


class Platforms(unittest.TestCase):
    def test_file_names(self):
        for system, machine, musl, expected in (
            ("windows", "AMD64", False, ("yt-dlp.exe", "ffmpeg-master-latest-win64-gpl.zip", "deno-x86_64-pc-windows-msvc.zip")),
            ("windows", "ARM64", False, ("yt-dlp_arm64.exe", "ffmpeg-master-latest-winarm64-gpl.zip", "deno-aarch64-pc-windows-msvc.zip")),
            ("windows", "x86", False, ("yt-dlp_x86.exe", "ffmpeg-master-latest-win32-gpl.zip", None)),
            ("macos", "arm64", False, ("yt-dlp_macos", None, "deno-aarch64-apple-darwin.zip")),
            ("macos", "x86_64", False, ("yt-dlp_macos", None, "deno-x86_64-apple-darwin.zip")),
            ("linux", "x86_64", False, ("yt-dlp_linux", "ffmpeg-master-latest-linux64-gpl.tar.xz", "deno-x86_64-unknown-linux-gnu.zip")),
            ("linux", "aarch64", False, ("yt-dlp_linux_aarch64", "ffmpeg-master-latest-linuxarm64-gpl.tar.xz", "deno-aarch64-unknown-linux-gnu.zip")),
            ("linux", "x86_64", True, ("yt-dlp_musllinux", None, None)),
        ):
            first, second = pretend(system, machine, musl)
            with self.subTest(system=system, machine=machine, musl=musl), first, second:
                self.assertEqual((ytwrap.ytdlp_asset(), ytwrap.ffmpeg_asset(), ytwrap.deno_asset()), expected)


class Checksums(unittest.TestCase):
    good = "ab" * 32

    def test_list_needs_an_exact_name(self):
        text = f"{'cd' * 32}  yt-dlp.exe\n{self.good}  yt-dlp\n"
        self.assertEqual(ytwrap.checksum_from_list(text, "yt-dlp"), self.good)
        with self.assertRaises(WrapperError):
            ytwrap.checksum_from_list(text, "yt-dlp_macos")

    def test_both_deno_layouts(self):
        self.assertEqual(ytwrap.checksum_from_sidecar(f"{self.good}  deno.zip\n"), self.good)
        windows = f"\r\nAlgorithm : SHA256\r\nHash      : {self.good.upper()}\r\nPath      : C:\\a\\deno.zip\r\n"
        self.assertEqual(ytwrap.checksum_from_sidecar(windows), self.good)

    def test_altered_download_is_not_installed(self):
        def fake_fetch(url, dest, label="", progress=None):
            name = ytwrap.ytdlp_asset()
            dest.write_text(f"{self.good}  {name}\n" if url.endswith("SHA2-256SUMS") else "altered")
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, YTWRAP_HOME=home), \
                mock.patch.object(ytwrap, "fetch", fake_fetch):
            with self.assertRaisesRegex(WrapperError, "checksum"):
                ytwrap.install("yt-dlp")
            self.assertEqual(list(ytwrap.bin_dir().iterdir()), [])

    def test_archives_only_yield_the_named_programs(self):
        with tempfile.TemporaryDirectory() as folder:
            archive, out = Path(folder) / "a.zip", Path(folder) / "out"
            out.mkdir()
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("../../evil", "no")
                bundle.writestr("x/bin/deno" + ytwrap.EXE, "yes")
            ytwrap.extract_programs(archive, ["deno"], out)
            self.assertEqual([path.name for path in out.iterdir()], ["deno" + ytwrap.EXE])


class Arguments(unittest.TestCase):
    def build(self, tools=("ffmpeg", "ffprobe", "deno"), **options):
        with mock.patch.object(ytwrap, "find", lambda tool: f"/x/{tool}" if tool in tools else None):
            return ytwrap.build_args(Options(**options))

    def test_video(self):
        args = self.build(quality="1080")
        self.assertIn("res:1080", args[args.index("-S") + 1])
        self.assertEqual(args[args.index("--merge-output-format") + 1], "mp4/mkv")
        self.assertIn("--no-playlist", args)

    def test_audio(self):
        args = self.build(audio="mp3")
        self.assertEqual(args[args.index("--audio-format") + 1], "mp3")
        self.assertNotIn("--embed-thumbnail", self.build(audio="wav"))

    def test_without_ffmpeg(self):
        args = self.build(tools=())
        self.assertTrue(args[args.index("-f") + 1].startswith("b["))
        self.assertNotIn("--embed-metadata", args)
        with self.assertRaisesRegex(WrapperError, "FFmpeg"):
            self.build(tools=(), audio="mp3")

    def test_bad_values(self):
        for bad in ({"quality": "9000"}, {"container": "avi"}, {"cookies_from": "x:y"}, {"subtitles": "en --exec"}):
            with self.subTest(bad), self.assertRaises(WrapperError):
                self.build(**bad)
        for url in ("", "--exec=x", "file:///etc/passwd", "https://", "https://a b"):
            with self.subTest(url), self.assertRaises(WrapperError):
                ytwrap.check_url(url)


class Page(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        for patch in (mock.patch.dict(os.environ, YTWRAP_HOME=self.home.name),
                      mock.patch.object(ytwrap, "find", lambda tool: None)):
            patch.start()
            self.addCleanup(patch.stop)
        self.app = ytwrap.App()
        self.server = ytwrap.Server(("127.0.0.1", 0), type("H", (ytwrap.Handler,), {"app": self.app}))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.app.close)

    def ask(self, method, path, body=None, token=None, host=None):
        port = self.server.server_address[1]
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        headers = {"X-Ytwrap-Token": self.app.token if token is None else token, "Host": host or f"127.0.0.1:{port}"}
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        result = response.status, response.read()
        connection.close()
        return result

    def test_access(self):
        self.assertEqual(self.ask("GET", "/")[0], 200)
        self.assertEqual(self.ask("GET", "/api/state")[0], 200)
        self.assertEqual(self.ask("GET", "/api/state", token="wrong")[0], 403)
        self.assertEqual(self.ask("GET", "/", host="evil.example")[0], 403)
        self.assertEqual(self.ask("GET", "/../ytwrap.py")[0], 404)

    def test_page_cannot_pass_raw_arguments(self):
        with mock.patch.object(ytwrap.App, "run", lambda app, job: setattr(job, "state", "done")):
            status, _ = self.ask("POST", "/api/jobs", {"urls": ["https://a.example/v"], "options": {"extra": ["--exec", "x"]}})
        self.assertEqual(status, 200)
        self.assertEqual(self.app.jobs[0].options.extra, [])

    def test_bad_requests(self):
        for body in ({"urls": []}, {"urls": ["--exec"]}, {"urls": ["https://a.example"], "options": {"playlist": "yes"}},
                     {"urls": ["https://a.example"], "options": {"folder": "relative"}}, []):
            with self.subTest(body):
                self.assertEqual(self.ask("POST", "/api/jobs", body)[0], 400)


if __name__ == "__main__":
    unittest.main()

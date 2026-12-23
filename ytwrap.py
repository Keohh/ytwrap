#!/usr/bin/env python3
"""ytwrap - a small wrapper around yt-dlp for Windows, macOS and Linux.

Needs Python 3.9 or newer and nothing from pip. yt-dlp itself is fetched from
its official GitHub releases and checked against the published SHA-256.

    python ytwrap.py                      open the app in your browser
    python ytwrap.py get URL              download from the command line
    python ytwrap.py get URL --audio mp3
    python ytwrap.py setup                install yt-dlp, FFmpeg and Deno
    python ytwrap.py raw -- ARGS          run yt-dlp directly with any arguments

It can also be imported:

    import ytwrap
    files = ytwrap.download("https://...", ytwrap.Options(quality="1080"))
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import hmac
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
import zipfile
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional

__version__ = "1.0.0"

WINDOWS = os.name == "nt"
MACOS = sys.platform == "darwin"
LINUX = sys.platform.startswith("linux")
EXE = ".exe" if WINDOWS else ""

YTDLP_RELEASE = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/"
FFMPEG_RELEASE = "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/"
DENO_RELEASE = "https://github.com/denoland/deno/releases/latest/download/"

QUALITIES = ("best", "2160", "1440", "1080", "720", "480", "360")
AUDIO_FORMATS = ("mp3", "m4a", "opus", "wav", "best")
BROWSERS = ("brave", "chrome", "chromium", "edge", "firefox", "opera", "safari", "vivaldi", "whale")

Progress = Callable[[str, int, int], None]  # (label, bytes done, bytes total or 0)


class WrapperError(Exception):
    """A problem worth showing to the user as is, without a traceback."""


# --------------------------------------------------------------------------
# Folders and settings
# --------------------------------------------------------------------------

def data_dir() -> Path:
    if os.environ.get("YTWRAP_HOME"):
        return Path(os.environ["YTWRAP_HOME"]).expanduser()
    if WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "ytwrap"
    if MACOS:
        return Path.home() / "Library" / "Application Support" / "ytwrap"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "ytwrap"


def bin_dir() -> Path:
    return data_dir() / "bin"


def downloads_dir() -> Path:
    """The user's Downloads folder, including when they have moved it."""
    fallback = Path.home() / "Downloads"
    try:
        if WINDOWS:
            import winreg
            key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
                value, _ = winreg.QueryValueEx(handle, "{374DE290-123F-4565-9164-39C4925E467B}")
            return Path(os.path.expandvars(value))
        if LINUX and shutil.which("xdg-user-dir"):
            found = subprocess.run(["xdg-user-dir", "DOWNLOAD"], capture_output=True,
                                   text=True, timeout=5).stdout.strip()
            # xdg-user-dir answers with the home folder when nothing is configured
            if found and Path(found) != Path.home():
                return Path(found)
    except (OSError, subprocess.SubprocessError):
        pass
    return fallback


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(value, indent=2), encoding="utf-8")
    os.replace(temp, path)


# --------------------------------------------------------------------------
# Installing yt-dlp, FFmpeg and Deno
# --------------------------------------------------------------------------

def cpu() -> str:
    machine = platform.machine().lower()
    if machine in ("amd64", "x86_64", "x64"):
        return "x64"
    if machine in ("arm64", "aarch64"):
        return "arm64"
    if machine in ("x86", "i386", "i686"):
        return "x86"
    return machine


def is_musl() -> bool:
    """True on Alpine and other Linux systems that don't use glibc."""
    return LINUX and platform.libc_ver()[0] != "glibc" and any(Path("/lib").glob("ld-musl-*"))


def ytdlp_asset() -> str:
    arch = cpu()
    if WINDOWS:
        return {"arm64": "yt-dlp_arm64.exe", "x86": "yt-dlp_x86.exe"}.get(arch, "yt-dlp.exe")
    if MACOS:
        return "yt-dlp_macos"
    if LINUX and arch in ("x64", "arm64"):
        base = "yt-dlp_musllinux" if is_musl() else "yt-dlp_linux"
        return base + ("_aarch64" if arch == "arm64" else "")
    if sys.version_info >= (3, 11):
        return "yt-dlp"  # the build that runs on the installed Python
    raise WrapperError(f"There is no ready-made yt-dlp for this computer ({arch}). "
                       "Install Python 3.11 or newer, then run setup again.")


def ffmpeg_asset() -> Optional[str]:
    arch = cpu()
    if WINDOWS:
        name = {"x64": "win64", "arm64": "winarm64", "x86": "win32"}.get(arch)
        return f"ffmpeg-master-latest-{name}-gpl.zip" if name else None
    if LINUX and not is_musl():
        name = {"x64": "linux64", "arm64": "linuxarm64"}.get(arch)
        return f"ffmpeg-master-latest-{name}-gpl.tar.xz" if name else None
    return None  # the project publishes no macOS build


def deno_asset() -> Optional[str]:
    arch = {"x64": "x86_64", "arm64": "aarch64"}.get(cpu())
    if not arch or is_musl():
        return None
    if WINDOWS:
        return f"deno-{arch}-pc-windows-msvc.zip"
    if MACOS:
        return f"deno-{arch}-apple-darwin.zip"
    if LINUX:
        return f"deno-{arch}-unknown-linux-gnu.zip"
    return None


def manual_hint(tool: str) -> str:
    """What to type when we can't install FFmpeg or Deno ourselves."""
    if MACOS:
        return f"brew install {tool}"
    if WINDOWS:
        return {"ffmpeg": "winget install Gyan.FFmpeg",
                "deno": "winget install DenoLand.Deno"}.get(tool, "")
    for manager, command in (("apt", "sudo apt install"), ("dnf", "sudo dnf install"),
                             ("pacman", "sudo pacman -S"), ("apk", "sudo apk add"),
                             ("zypper", "sudo zypper install")):
        if shutil.which(manager):
            # Debian, Ubuntu and Fedora have no Deno package, but Node.js works too
            package = "nodejs" if tool == "deno" and manager in ("apt", "dnf") else tool
            return f"{command} {package}"
    return f"install {tool} with your package manager"


def fetch(url: str, dest: Path, label: str = "", progress: Optional[Progress] = None) -> None:
    """Download url to dest over verified HTTPS."""
    request = urllib.request.Request(url, headers={"User-Agent": f"ytwrap/{__version__}"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response, open(dest, "wb") as out:
            total = int(response.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = response.read(1 << 18)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if progress:
                    progress(label, done, total)
            if total and done != total:
                raise WrapperError(f"The download of {label or url} was cut short. Try again.")
            return
    except urllib.error.HTTPError as error:
        raise WrapperError(f"{url} answered with HTTP {error.code}.") from error
    except (urllib.error.URLError, OSError) as error:
        reason = getattr(error, "reason", error)
        # Python from python.org on macOS ships without root certificates until
        # the user runs a script. curl uses the system's own and still verifies.
        if not (isinstance(reason, ssl.SSLCertVerificationError) and shutil.which("curl")):
            raise WrapperError(f"Could not download {url}: {reason}") from error
    result = subprocess.run(["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https",
                             "-o", str(dest), url], capture_output=True, text=True)
    if result.returncode:
        raise WrapperError(f"Could not download {url}: {result.stderr.strip()}")
    if progress:
        size = dest.stat().st_size
        progress(label, size, size)


def fetch_text(url: str) -> str:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "file"
        fetch(url, path)
        return path.read_text(encoding="utf-8", errors="replace")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def checksum_from_list(text: str, name: str) -> str:
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == name and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            return parts[0].lower()
    raise WrapperError(f"No published checksum was found for {name}.")


def checksum_from_sidecar(text: str) -> str:
    # Deno's Windows files use PowerShell's layout, the others use sha256sum's.
    found = re.findall(r"\b[0-9a-fA-F]{64}\b", text)
    if len(found) != 1:
        raise WrapperError("The published checksum could not be read.")
    return found[0].lower()


def put_in_place(source: Path, target: Path) -> None:
    if not WINDOWS:
        source.chmod(0o755)
    try:
        os.replace(source, target)
    except PermissionError as error:
        raise WrapperError(f"{target.name} is in use. Wait for downloads to finish, then try again.") from error


def extract_programs(archive: Path, names: list, folder: Path) -> list:
    """Copy just the named programs out of an archive, ignoring its folder layout."""
    wanted = {name + EXE for name in names}
    found = {}

    def save(name: str, stream) -> None:
        out = folder / name
        with stream, open(out, "wb") as handle:
            shutil.copyfileobj(stream, handle)
        found[name] = out

    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                name = info.filename.rsplit("/", 1)[-1]
                if name in wanted and name not in found:
                    save(name, bundle.open(info))
    else:
        with tarfile.open(archive) as bundle:
            for member in bundle:
                name = member.name.rsplit("/", 1)[-1]
                if member.isfile() and name in wanted and name not in found:
                    save(name, bundle.extractfile(member))
    missing = wanted - set(found)
    if missing:
        raise WrapperError(f"{archive.name} did not contain {', '.join(sorted(missing))}.")
    return list(found.values())


def install(tool: str, progress: Optional[Progress] = None, force: bool = False) -> bool:
    """Install or update one of 'yt-dlp', 'ffmpeg' and 'deno'.

    Returns False if the newest version was already there.
    """
    if tool == "yt-dlp":
        asset, base = ytdlp_asset(), YTDLP_RELEASE
        published = lambda: checksum_from_list(fetch_text(base + "SHA2-256SUMS"), asset)
    elif tool == "ffmpeg":
        asset, base = ffmpeg_asset(), FFMPEG_RELEASE
        published = lambda: checksum_from_list(fetch_text(base + "checksums.sha256"), asset)
    elif tool == "deno":
        asset, base = deno_asset(), DENO_RELEASE
        published = lambda: checksum_from_sidecar(fetch_text(f"{base}{asset}.sha256sum"))
    else:
        raise ValueError(tool)
    if not asset:
        raise WrapperError(f"There is no ready-made {tool} for this computer. Run: {manual_hint(tool)}")

    folder = bin_dir()
    folder.mkdir(parents=True, exist_ok=True)
    record_path = data_dir() / "installed.json"
    record = read_json(record_path)
    main_file = folder / (tool + EXE)

    # "latest" can move between reading the checksum and downloading the file,
    # so a mismatch gets one more try with a fresh checksum.
    for attempt in range(2):
        expected = published()
        if not force and main_file.exists() and record.get(tool) == expected:
            return False
        # Same drive as the target, so the final move can't leave half a file
        with tempfile.TemporaryDirectory(dir=str(folder), prefix=".new-") as temp:
            archive = Path(temp) / asset
            fetch(base + asset, archive, tool, progress)
            if not hmac.compare_digest(sha256(archive), expected):
                if attempt == 0:
                    continue
                raise WrapperError(f"{asset} does not match its published checksum, so it was not installed.")
            if tool == "yt-dlp":
                put_in_place(archive, main_file)
            else:
                unpacked = Path(temp) / "unpacked"
                unpacked.mkdir()
                programs = ["ffmpeg", "ffprobe"] if tool == "ffmpeg" else ["deno"]
                for path in extract_programs(archive, programs, unpacked):
                    put_in_place(path, folder / path.name)
        record[tool] = expected
        write_json(record_path, record)
        return True
    return False


# --------------------------------------------------------------------------
# Finding the programs
# --------------------------------------------------------------------------

def quiet_flags() -> dict:
    """Stop Windows flashing a console window for each program we start."""
    return {"creationflags": 0x08000000} if WINDOWS else {}


def find(tool: str) -> Optional[str]:
    """Our own copy first, then whatever is on PATH."""
    own = bin_dir() / (tool + EXE)
    if own.is_file():
        return str(own)
    found = shutil.which(tool)
    if not found and MACOS:
        # Apps started from Finder don't get Homebrew's folders on PATH
        for folder in ("/opt/homebrew/bin", "/usr/local/bin"):
            if os.access(f"{folder}/{tool}", os.X_OK):
                return f"{folder}/{tool}"
    return found


def ytdlp_command() -> list:
    path = find("yt-dlp")
    if not path:
        raise WrapperError("yt-dlp is not installed yet. Run setup first.")
    own = Path(path).parent == bin_dir()
    if own and not WINDOWS and not MACOS:
        with open(path, "rb") as handle:
            if handle.read(4) != b"\x7fELF":  # the build that needs Python
                return [sys.executable, path]
    return [path]


def program_version(command: list) -> str:
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL, **quiet_flags())
        return done.stdout.strip() if done.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


_node_ok: dict = {}


def javascript_runtime() -> Optional[tuple]:
    """(name, path) of a runtime yt-dlp can use for YouTube, or None."""
    deno = find("deno")
    if deno:
        return "deno", deno
    node = find("node")
    if node:
        if node not in _node_ok:
            match = re.match(r"v(\d+)", program_version([node, "--version"]))
            _node_ok[node] = bool(match and int(match.group(1)) >= 22)
        if _node_ok[node]:
            return "node", node
    return None


def missing_tools() -> list:
    """What is still missing, why it matters, and whether we can install it."""
    out = []
    if not find("yt-dlp"):
        out.append({"tool": "yt-dlp", "why": "does the downloading", "auto": True, "hint": ""})
    if not (find("ffmpeg") and find("ffprobe")):
        out.append({"tool": "ffmpeg", "why": "joins HD video with its sound and converts audio",
                    "auto": bool(ffmpeg_asset()), "hint": manual_hint("ffmpeg")})
    if not javascript_runtime():
        out.append({"tool": "deno", "why": "lets yt-dlp read every YouTube format",
                    "auto": bool(deno_asset()), "hint": manual_hint("deno")})
    return out


# --------------------------------------------------------------------------
# Options and the yt-dlp command line
# --------------------------------------------------------------------------

@dataclasses.dataclass
class Options:
    folder: str = ""             # empty means the Downloads folder
    quality: str = "best"        # best, or the largest height to accept
    container: str = "mp4"       # mp4 (mkv when the codecs need it) or mkv
    audio: str = ""              # empty for video, or one of AUDIO_FORMATS
    playlist: bool = False       # whole playlist rather than one video
    subtitles: str = ""          # languages such as "en" or "en,es", empty for none
    metadata: bool = True        # title, chapters, and cover art for audio
    cookies_from: str = ""       # browser to borrow a sign-in from
    extra: list = dataclasses.field(default_factory=list)  # more yt-dlp arguments

    def check(self) -> "Options":
        def one_of(name: str, allowed: tuple) -> None:
            if getattr(self, name) not in allowed:
                raise WrapperError(f"{getattr(self, name)!r} is not a valid {name}. Use one of: {', '.join(filter(None, allowed))}")
        one_of("quality", QUALITIES)
        one_of("container", ("mp4", "mkv"))
        one_of("audio", ("",) + AUDIO_FORMATS)
        one_of("cookies_from", ("",) + BROWSERS)
        if self.subtitles and not re.fullmatch(r"[A-Za-z0-9.*_,-]+", self.subtitles):
            raise WrapperError("Subtitle languages look like en or en,es.")
        if self.audio and self.audio != "best" and not (find("ffmpeg") and find("ffprobe")):
            raise WrapperError(f"Converting to {self.audio} needs FFmpeg. Run setup, or: {manual_hint('ffmpeg')}")
        return self

    def target(self) -> Path:
        return Path(self.folder).expanduser() if self.folder else downloads_dir()


def tool_args() -> list:
    """Tell yt-dlp where the helper programs are."""
    args = []
    ffmpeg = find("ffmpeg")
    if ffmpeg:
        args += ["--ffmpeg-location", str(Path(ffmpeg).parent)]
    runtime = javascript_runtime()
    if runtime:
        args += ["--js-runtimes", f"{runtime[0]}:{runtime[1]}"]
    return args


def build_args(options: Options) -> list:
    """Translate Options into yt-dlp arguments, without the URL."""
    options.check()
    have_ffmpeg = bool(find("ffmpeg") and find("ffprobe"))
    # A stray yt-dlp.conf could change the file names and output we rely on
    args = ["--ignore-config", "--encoding", "utf-8", *tool_args()]

    if options.audio:
        first = "ba[ext=m4a]/" if options.audio == "m4a" else ""
        args += ["-f", f"{first}ba/b"]
        if have_ffmpeg:
            args += ["-x", "--audio-format", options.audio, "--audio-quality", "0"]
    else:
        # YouTube also lists AI-upscaled copies as if they were real resolutions.
        # Skip those unless there is nothing else.
        real = "[format_note!*=?AI-upscaled]"
        args += ["-f", f"bv*{real}+ba/b{real}/bv*+ba/b" if have_ffmpeg else f"b{real}/b"]
        limit = "" if options.quality == "best" else f":{options.quality}"
        order = f"lang,res{limit},fps,hdr:12"
        if options.container == "mp4":
            order += ",vext:mp4,aext:m4a,vcodec:h264,acodec:aac"  # same size, plays on more devices
            merge = "mp4/mkv"
        else:
            merge = "mkv"
        args += ["-S", order]
        if have_ffmpeg:
            args += ["--merge-output-format", merge]

    if options.metadata and have_ffmpeg:
        args += ["--embed-metadata", "--embed-chapters"]
        if options.audio and options.audio != "wav":  # wav can't hold a picture
            args += ["--embed-thumbnail"]
    if options.subtitles and not options.audio:
        args += ["--write-subs", "--write-auto-subs", "--sub-langs", options.subtitles]
        if have_ffmpeg:
            args += ["--embed-subs"]
    if options.cookies_from:
        args += ["--cookies-from-browser", options.cookies_from]

    name = "%(title).150B [%(id)s].%(ext)s"
    if options.playlist:
        name = "%(playlist_title,playlist_id|Singles).100B/%(playlist_index&{} - |)s" + name
    args += ["--yes-playlist" if options.playlist else "--no-playlist",
             "-P", str(options.target()), "-o", name]
    return args + list(options.extra)


def check_url(url: str) -> str:
    url = url.strip()
    if not re.match(r"https?://[^\s/]+", url, re.I) or re.search(r"\s", url):
        raise WrapperError(f"{url[:80]!r} is not a web address. It should start with https://")
    return url


HINTS = (  # the first match wins
    (r"Could not copy .* cookie database|Failed to decrypt", "Close that browser completely, or use Firefox. Chrome and Edge on Windows often block this."),
    (r"sign in to confirm|login required|log ?in|cookies", "The site wants a signed-in visitor. Pick the browser you are signed in with under “Use sign-in from”."),
    (r"DRM", "This video is copy-protected, and yt-dlp does not download those."),
    (r"HTTP Error 404", "There is nothing at this address. Check the link, or whether the video was taken down."),
    (r"HTTP Error 403|nsig|unable to extract|Requested format is not available", "The site may have changed. Update yt-dlp, then try again."),
    (r"Unsupported URL", "yt-dlp does not know this page. Check that the link goes straight to a video."),
    (r"getaddrinfo|Name or service not known|Temporary failure in name|timed out", "Check the internet connection, then try again."),
    (r"No space left|not enough space", "The disk is full. Free some space or choose another folder."),
)


def explain(error: str) -> str:
    for pattern, hint in HINTS:
        if re.search(pattern, error, re.I):
            return hint
    return ""


# --------------------------------------------------------------------------
# Running yt-dlp
# --------------------------------------------------------------------------

MARK = "\x1eytwrap "


def start(command: list, **kwargs) -> subprocess.Popen:
    if not WINDOWS:
        kwargs["start_new_session"] = True  # so stop() can reach FFmpeg as well
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, **quiet_flags(), **kwargs)


def stop(process: subprocess.Popen) -> None:
    """End yt-dlp and everything it started."""
    if process.poll() is not None:
        return
    if WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                       capture_output=True, **quiet_flags())
    else:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(process.pid, sig)
                process.wait(5)
                break
            except subprocess.TimeoutExpired:
                continue
            except ProcessLookupError:
                break
    process.wait()


def machine_args() -> list:
    """Make yt-dlp report progress as lines of JSON."""
    fields = "status,downloaded_bytes,total_bytes,total_bytes_estimate,speed,eta"
    return [
        "--newline", "--progress", "--no-quiet", "--no-simulate", "--color", "never",
        "--progress-template", f"download:{MARK}progress [%(progress.{{{fields}}})j,%(info.{{vcodec}})j]",
        "--progress-template", f"postprocess:{MARK}process %(progress.{{status,postprocessor}})j",
        "--print", f"before_dl:{MARK}item %(.{{id,title,playlist_index,n_entries,playlist_title,height,ext}})j",
        "--print", f"after_move:{MARK}file %(filepath)j",
    ]


def download(url: str, options: Optional[Options] = None,
             on_event: Optional[Callable[[str, object], None]] = None,
             on_start: Optional[Callable[[subprocess.Popen], None]] = None) -> list:
    """Download url and return the paths of the finished files.

    on_event(kind, value) is called with kind "item", "progress", "process",
    "file" or "log" as work goes on. Raises WrapperError if yt-dlp fails.
    """
    options = options or Options()
    command = [*ytdlp_command(), *build_args(options), *machine_args(), "--", check_url(url)]
    try:
        options.target().mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise WrapperError(f"Can't save to {options.target()}: {error.strerror}") from error

    files, errors = [], []
    process = start(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if on_start:
        on_start(process)
    try:
        for raw in process.stdout:
            line = raw.decode("utf-8", "replace").strip("\r\n")
            if line.startswith(MARK):
                kind, _, payload = line[len(MARK):].partition(" ")
                try:
                    value = json.loads(payload)
                except ValueError:
                    continue
                if kind == "progress":
                    value = {**value[0], "sound_only": value[1].get("vcodec") == "none"}
                elif kind == "file":
                    files.append(value)
            elif line:
                kind, value = "log", line
                if line.startswith("ERROR:"):
                    errors.append(line[6:].strip())
            else:
                continue
            if on_event:
                on_event(kind, value)
        code = process.wait()
    finally:
        stop(process)
        process.stdout.close()
    if code:
        error = WrapperError(errors[-1] if errors else f"yt-dlp stopped with code {code}.")
        error.files = files  # a playlist can fail on one video and save the rest
        raise error
    return files


# --------------------------------------------------------------------------
# The browser window
# --------------------------------------------------------------------------

class Job:
    def __init__(self, url: str, options: Options):
        self.id = secrets.token_hex(6)
        self.url, self.options = url, options
        self.reset()

    def reset(self) -> None:
        self.state = "waiting"  # waiting, running, done, failed, stopped
        self.title, self.step, self.error, self.hint = "", "", "", ""
        self.percent = self.speed = self.eta = None
        self.index = self.count = None
        self.files: list = []
        self.log: deque = deque(maxlen=200)
        self.process: Optional[subprocess.Popen] = None
        self.stopping = False

    def on_event(self, kind: str, value) -> None:
        if kind == "item":
            self.title = value.get("title") or self.title
            self.index, self.count = value.get("playlist_index"), value.get("n_entries")
            self.percent, self.step = 0, "Downloading"
        elif kind == "progress":
            self.speed, self.eta = value.get("speed"), value.get("eta")
            if value["sound_only"] and not self.options.audio and self.percent:
                # HD video comes as a picture file, then a small sound file.
                # Keep the bar where it is rather than starting again from 0.
                self.step = "Downloading the sound"
                return
            total = value.get("total_bytes") or value.get("total_bytes_estimate")
            if total:
                # Totals are often estimates that shift, so never move backwards
                percent = 100 * (value.get("downloaded_bytes") or 0) / total
                self.percent = min(100, max(self.percent or 0, percent))
            self.step = "Downloading"
        elif kind == "process":
            if value.get("status") == "started":
                self.speed = self.eta = None
                self.step = {"Merger": "Joining video and sound", "ExtractAudio": "Converting audio",
                             "MoveFiles": "Saving"}.get(value.get("postprocessor"), "Finishing")
        elif kind == "file":
            self.files.append(value)
        elif kind == "log":
            self.log.append(value)

    def view(self) -> dict:
        options = self.options
        what = (options.audio.upper() if options.audio not in ("", "best") else "Audio" if options.audio
                else "Best" if options.quality == "best" else options.quality + "p")
        return {"id": self.id, "url": self.url, "state": self.state, "title": self.title,
                "step": self.step, "percent": self.percent, "speed": self.speed, "eta": self.eta,
                "index": self.index, "count": self.count, "error": self.error, "hint": self.hint,
                "files": [Path(name).name for name in self.files], "what": what,
                "folder": str(options.target()), "log": list(self.log)[-40:] if self.error else []}


class App:
    PARALLEL = 2

    def __init__(self):
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.RLock()
        self.wake = threading.Condition(self.lock)
        self.jobs: list = []
        self.closing = False
        self.setup = {"busy": False, "label": "", "done": 0, "total": 0, "error": "", "note": ""}
        self.tools: dict = {}
        self.refresh_tools()
        self.workers = [threading.Thread(target=self.work, daemon=True) for _ in range(self.PARALLEL)]
        for worker in self.workers:
            worker.start()

    # settings

    @property
    def settings_path(self) -> Path:
        return data_dir() / "settings.json"

    def options_from(self, data: dict) -> Options:
        """Build Options from the page. Extra yt-dlp arguments are not accepted
        here, because some of them can run programs."""
        clean = {}
        for field in dataclasses.fields(Options):
            if field.name == "extra" or field.name not in data:
                continue
            value = data[field.name]
            if type(value) is not type(field.default):
                raise WrapperError(f"Unexpected value for {field.name}.")
            clean[field.name] = value.strip() if isinstance(value, str) else value
        options = Options(**clean).check()
        if options.folder and not options.target().is_absolute():
            raise WrapperError("Give the full path of the folder to save to.")
        return options

    # tools

    def refresh_tools(self) -> None:
        version = program_version([*ytdlp_command(), "--version"]) if find("yt-dlp") else ""
        self.tools = {"ytdlp": version, "missing": missing_tools()}

    def run_setup(self, update: bool) -> None:
        with self.lock:
            if self.setup["busy"]:
                return
            if update and any(job.state == "running" for job in self.jobs):
                raise WrapperError("Wait for the current downloads to finish, then update.")
            self.setup.update(busy=True, error="", note="", label="", done=0, total=0)
        threading.Thread(target=self._setup, args=(update,), daemon=True).start()

    def _setup(self, update: bool) -> None:
        def progress(label: str, done: int, total: int) -> None:
            self.setup.update(label=label, done=done, total=total)
        try:
            if update:
                tools = ["yt-dlp"] + (["deno"] if (bin_dir() / ("deno" + EXE)).exists() else [])
            else:
                tools = [item["tool"] for item in missing_tools() if item["auto"]]
            changed = False
            for tool in tools:
                progress(tool, 0, 0)
                changed = install(tool, progress) or changed
            self.setup["label"] = "Checking"
            self.refresh_tools()
            if update:
                self.setup["note"] = "Updated." if changed else "Already up to date."
        except Exception as error:  # shown on the page
            self.setup["error"] = str(error)
            self.refresh_tools()
        finally:
            self.setup["busy"] = False

    # jobs

    def add(self, urls: list, options: Options) -> None:
        jobs = [Job(check_url(url), options) for url in urls]
        if not jobs:
            raise WrapperError("Paste a link first.")
        with self.wake:
            self.jobs = jobs[::-1] + self.jobs
            self.wake.notify_all()

    def job(self, job_id: str) -> Job:
        for job in self.jobs:
            if job.id == job_id:
                return job
        raise WrapperError("That download is no longer in the list.")

    def work(self) -> None:
        while True:
            with self.wake:
                while True:
                    if self.closing:
                        return
                    job = next((j for j in reversed(self.jobs) if j.state == "waiting"), None)
                    if job:
                        break
                    self.wake.wait()
                job.state, job.step = "running", "Looking up the link"
            self.run(job)

    def run(self, job: Job) -> None:
        def started(process: subprocess.Popen) -> None:
            job.process = process
            if job.stopping:
                stop(process)
        state = "done"
        try:
            download(job.url, job.options, job.on_event, started)
            if not job.files:
                state, job.error = "failed", "yt-dlp finished without saving a file."
        except Exception as error:  # shown on the page
            state, job.error = "failed", str(error)
            job.hint = explain(job.error)
        if job.stopping:
            state, job.error, job.hint = "stopped", "", ""
        job.speed = job.eta = None
        job.state = state

    def act(self, job_id: str, action: str) -> None:
        with self.wake:
            job = self.job(job_id)
            if action == "stop":
                if job.state == "waiting":
                    job.state = "stopped"
                elif job.state == "running":
                    job.stopping = True
                    if job.process:
                        threading.Thread(target=stop, args=(job.process,), daemon=True).start()
            elif action == "retry" and job.state in ("failed", "stopped"):
                job.reset()
                self.wake.notify_all()
            elif action == "remove" and job.state not in ("running", "waiting"):
                self.jobs.remove(job)
            elif action == "show":
                show_in_folder(Path(job.files[-1]) if job.files else job.options.target())

    def close(self) -> None:
        with self.wake:
            self.closing = True
            self.wake.notify_all()
            running = [job for job in self.jobs if job.state == "running"]
            for job in running:
                job.stopping = True
        for job in running:
            if job.process:
                stop(job.process)

    def view(self) -> dict:
        with self.lock:
            return {"jobs": [job.view() for job in self.jobs], "setup": dict(self.setup), "tools": self.tools}


def show_in_folder(path: Path) -> None:
    """Open the file manager, with the file selected where that is possible."""
    if not path.exists():
        path = path.parent
    if not path.exists():
        raise WrapperError("That folder no longer exists.")
    if WINDOWS:
        if path.is_file():
            # explorer wants this exact quoting; file names can't contain quotes
            subprocess.Popen(f'explorer /select,"{path}"')
        else:
            os.startfile(str(path))  # type: ignore[attr-defined]
    elif MACOS:
        subprocess.Popen(["open", "-R", str(path)] if path.is_file() else ["open", str(path)])
    else:
        opener = shutil.which("xdg-open")
        if not opener:
            raise WrapperError(f"The file is in {path.parent if path.is_file() else path}")
        subprocess.Popen([opener, str(path.parent if path.is_file() else path)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


class Handler(BaseHTTPRequestHandler):
    app: App
    server_version = "ytwrap"
    sys_version = ""

    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; "
                         "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def json(self, value: dict, status: int = 200) -> None:
        self.reply(status, json.dumps(value).encode(), "application/json")

    def allowed(self) -> bool:
        """Only our own page may talk to us: the Host check stops DNS rebinding,
        and the token stops other sites and other users of this computer."""
        port = self.server.server_address[1]
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self.json({"error": "Wrong host."}, 403)
            return False
        if self.path.startswith("/api/"):
            sent = (self.headers.get("X-Ytwrap-Token") or "").encode("latin-1", "replace")
            if not hmac.compare_digest(sent, self.app.token.encode()):
                self.json({"error": "This page has expired. Start ytwrap again."}, 403)
                return False
        return True

    def do_GET(self) -> None:
        if not self.allowed():
            return
        if self.path == "/":
            page = Path(__file__).resolve().with_name("ui.html").read_bytes()
            self.reply(200, page, "text/html; charset=utf-8")
        elif self.path == "/api/state":
            self.json(self.app.view())
        elif self.path == "/api/settings":
            saved = read_json(self.app.settings_path)
            defaults = dataclasses.asdict(Options())
            defaults.pop("extra")
            self.json({"options": {**defaults, **{k: v for k, v in saved.items() if k in defaults}},
                       "downloads": str(downloads_dir()), "browsers": BROWSERS, "version": __version__})
        else:
            self.json({"error": "Not found."}, 404)

    def do_POST(self) -> None:
        if not self.allowed():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= 1_000_000:
                raise WrapperError("Too much text at once.")
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("expected an object")
            if self.path == "/api/jobs":
                options = self.app.options_from(data.get("options") or {})
                self.app.add([str(url) for url in data.get("urls") or []], options)
                saved = dataclasses.asdict(options)
                saved.pop("extra")
                write_json(self.app.settings_path, saved)
            elif self.path == "/api/act":
                self.app.act(str(data.get("id")), str(data.get("action")))
            elif self.path == "/api/setup":
                self.app.run_setup(update=bool(data.get("update")))
            elif self.path == "/api/quit":
                self.json({})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            else:
                self.json({"error": "Not found."}, 404)
                return
            self.json(self.app.view())
        except (WrapperError, OSError) as error:
            self.json({"error": str(error)}, 400)
        except ValueError:
            self.json({"error": "That request could not be read."}, 400)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows this option would let another program share the port
    allow_reuse_address = not WINDOWS


def serve(port: int = 0, open_browser: bool = True) -> None:
    def quit_on_signal(*_) -> None:
        raise KeyboardInterrupt
    for name in ("SIGTERM", "SIGHUP"):  # so closing the terminal stops downloads too
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), quit_on_signal)

    app = App()
    handler = type("BoundHandler", (Handler,), {"app": app})
    try:
        server = Server(("127.0.0.1", port), handler)
    except OSError as error:
        raise WrapperError(f"Port {port} is not available: {error.strerror}") from error
    # After the # so that it is never sent over the wire or logged
    address = f"http://127.0.0.1:{server.server_address[1]}/#{app.token}"
    print("ytwrap is running. If no browser window opened, go to:\n")
    print(f"  {address}\n")
    print("Press Ctrl+C here, or Quit on the page, to stop it.", flush=True)
    if open_browser:
        threading.Thread(target=webbrowser.open, args=(address,), daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        app.close()
        server.server_close()


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def terminal_progress(label: str, done: int, total: int) -> None:
    if not sys.stdout.isatty():
        return
    text = f"{done / 1e6:.0f} MB" + (f" of {total / 1e6:.0f} MB" if total else "")
    print(f"\r  {label}: {text}   ", end="\n" if total and done >= total else "", flush=True)


def ensure_ytdlp() -> None:
    if not find("yt-dlp"):
        print("Getting yt-dlp (first run only)...", flush=True)
        install("yt-dlp", terminal_progress)


def run_attached(command: list) -> int:
    """Run yt-dlp in this terminal, with its own progress bar and Ctrl+C."""
    process = subprocess.Popen(command)
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:
            pass  # yt-dlp got it as well and is stopping


def cmd_get(args: argparse.Namespace) -> int:
    ensure_ytdlp()
    options = Options(folder=args.output or "", quality=args.quality, container=args.container,
                      audio=args.audio or "", playlist=args.playlist, subtitles=args.subs or "",
                      metadata=not args.no_metadata, cookies_from=args.cookies_from or "", extra=args.extra)
    # A relative -o means relative to where the command was typed
    if options.folder:
        options.folder = str(Path(options.folder).expanduser().resolve())
    urls = [check_url(url) for url in args.urls]
    command = [*ytdlp_command(), *build_args(options)]
    if args.dry_run:
        full = [*command, "--", *urls]
        print(subprocess.list2cmdline(full) if WINDOWS else shlex.join(full))
        return 0
    for item in missing_tools():
        print(f"Note: {item['tool']} is missing. It {item['why']}. "
              + ("Run the setup command to install it." if item["auto"] else f"Run: {item['hint']}"), file=sys.stderr)
    options.target().mkdir(parents=True, exist_ok=True)
    print(f"Saving to {options.target()}", flush=True)
    return run_attached([*command, "--", *urls])


def cmd_setup(args: argparse.Namespace) -> int:
    wanted = ["yt-dlp", "ffmpeg", "deno"] if args.force else [item["tool"] for item in missing_tools()]
    if not wanted:
        print("Everything is already installed.")
        return 0
    failed = False
    for tool in wanted:
        if not {"yt-dlp": True, "ffmpeg": ffmpeg_asset(), "deno": deno_asset()}[tool]:
            print(f"{tool}: install it yourself with: {manual_hint(tool)}")
            continue
        try:
            print(f"Installing {tool}...", flush=True)
            install(tool, terminal_progress, force=args.force)
        except WrapperError as error:
            failed = True
            print(f"{tool}: {error}", file=sys.stderr)
    return int(failed) or cmd_doctor(args)


def cmd_update(args: argparse.Namespace) -> int:
    tools = ["yt-dlp"] + (["deno"] if (bin_dir() / ("deno" + EXE)).exists() else [])
    for tool in tools:
        changed = install(tool, terminal_progress)
        print(f"{tool}: {'updated' if changed else 'already up to date'}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    print(f"ytwrap {__version__}, Python {platform.python_version()}, {platform.system()} {cpu()}")
    print(f"Its files:   {data_dir()}")
    print(f"Saves to:    {downloads_dir()}")
    path = find("yt-dlp")
    print(f"yt-dlp:      {program_version([*ytdlp_command(), '--version']) or 'does not start'} ({path})" if path else "yt-dlp:      missing")
    ffmpeg = find("ffmpeg")
    print(f"FFmpeg:      {ffmpeg}" if ffmpeg and find("ffprobe") else "FFmpeg:      missing")
    runtime = javascript_runtime()
    print(f"JavaScript:  {runtime[0]} ({runtime[1]})" if runtime else "JavaScript:  missing")
    problems = missing_tools()
    for item in problems:
        print(f"\n{item['tool']} is missing. It {item['why']}.\n  "
              + ("Run the setup command to install it." if item["auto"] else f"Run: {item['hint']}"))
    return int(bool(problems))


def cmd_raw(args: argparse.Namespace) -> int:
    ensure_ytdlp()
    return run_attached([*ytdlp_command(), *tool_args(), *args.args])


def parser() -> argparse.ArgumentParser:
    main_parser = argparse.ArgumentParser(prog="ytwrap", description="A simple front end for yt-dlp. With no command it opens the app in your browser.")
    main_parser.add_argument("--version", action="version", version=f"ytwrap {__version__}")
    commands = main_parser.add_subparsers(dest="command", metavar="command")

    ui = commands.add_parser("ui", help="open the app in your browser (the default)")
    ui.add_argument("--port", type=int, default=0, help="use this port instead of any free one")
    ui.add_argument("--no-browser", action="store_true", help="only print the address")
    ui.set_defaults(run=lambda args: serve(args.port, not args.no_browser) or 0)

    get = commands.add_parser("get", help="download one or more links",
                              epilog="Anything after -- goes to yt-dlp as is, for example: get URL -- --limit-rate 2M")
    get.add_argument("urls", nargs="+", metavar="URL")
    get.add_argument("-o", "--output", metavar="FOLDER", help="where to save (default: your Downloads folder)")
    get.add_argument("-q", "--quality", choices=QUALITIES, default="best", help="largest video height (default: best)")
    get.add_argument("-c", "--container", choices=("mp4", "mkv"), default="mp4", help="file type for video (default: mp4)")
    get.add_argument("-a", "--audio", nargs="?", const="mp3", choices=AUDIO_FORMATS, help="save only the sound (put it after the URL; default: mp3)")
    get.add_argument("-p", "--playlist", action="store_true", help="download the whole playlist")
    get.add_argument("-s", "--subs", nargs="?", const="en", metavar="LANGS", help="add subtitles, such as en or en,es")
    get.add_argument("--cookies-from", choices=BROWSERS, metavar="BROWSER", help="use the sign-in from this browser")
    get.add_argument("--no-metadata", action="store_true", help="leave out title, chapters and cover art")
    get.add_argument("--dry-run", action="store_true", help="print the yt-dlp command without running it")
    get.set_defaults(run=cmd_get)

    setup = commands.add_parser("setup", help="install whatever is missing")
    setup.add_argument("--force", action="store_true", help="install fresh copies of everything")
    setup.set_defaults(run=cmd_setup)
    commands.add_parser("update", help="get the newest yt-dlp").set_defaults(run=cmd_update)
    commands.add_parser("doctor", help="show what is installed").set_defaults(run=cmd_doctor)
    commands.add_parser("raw", help="run yt-dlp with your own arguments").set_defaults(run=cmd_raw)
    return main_parser


def main(argv: Optional[list] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # old Windows consoles lack some letters
    # Handled by hand because argparse would try to read yt-dlp's own options
    extra: list = []
    if argv[:1] == ["raw"]:
        argv, extra = ["raw"], argv[2:] if argv[1:2] == ["--"] else argv[1:]
    elif "--" in argv:
        cut = argv.index("--")
        argv, extra = argv[:cut], argv[cut + 1:]
    args = parser().parse_args(argv or ["ui"])
    args.extra = args.args = extra
    try:
        return args.run(args)
    except WrapperError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())

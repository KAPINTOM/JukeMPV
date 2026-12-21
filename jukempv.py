#!/usr/bin/env python3
"""
jukempv — YouTube playlist quick-launcher for mpv.

Shows an interactive terminal menu (playlist, then playback speed) and hands
control over to mpv.  On POSIX the launcher process is *replaced* by mpv via
os.execv, so nothing lingers in memory.  Windows has no true process
replacement, so mpv runs as a child process there and its exit code is
propagated.

Usage:
    python jukempv.py [options] [path/to/playlists.json]

Options:
    --list         List playlist names and exit.
    --playlist NAME
                   Launch a named playlist without the playlist menu.
    --url URL      Load a YouTube or YouTube Music link directly.
    --speed SPEED  Use this playback speed without the speed menu.
    --dry-run      Show the mpv command without launching it.
    --no-video     Never open a video window (audio only).
    --no-shuffle   Play playlists in their original order.

Config format (playlists.json):
    {
        "Lo-Fi Chill": "https://www.youtube.com/playlist?list=...",
        "Deep Focus":  "https://www.youtube.com/playlist?list=..."
    }

Entries can be added automatically with add-to-playlist.py.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import shlex
import subprocess
import sys
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlparse

# ── Constants ─────────────────────────────────────────────────────────────────

CONFIG_FILENAME = "playlists.json"

MIN_SPEED = 0.01    # mpv's documented lower bound for --speed
MAX_SPEED = 100.0   # mpv's documented upper bound for --speed

_PRESET_SPEEDS: tuple[float, ...] = (
    0.75, 0.80, 0.85, 0.90, 0.95,
    1.00,
    1.25, 1.50, 1.75, 2.00,
)
_DEFAULT_SPEED: float = 1.00

# "bestaudio" alone makes yt-dlp fail on sources that expose no audio-only
# stream; the "/best" fallback lets mpv still play them.
_YTDL_FORMAT = "bestaudio/best"
_AUDIO_PITCH_CORRECTION = "--audio-pitch-correction=no"

_RULE_WIDTH = 37

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_UNSAFE_URL_CHARS = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")
_INT_RE = re.compile(r"[+-]?[0-9]+")   # ASCII only: int() also takes "1_0" and "١"
_YOUTUBE_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
})


# ── Output encoding & ANSI colour support ─────────────────────────────────────

class Ansi:
    """Terminal colour/style escape sequences."""
    RESET  = "\033[0m"
    BOLD   = "\033[1m"
    DIM    = "\033[2m"
    RED    = "\033[31m"
    GREEN  = "\033[32m"
    YELLOW = "\033[33m"
    BLUE   = "\033[34m"
    CYAN   = "\033[36m"
    WHITE  = "\033[97m"


class _Color:
    """Whether colour is enabled for stdout / stderr (decided once at start-up)."""
    out = False
    err = False


def _enable_windows_vt(std_handle_id: int) -> bool:
    """
    Turn on ANSI/VT processing for one Windows console handle.

    The *current* console mode is read and the VT flag OR-ed in, so existing
    flags are preserved.  Returns False if the handle is not a console.
    """
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetConsoleMode.restype = wintypes.BOOL
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetConsoleMode.restype = wintypes.BOOL

        handle = kernel32.GetStdHandle(std_handle_id & 0xFFFFFFFF)
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        enable_virtual_terminal_processing = 0x0004
        return bool(kernel32.SetConsoleMode(handle, mode.value | enable_virtual_terminal_processing))
    except Exception:
        return False


def _supports_color(stream, std_handle_id: int) -> bool:
    """Colour only on real terminals, and honour the NO_COLOR convention."""
    if os.environ.get("NO_COLOR"):
        return False
    if stream is None or not stream.isatty():
        return False
    if sys.platform == "win32":
        return _enable_windows_vt(std_handle_id)
    return os.environ.get("TERM", "") != "dumb"


def _init_terminal() -> None:
    """
    Make console output robust:

    * never crash on characters the console encoding can't represent
      (e.g. emoji when output is piped through a legacy Windows code page);
    * enable colour only when it will actually render.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(errors="replace")
            except (OSError, ValueError):
                pass

    _Color.out = _supports_color(sys.stdout, -11)   # STD_OUTPUT_HANDLE
    _Color.err = _supports_color(sys.stderr, -12)   # STD_ERROR_HANDLE


def styled(*codes: str, text: str, err: bool = False) -> str:
    """Wrap *text* with ANSI *codes* (when colour is enabled) and reset."""
    enabled = _Color.err if err else _Color.out
    if not enabled:
        return text
    return "".join(codes) + text + Ansi.RESET


# ── Terminal helpers ──────────────────────────────────────────────────────────

def clear_screen() -> None:
    """Clear the terminal (only when attached to one)."""
    if not sys.stdout.isatty():
        return
    if _Color.out:
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()
    elif sys.platform == "win32":
        os.system("cls")


def print_header() -> None:
    border = styled(Ansi.BOLD, Ansi.BLUE, text="════════════════════")
    title  = styled(Ansi.BOLD, Ansi.BLUE, text="   🎵  JukeMPV  🎵   ")
    print(f"{border}\n{title}\n{border}\n")


def print_ok(message: str) -> None:
    print(styled(Ansi.GREEN, Ansi.BOLD, text="[✓] ") + message)


def print_warning(message: str) -> None:
    prefix = styled(Ansi.YELLOW, Ansi.BOLD, text="[!] ", err=True)
    print(prefix + message, file=sys.stderr)


def print_error(message: str) -> None:
    prefix = styled(Ansi.RED, Ansi.BOLD, text="[error] ", err=True)
    body   = styled(Ansi.RED, text=message, err=True)
    print(prefix + body, file=sys.stderr)


def print_hint(message: str) -> None:
    """Inline validation feedback shown beneath a prompt."""
    print(styled(Ansi.RED, text=f"  {message}"))


def print_section(title: str) -> None:
    heading   = styled(Ansi.BOLD, Ansi.WHITE, text=f"  {title}")
    separator = styled(Ansi.DIM, text="  " + "─" * _RULE_WIDTH)
    print(heading)
    print(separator)


def die(message: str) -> NoReturn:
    """Report a fatal error and exit with status 1."""
    print_error(message)
    sys.exit(1)


def goodbye() -> NoReturn:
    print(styled(Ansi.DIM, text="\nGoodbye!\n"))
    sys.exit(0)


def format_speed(speed: float) -> str:
    """
    Human-readable speed that always matches what mpv receives.

    Presets show as "1.25x"; custom values with more than two decimals keep
    their precision ("1.234x") instead of being silently rounded for display.
    """
    text = f"{speed:.2f}"
    if float(text) != float(f"{speed:g}"):
        text = f"{speed:g}"
    return f"{text}x"


# ── Input helpers ─────────────────────────────────────────────────────────────

def _read_line(prompt: str) -> str:
    """input() wrapper: styled prompt, stripped result, clean exit on EOF/Ctrl-C."""
    try:
        return input(styled(Ansi.BOLD, Ansi.YELLOW, text=prompt)).strip()
    except (EOFError, KeyboardInterrupt):
        goodbye()
    except UnicodeDecodeError:
        # Undecodable bytes from the terminal: treat as invalid input, not a crash.
        return "\ufffd"


def prompt_int(prompt: str, lo: int, hi: int, default: int | None = None) -> int:
    """
    Prompt for an integer in the closed interval [lo, hi].

    If *default* is given, pressing Enter alone returns it.  Loops until the
    input is valid; exits cleanly on EOF / Ctrl-C.
    """
    enter_hint = ", or press Enter for the default" if default is not None else ""
    while True:
        raw = _read_line(prompt)
        if not raw and default is not None:
            return default
        if not _INT_RE.fullmatch(raw):
            shown = f"'{raw}'" if raw else "Empty input"
            print_hint(f"{shown} is not a valid number. Enter {lo}–{hi}{enter_hint}.")
            continue
        value = int(raw)
        if lo <= value <= hi:
            return value
        print_hint(f"Enter a number between {lo} and {hi}{enter_hint}.")


def prompt_speed(prompt: str) -> float | None:
    """
    Prompt for a custom playback speed within mpv's supported range.

    Accepts '.' or ',' as the decimal separator and rejects NaN / infinity
    (which float() happily parses and every range comparison lets through).
    Pressing Enter on its own returns None so the caller can go back to the
    speed menu instead of trapping the user in this prompt.
    """
    while True:
        raw = _read_line(prompt)
        if not raw:
            return None
        try:
            value = float(raw.replace(",", "."))
        except ValueError:
            print_hint(f"'{raw}' is not a valid number. Use a decimal like 1.3 or 0.8.")
            continue
        if not math.isfinite(value) or not (MIN_SPEED <= value <= MAX_SPEED):
            print_hint(f"Speed must be between {MIN_SPEED:g} and {MAX_SPEED:g}.")
            continue
        return value


# ── Config loading ────────────────────────────────────────────────────────────

class ConfigError(Exception):
    """Raised when the playlist config is missing, unreadable, or invalid."""


def resolve_config_path(cli_path: str | None) -> Path:
    """
    Return the config path: the CLI argument if given, otherwise
    playlists.json next to the script (or next to the executable when frozen
    with PyInstaller, where __file__ points into a temporary directory).
    """
    if cli_path:
        return Path(cli_path).expanduser()

    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    return base / CONFIG_FILENAME


def _is_valid_url(url: str) -> bool:
    """True if *url* is an absolute http(s) URL with a real host and no whitespace/control chars."""
    url = url.strip()
    if _UNSAFE_URL_CHARS.search(url):
        return False
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.hostname)
    except ValueError:
        return False


def _parse_youtube_url(raw: str) -> str:
    """argparse type for an absolute YouTube or YouTube Music URL."""
    url = raw.strip()
    if not _is_valid_url(url):
        raise argparse.ArgumentTypeError(
            "expected an absolute http(s) YouTube or YouTube Music URL"
        )
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        raise argparse.ArgumentTypeError(
            "expected an absolute http(s) YouTube or YouTube Music URL"
        ) from None
    if host not in _YOUTUBE_HOSTS:
        raise argparse.ArgumentTypeError(
            "URL host must be youtube.com, youtu.be, or music.youtube.com"
        )
    return url


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """json object_pairs_hook: a repeated key would otherwise silently drop an entry."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError(f"Duplicate playlist name in config: {key!r}")
        result[key] = value
    return result


def load_playlists(path: Path) -> list[tuple[str, str]]:
    """
    Load and validate the JSON playlist config.

    Expected format: a flat JSON object mapping playlist names to URLs.
    Returns (name, url) pairs in file order.  Raises ConfigError with a
    descriptive message on any problem.
    """
    try:
        # utf-8-sig transparently strips the BOM that Windows Notepad adds.
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ConfigError(
            f"Config file not found: {path}\n"
            f"Create it, add entries with add-to-playlist.py, "
            f"or pass a custom path as an argument."
        ) from None
    except PermissionError:
        raise ConfigError(f"Permission denied reading config: {path}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"Config file is not valid UTF-8: {path}") from None
    except OSError as exc:
        raise ConfigError(f"Could not read config file: {exc}") from None

    if not text.strip():
        raise ConfigError(f"Config file is empty: {path}")

    try:
        data = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"JSON parse error in {path}:\n  {exc}") from None
    except RecursionError:
        raise ConfigError(f"Config is nested too deeply: {path}") from None

    if not isinstance(data, dict):
        raise ConfigError(
            f"Invalid format: expected a JSON object, got {type(data).__name__}."
        )
    if not data:
        raise ConfigError(f"No playlists found in {path}.")

    problems: list[str] = []
    playlists: list[tuple[str, str]] = []
    for raw_name, url in data.items():
        # Control characters in a name could inject terminal escape sequences.
        name = _CONTROL_CHARS.sub(" ", raw_name).strip()
        if not name:
            problems.append(f"{raw_name!r}: playlist name is blank")
        elif not isinstance(url, str) or not url.strip():
            problems.append(f"{raw_name!r}: URL must be a non-empty string")
        elif not _is_valid_url(url):
            problems.append(f"{raw_name!r}: not a valid http(s) URL")
        else:
            playlists.append((name, url.strip()))
    if problems:
        raise ConfigError("Invalid playlist entries:\n  " + "\n  ".join(problems))

    return playlists


# ── mpv launcher ──────────────────────────────────────────────────────────────

def find_mpv() -> str:
    """Return the path to mpv, or exit with install instructions (checked *before* the menus)."""
    mpv_path = shutil.which("mpv")
    if mpv_path is None:
        die(
            "mpv not found on PATH. Install it with your package manager:\n"
            "  • Linux:   sudo apt install mpv\n"
            "  • macOS:   brew install mpv\n"
            "  • Windows: https://mpv.io/installation/"
        )
    return mpv_path


def _find_ytdl(mpv_path: str) -> bool:
    """Look for yt-dlp / youtube-dl on PATH or beside the mpv binary."""
    search_dirs = (None, os.path.dirname(mpv_path))
    return any(
        shutil.which(name, path=directory)
        for name in ("yt-dlp", "youtube-dl")
        for directory in search_dirs
    )


def build_mpv_args(url: str, speed: float, *, shuffle: bool, no_video: bool) -> list[str]:
    """Return the mpv argument list (without the executable name)."""
    args = [
        f"--speed={speed:g}",
        f"--ytdl-format={_YTDL_FORMAT}",
        _AUDIO_PITCH_CORRECTION,
    ]
    if shuffle:
        args.append("--shuffle")
    if no_video:
        args.append("--no-video")
    # "--" ends option parsing, so a URL can never be mistaken for a flag.
    args += ["--", url]
    return args


def launch_mpv(
    mpv_path: str,
    url: str,
    speed: float,
    label: str,
    *,
    shuffle: bool = True,
    no_video: bool = False,
) -> NoReturn:
    """
    Hand execution over to mpv.

    POSIX: os.execv replaces this process, so no launcher lingers in memory.
    Windows: execv is emulated by the C runtime (it spawns a new process and
    exits, leaving the console detached from the child), so mpv is run with
    subprocess instead and its exit code is propagated.
    """
    command = [mpv_path, *build_mpv_args(url, speed, shuffle=shuffle, no_video=no_video)]
    on_windows = sys.platform == "win32"

    print(styled(Ansi.GREEN, Ansi.BOLD, text=f"\nLaunching '{label}'…"))
    handoff = "mpv will run in this window" if on_windows else "The launcher will be replaced by mpv"
    print(styled(Ansi.DIM, text=f"({handoff} — press 'q' to quit mpv)\n"))

    # Anything still buffered would be lost when the process image is replaced.
    sys.stdout.flush()
    sys.stderr.flush()

    try:
        if on_windows:
            try:
                returncode = subprocess.run(command, check=False).returncode
            except KeyboardInterrupt:
                returncode = 130
        else:
            os.execv(mpv_path, command)
    except PermissionError:
        die("Permission denied when trying to run mpv. Check file permissions.")
    except OSError as exc:
        die(f"Failed to launch mpv: {exc}")
    sys.exit(returncode)


# ── Interactive menus ─────────────────────────────────────────────────────────

def select_playlist(playlists: list[tuple[str, str]]) -> tuple[str, str]:
    """Display the playlist menu and return (name, url) for the selection."""
    print_section("Your Playlists")
    for i, (name, _url) in enumerate(playlists, start=1):
        idx_label = styled(Ansi.BOLD, Ansi.CYAN, text=f"[{i}]")
        name_text = styled(Ansi.WHITE, text=name)
        print(f"  {idx_label}  {name_text}")

    manual_idx = len(playlists) + 1
    manual_label = styled(Ansi.BOLD, Ansi.YELLOW, text=f"[{manual_idx}]")
    print(f"  {manual_label}  Enter a YouTube / YouTube Music URL")

    exit_label = styled(Ansi.BOLD, Ansi.RED, text="[0]")
    print(f"  {exit_label}  Exit\n")

    choice = prompt_int("  Select a playlist: ", lo=0, hi=manual_idx)
    if choice == 0:
        goodbye()
    if choice == manual_idx:
        return "YouTube link", prompt_youtube_url()

    return playlists[choice - 1]


def prompt_youtube_url() -> str:
    """Prompt until a valid YouTube or YouTube Music URL is entered."""
    while True:
        raw = _read_line("  Enter YouTube / YouTube Music URL: ")
        if not raw:
            print_hint("Enter a YouTube or YouTube Music URL.")
            continue
        try:
            return _parse_youtube_url(raw)
        except argparse.ArgumentTypeError as exc:
            print_hint(str(exc))


def find_playlist(
    playlists: list[tuple[str, str]], name: str
) -> tuple[str, str]:
    """Return the exact-named playlist, or exit with an available-name hint."""
    for playlist_name, url in playlists:
        if playlist_name == name:
            return playlist_name, url

    available = "\n".join(f"  - {playlist_name}" for playlist_name, _url in playlists)
    die(f"Playlist not found: {name!r}\nAvailable playlists:\n{available}")


def select_speed() -> float:
    """Display the speed menu and return the chosen playback speed."""
    custom_idx = len(_PRESET_SPEEDS) + 1

    # 1-based index of the default speed; fall back to the first entry.
    try:
        default_idx = _PRESET_SPEEDS.index(_DEFAULT_SPEED) + 1
    except ValueError:
        default_idx = 1

    while True:
        print()
        print_section("Playback Speed")
        for i, speed in enumerate(_PRESET_SPEEDS, start=1):
            idx_label = styled(Ansi.BOLD, Ansi.CYAN, text=f"[{i}]")
            spd_text  = styled(Ansi.WHITE, text=format_speed(speed))
            default_marker = (
                styled(Ansi.BOLD, Ansi.GREEN, text=" ◀ default (Enter)")
                if speed == _DEFAULT_SPEED else ""
            )
            print(f"  {idx_label}  {spd_text}{default_marker}")

        custom_label = styled(Ansi.BOLD, Ansi.YELLOW, text=f"[{custom_idx}]")
        print(f"  {custom_label}  Custom speed\n")

        choice = prompt_int(
            f"  Select a speed (Enter = {format_speed(_DEFAULT_SPEED)}): ",
            lo=1,
            hi=custom_idx,
            default=default_idx,
        )

        if choice != custom_idx:
            return _PRESET_SPEEDS[choice - 1]

        custom = prompt_speed("  Enter custom speed (e.g. 1.3, Enter to go back): ")
        if custom is not None:
            return custom
        # Blank input: loop back to the speed menu.


# ── Entry point ───────────────────────────────────────────────────────────────

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="jukempv",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "config",
        nargs="?",
        default=None,
        help=f"path to the playlist config (default: {CONFIG_FILENAME} next to this script)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--list",
        action="store_true",
        help="list playlist names and exit",
    )
    mode.add_argument(
        "--playlist",
        metavar="NAME",
        help="launch a named playlist without the playlist menu",
    )
    mode.add_argument(
        "--url",
        type=_parse_youtube_url,
        metavar="URL",
        help="load a YouTube or YouTube Music link directly",
    )
    parser.add_argument(
        "--speed",
        type=_parse_cli_speed,
        metavar="SPEED",
        help=f"playback speed ({MIN_SPEED:g}–{MAX_SPEED:g})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show the mpv command without launching it",
    )
    parser.add_argument("--no-video", action="store_true", help="never open a video window")
    parser.add_argument("--no-shuffle", action="store_true", help="play in original order")
    return parser.parse_args(argv)


def _parse_cli_speed(raw: str) -> float:
    """argparse type for a finite mpv playback speed."""
    try:
        speed = float(raw.replace(",", "."))
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid speed {raw!r}; use a decimal like 1.3"
        ) from None
    if not math.isfinite(speed) or not (MIN_SPEED <= speed <= MAX_SPEED):
        raise argparse.ArgumentTypeError(
            f"speed must be between {MIN_SPEED:g} and {MAX_SPEED:g}"
        )
    return speed


def main(argv: list[str] | None = None) -> NoReturn:
    _init_terminal()
    args = parse_args(argv)

    if args.url is not None:
        playlist_name, url = "YouTube link", args.url
    else:
        try:
            playlists = load_playlists(resolve_config_path(args.config))
        except ConfigError as exc:
            die(str(exc))

        if args.list:
            for playlist_name, _url in playlists:
                print(playlist_name)
            sys.exit(0)

        if args.playlist is not None:
            playlist_name, url = find_playlist(playlists, args.playlist)
        else:
            # Fail fast: don't make the user click through menus before telling
            # them mpv is missing.
            mpv_path = find_mpv()
            clear_screen()
            print_header()

            if not _find_ytdl(mpv_path):
                print_warning(
                    "yt-dlp was not found on PATH or next to mpv; "
                    "YouTube playback may fail. See https://github.com/yt-dlp/yt-dlp\n"
                )

            playlist_name, url = select_playlist(playlists)

    speed = args.speed if args.speed is not None else select_speed()

    print_ok(f"Speed set to {format_speed(speed)}")

    mpv_args = build_mpv_args(
        url,
        speed,
        shuffle=not args.no_shuffle,
        no_video=args.no_video,
    )
    if args.dry_run:
        print(styled(Ansi.DIM, text="\nDry run — command not executed:\n"))
        print(shlex.join(["mpv", *mpv_args]))
        sys.exit(0)

    # Direct modes still validate mpv before the handoff.
    if args.playlist is not None or args.url is not None:
        mpv_path = find_mpv()

    launch_mpv(
        mpv_path,
        url=url,
        speed=speed,
        label=playlist_name,
        shuffle=not args.no_shuffle,
        no_video=args.no_video,
    )


if __name__ == "__main__":
    main()

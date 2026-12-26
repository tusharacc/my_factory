"""A macOS app that opens the factory dashboard, found by Spotlight (Cmd-Space).

``factory app install`` writes ``~/Applications/My Factory.app``: a tiny bundle whose
executable is a shell script running ``factory open`` (start the server if it isn't up, then
open the dashboard in the browser). The app is only a launcher: it exits right away, and the
server it starts keeps running in the background, like one started by ``factory submit``.

Apps opened from Finder or Spotlight get launchd's minimal environment, so the script runs the
command in the user's login shell (``$SHELL -l -i``): the server then sees the same PATH and API
keys as a terminal. The installer's PATH is baked in as a fallback. The script names this
checkout's interpreter, so reinstall after moving the repository.
"""

from __future__ import annotations

import contextlib
import os
import plistlib
import shlex
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import factory
from factory.core.paths import FactoryPaths

APP_NAME = "My Factory"
BUNDLE_ID = "dev.myfactory.app"
EXECUTABLE = "my-factory"
ICON_COLOR = (0x12, 0x7A, 0x8A)  # the dashboard's favicon
LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework"
    "/Support/lsregister"
)


class AppError(Exception):
    pass


def applications_dir() -> Path:
    return Path.home() / "Applications"


def app_path(apps_dir: Path | None = None) -> Path:
    return (apps_dir or applications_dir()) / f"{APP_NAME}.app"


def info_plist() -> dict[str, object]:
    return {
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": APP_NAME,
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleExecutable": EXECUTABLE,
        "CFBundleIconFile": "AppIcon",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": factory.__version__,
        "CFBundleVersion": factory.__version__,
        "LSMinimumSystemVersion": "11.0",
        "LSUIElement": True,  # a launcher: no Dock icon while it runs
        "NSHighResolutionCapable": True,
    }


def launcher_script(paths: FactoryPaths, port: int, shell: str | None = None) -> str:
    """The bundle's executable: ``python -m factory open`` in the user's login shell."""
    q = shlex.quote
    package_root = Path(factory.__file__).resolve().parent.parent
    shell = shell or os.environ.get("SHELL") or "/bin/zsh"
    log = paths.home / "logs" / "app.log"
    argv = [sys.executable, "-m", "factory", "open", "--port", str(port), "--home", str(paths.home)]
    command = " ".join(q(a) for a in argv)
    alert = f'display alert "{APP_NAME} could not start" message "See {log}" as critical'
    path = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    return f"""#!/bin/bash
# {APP_NAME} launcher, written by `factory app install` (reinstall to update it).
export PATH={q(path)}
export PYTHONPATH={q(str(package_root))}
export FACTORY_HOME={q(str(paths.home))}
LOG={q(str(log))}
mkdir -p "$(dirname "$LOG")"
echo "--- $(date '+%Y-%m-%d %H:%M:%S') {APP_NAME} opened" >>"$LOG"
# the login shell gives the server the same PATH and API keys as a terminal
if [ -x {q(shell)} ]; then
  {q(shell)} -l -i -c {q("exec " + command)} </dev/null >>"$LOG" 2>&1
else
  {command} </dev/null >>"$LOG" 2>&1
fi
status=$?
if [ $status -ne 0 ]; then
  /usr/bin/osascript -e {q(alert)} >/dev/null 2>&1
fi
exit $status
"""


# ---------------------------------------------------------------------------- icon


def _png(size: int) -> bytes:
    """A teal disc on a transparent square (the dashboard's favicon), anti-aliased."""
    r, g, b = ICON_COLOR
    c = (size - 1) / 2
    radius = size * 0.42
    rows = []
    for y in range(size):
        row = bytearray(b"\x00")  # filter: none
        for x in range(size):
            d = ((x - c) ** 2 + (y - c) ** 2) ** 0.5
            alpha = max(0.0, min(1.0, radius - d + 0.5))
            row += bytes((r, g, b, round(alpha * 255)))
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)  # 8-bit RGBA
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
        + chunk(b"IEND", b"")
    )


def icns() -> bytes:
    """An .icns holding PNG images (macOS reads PNG payloads for these types)."""
    entries = b""
    for kind, size in ((b"ic07", 128), (b"ic08", 256), (b"ic09", 512)):
        data = _png(size)
        entries += kind + struct.pack(">I", len(data) + 8) + data
    return b"icns" + struct.pack(">I", len(entries) + 8) + entries


# ---------------------------------------------------------------------------- install


def _register(app: Path) -> None:
    """Tell Launch Services and Spotlight about the app now (both would find it later anyway)."""
    for argv in ([LSREGISTER, "-f", str(app)], ["mdimport", str(app)]):
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(argv, capture_output=True, timeout=30, check=False)


def install(paths: FactoryPaths, port: int, apps_dir: Path | None = None) -> Path:
    """Write (or replace) the app bundle. Returns its path."""
    if sys.platform != "darwin" and apps_dir is None:
        raise AppError("the app needs macOS")
    app = app_path(apps_dir)
    contents = app / "Contents"
    try:
        (contents / "MacOS").mkdir(parents=True, exist_ok=True)
        (contents / "Resources").mkdir(parents=True, exist_ok=True)
        (contents / "Info.plist").write_bytes(plistlib.dumps(info_plist()))
        (contents / "PkgInfo").write_text("APPL????")
        exe = contents / "MacOS" / EXECUTABLE
        exe.write_text(launcher_script(paths, port))
        exe.chmod(0o755)
        (contents / "Resources" / "AppIcon.icns").write_bytes(icns())
    except OSError as exc:
        raise AppError(f"can't write {app}: {exc}") from exc
    os.utime(app)  # Finder caches the icon by the bundle's modification time
    _register(app)
    return app


def uninstall(apps_dir: Path | None = None) -> bool:
    """Remove the app. Returns False when it wasn't installed."""
    import shutil

    app = app_path(apps_dir)
    if not app.exists():
        return False
    shutil.rmtree(app)
    return True

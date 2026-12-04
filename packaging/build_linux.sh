#!/usr/bin/env bash
# ==========================================================================
#  The Linux release in one go (CI and local): QEMU, the open renderer, the front-end
#  (PyInstaller), then the AppImage, and a smoke test of the frozen app.
#
#    packaging/build_linux.sh [version]
#
#  version: default <__version__>-local. STAMP_VERSION=1 writes it into the sources first
#  (CI; set_version.py edits frontend/openstacks/__init__.py). Build dirs (a Linux
#  filesystem is much faster than a Windows drive under WSL): QEMU_BUILD (build-linux/),
#  RENDERER_BUILD (deps/ost-renderer-build-linux/), GFX_SRC (deps/gfxstream), VENV
#  (.venv-linux/), WORK_DIR (dist/, build-pyi/, release/: the repo). Tool downloads (pinned, sha256-checked) are cached in DL_DIR
#  (deps/packaging/). Output: release/OpenStacks-<version>-x86_64.AppImage.
#  Needs what qemu/build.sh and renderer/build_gfxstream.sh need, plus Python >= 3.12
#  with venv and a shared libpython (PYTHON, default python3.12), patchelf, file, curl,
#  zsync (zsyncmake: the .zsync for AppImage updaters, see UPDATE_INFO).
#  Not 3.10/3.11: PySide6 6.12's Signal.emit() drops a reference to True on every call,
#  harmless only where True is immortal (3.12+); on 3.10 True ran out and the app
#  aborted ("free(): invalid size", usually at exit).
# ==========================================================================
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
# tr: a CRLF checkout (core.autocrlf on Windows, built from WSL) left "\r" in the name
BASE_VERSION=$(tr -d '\r' < frontend/openstacks/__init__.py | sed -n 's/^__version__ = "\(.*\)"/\1/p')
VERSION="${1:-$BASE_VERSION-local}"
VERSION="${VERSION#v}"
QEMU_BUILD="${QEMU_BUILD:-$ROOT/build-linux}"
RENDERER_BUILD="${RENDERER_BUILD:-$ROOT/deps/ost-renderer-build-linux}"
VENV="${VENV:-$ROOT/.venv-linux}"
PYTHON="${PYTHON:-python3.12}"
WORK="${WORK_DIR:-$ROOT}"          # dist/, build-pyi/, release/ go here
DL="${DL_DIR:-$ROOT/deps/packaging}"
# AppImage update information (AppManager, AppImageUpdate & co. check the latest GitHub
# release); set it empty for none. The .zsync next to the AppImage needs zsyncmake (zsync).
UPDATE_INFO="${UPDATE_INFO-gh-releases-zsync|lasatre|OpenStacks|latest|OpenStacks-*x86_64.AppImage.zsync}"

# pinned packaging tools
APPIMAGETOOL_URL=https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage
APPIMAGETOOL_SHA256=ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0
RUNTIME_URL=https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64
RUNTIME_SHA256=2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d
SEVENZIP_URL=https://github.com/ip7z/7zip/releases/download/26.06/7z2606-linux-x64.tar.xz
SEVENZIP_SHA256=2b539cf067b2ad48e1baa5093dbaa8818b73542d1222a0ffde9dc5f2922ea62e

fetch() {   # url sha256 file
  if [ ! -s "$3" ] || ! echo "$2  $3" | sha256sum -c --status; then
    echo "[package] downloading $1"
    curl -fsSL -A openstacks-build -o "$3.part" "$1"
    mv "$3.part" "$3"
  fi
  echo "$2  $3" | sha256sum -c --status || { echo "$3: sha256 mismatch"; rm -f "$3"; exit 1; }
}

echo "== OpenStacks $VERSION (Linux) =="
[ "${STAMP_VERSION:-0}" = 1 ] && python3 packaging/set_version.py "$VERSION"

BUILD_DIR="$QEMU_BUILD" bash qemu/build.sh
BUILD_DIR="$RENDERER_BUILD" QEMU_BUILD="$QEMU_BUILD" bash renderer/build_gfxstream.sh
for f in qemu-system-x86_64 libost_renderer.so libshadertranslator.so libc++.so; do
  [ -e "$QEMU_BUILD/$f" ] || { echo "$QEMU_BUILD/$f missing"; exit 1; }
done
"$QEMU_BUILD/qemu-system-x86_64" -device help | grep -q bstpgaipc \
  || { echo "QEMU lacks the OpenStacks devices"; exit 1; }
# QEMU's libraries: bundled (assemble.py BUNDLE_LIBS) or on every desktop under this name.
# Anything else is a library the build machine happened to have (see qemu/build.sh).
QEMU_LIBS_OK=" libc.so.6 libm.so.6 libz.so.1 libglib-2.0.so.0 libgobject-2.0.so.0
  libgio-2.0.so.0 libgmodule-2.0.so.0 libpulse.so.0 libpixman-1.so.0 libslirp.so.0 libfdt.so.1 "
for lib in $(readelf -d "$QEMU_BUILD/qemu-system-x86_64" 2>/dev/null | sed -n 's/.*(NEEDED).*\[\(.*\)\]/\1/p'); do
  case "$(echo $QEMU_LIBS_OK | sed 's/^/ /; s/$/ /')" in
    *" $lib "*) ;;
    *) echo "QEMU links $lib: not on the allowlist (disable it in qemu/build.sh or bundle it)"
       exit 1;;
  esac
done

# front-end
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 12))'   || { echo "$PYTHON: Python 3.12+ needed (see the header)"; exit 1; }
# a venv made by another Python (the old 3.10 one) is rebuilt
if [ -x "$VENV/bin/python" ] && [ "$("$VENV/bin/python" -c 'import sys; print(sys.version_info[:2])')"      != "$("$PYTHON" -c 'import sys; print(sys.version_info[:2])')" ]; then
  rm -rf "$VENV"
fi
[ -x "$VENV/bin/python" ] || "$PYTHON" -m venv "$VENV"
"$VENV/bin/python" -m pip install -q --upgrade pip
"$VENV/bin/python" -m pip install -q -r frontend/requirements.txt pyinstaller
"$VENV/bin/python" -m PyInstaller --noconfirm --log-level WARN --distpath "$WORK/dist" \
  --workpath "$WORK/build-pyi" packaging/openstacks.spec
# camera (NOTES 10ad): every library the Qt Multimedia pieces need (the FFmpeg backend plugin,
# Qt6Multimedia, the Python module, and what those pull from the bundle) must be bundled or be
# one an AppImage leaves to the system: the AppImage excludelist (pkg2appimage, below) plus
# libpulse (QEMU needs it too). PySide6 6.12.1's Qt6Multimedia links libva/libva-drm itself:
# they come from the build machine (libva2 libva-drm2) and are bundled; the VA drivers stay
# system-side (hardware decoding only, the camera works without them).
B="$WORK/dist/OpenStacks/_internal"
SYSTEM_OK=" ld-linux.so.2 ld-linux-x86-64.so.2 libanl.so.1 libBrokenLocale.so.1 libcidn.so.1 \
  libc.so.6 libdl.so.2 libm.so.6 libmvec.so.1 libnss_compat.so.2 libnss_dns.so.2 \
  libnss_files.so.2 libnss_hesiod.so.2 libnss_nisplus.so.2 libnss_nis.so.2 libpthread.so.0 \
  libresolv.so.2 librt.so.1 libthread_db.so.1 libutil.so.1 libstdc++.so.6 libGL.so.1 \
  libEGL.so.1 libGLdispatch.so.0 libGLX.so.0 libOpenGL.so.0 libdrm.so.2 libglapi.so.0 \
  libgbm.so.1 libxcb.so.1 libX11.so.6 libX11-xcb.so.1 libwayland-client.so.0 libasound.so.2 \
  libfontconfig.so.1 libfreetype.so.6 libharfbuzz.so.0 libcom_err.so.2 libexpat.so.1 \
  libgcc_s.so.1 libgpg-error.so.0 libICE.so.6 libSM.so.6 libusb-1.0.so.0 libuuid.so.1 \
  libz.so.1 libjack.so.0 libpipewire-0.3.so.0 libxcb-dri3.so.0 libxcb-dri2.so.0 \
  libfribidi.so.0 libgmp.so.10 libpulse.so.0 "
SYSTEM_OK=" $(echo $SYSTEM_OK) "
# ...and they really are left to the system: PyInstaller copies some of them from the build
# machine anyway (libstdc++, libgcc_s, libexpat, libz, libX11...). A copy in _internal shadows
# the desktop's for everything the process loads later, including the GL driver: 0.4.1-dev
# shipped Ubuntu 22.04's libstdc++ (GLIBCXX_3.4.30), Fedora 45's Mesa needs 3.4.32, so
# libGLX_mesa failed to load, GLX had no configs and Qt aborted ("Could not initialize GLX")
# the first time the camera converted a frame (NOTES 10ad). The bundle only targets systems at
# least as new as the build machine (glibc), whose copies of these are at least as new.
for n in $SYSTEM_OK; do
  if [ -e "$B/$n" ]; then echo "unbundling $n (the system's is used)"; rm -f "$B/$n"; fi
done
todo="$B/PySide6/Qt/plugins/multimedia/libffmpegmediaplugin.so $B/PySide6/Qt/lib/libQt6Multimedia.so.6"
todo="$todo $(ls "$B"/PySide6/QtMultimedia*.so 2>/dev/null || true)"
seen=" "
unbundled=""
while [ -n "$(echo $todo)" ]; do
  set -- $todo; f="$1"; shift; todo="$*"
  [ -f "$f" ] || { unbundled="$unbundled $(basename "$f")(not in the bundle)"; continue; }
  for n in $(readelf -d "$f" | sed -n 's/.*(NEEDED).*\[\(.*\)\]/\1/p'); do
    case "$seen" in *" $n "*) continue;; esac
    seen="$seen$n "
    p=$(find "$B" -name "$n" -print -quit)
    if [ -n "$p" ]; then
      todo="$todo $p"
    else
      case "$SYSTEM_OK" in *" $n "*) ;; *) unbundled="$unbundled $n";; esac
    fi
  done
done
[ -z "$unbundled" ] || {
  echo "Qt Multimedia needs libraries that are neither bundled nor left to the system:$unbundled"
  echo "(install them on the build machine so PyInstaller bundles them, see .github/workflows)"
  exit 1; }
missing=$(LD_LIBRARY_PATH="$B:$B/PySide6/Qt/lib" \
  ldd "$B/PySide6/Qt/plugins/multimedia/libffmpegmediaplugin.so" | grep "not found" || true)
[ -z "$missing" ] || { echo "FFmpeg media plugin dependencies missing: $missing"; exit 1; }

mkdir -p "$DL"
fetch "$APPIMAGETOOL_URL" "$APPIMAGETOOL_SHA256" "$DL/appimagetool-x86_64.AppImage"
fetch "$RUNTIME_URL" "$RUNTIME_SHA256" "$DL/runtime-x86_64"
fetch "$SEVENZIP_URL" "$SEVENZIP_SHA256" "$DL/7z-linux-x64.tar.xz"
chmod +x "$DL/appimagetool-x86_64.AppImage"
tar -xJf "$DL/7z-linux-x64.tar.xz" -C "$DL" 7zzs

python3 packaging/assemble.py --version "$VERSION" --qemu "$QEMU_BUILD" \
  --dist "$WORK/dist/OpenStacks" --out "$WORK/release" \
  --sevenzip "$DL/7zzs" --appimagetool "$DL/appimagetool-x86_64.AppImage" \
  --runtime "$DL/runtime-x86_64" --update-info "$UPDATE_INFO"

# smoke test: the frozen front-end in the AppDir, no display, a throwaway data dir
SMOKE_HOME="$(mktemp -d)"
OPENSTACKS_HOME="$SMOKE_HOME" QT_QPA_PLATFORM=offscreen \
  "$WORK/release/OpenStacks.AppDir/OpenStacks/OpenStacks" --smoke "$SMOKE_HOME/smoke.txt" \
  && smoke=0 || smoke=$?
cat "$SMOKE_HOME/smoke.txt" 2>/dev/null || true
rm -rf "$SMOKE_HOME"
[ "$smoke" = 0 ] || { echo "smoke test failed ($smoke)"; exit 1; }
echo
echo "Release: $WORK/release/OpenStacks-$VERSION-x86_64.AppImage"

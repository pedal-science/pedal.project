#!/usr/bin/env bash
# Set up the Pico SDK (2.3.1) and picotool (2.3.1) in PICO_ROOT (default ~/pico).
#
# Intended for Raspberry Pi / Debian / Ubuntu build hosts such as piv, where the ARM
# bare-metal compiler comes from apt (gcc-arm-none-eabi) rather than a Mac bundle.
#
# Usage:
#   firmware/setup-toolchain.sh [--force]
#
# Env overrides:
#   PICO_ROOT         Destination directory (default: $HOME/pico)
#   PICO_SDK_VERSION  Tag of raspberrypi/pico-sdk to install (default: 2.3.1)
#   PICOTOOL_VERSION  Tag of raspberrypi/picotool to build (default: 2.3.1)
set -euo pipefail

FORCE=0
while [[ $# -gt 0 ]]; do
  case $1 in
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "setup-toolchain.sh: unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

PICO_SDK_VERSION="${PICO_SDK_VERSION:-2.3.1}"
PICOTOOL_VERSION="${PICOTOOL_VERSION:-2.3.1}"
PICO_ROOT="${PICO_ROOT:-$HOME/pico}"

if [[ "$(uname -s)" == Linux ]] && command -v apt-get >/dev/null 2>&1; then
  missing=0
  for tool in cmake ninja pkg-config arm-none-eabi-gcc g++ git; do
    if ! command -v "$tool" >/dev/null 2>&1; then
      missing=1
      break
    fi
  done
  if [[ $missing == 0 ]] && [[ ! -f /usr/include/libusb-1.0/libusb.h ]]; then
    missing=1
  fi
  if [[ $missing == 0 ]]; then
    for pkg in libusb-1.0-0-dev libnewlib-arm-none-eabi libstdc++-arm-none-eabi-newlib; do
      if ! dpkg -s "$pkg" >/dev/null 2>&1; then
        missing=1
        break
      fi
    done
  fi
  if [[ $missing == 1 ]]; then
    sudo apt-get update
    sudo apt-get install -y --no-install-recommends \
      cmake ninja-build pkg-config libusb-1.0-0-dev \
      gcc-arm-none-eabi libnewlib-arm-none-eabi libstdc++-arm-none-eabi-newlib \
      git g++
  fi
fi

mkdir -p "$PICO_ROOT"

sdk_dir="$PICO_ROOT/pico-sdk"
if [[ ! -d "$sdk_dir/.git" ]]; then
  git clone --branch "$PICO_SDK_VERSION" --depth 1 \
    https://github.com/raspberrypi/pico-sdk.git "$sdk_dir"
else
  git -C "$sdk_dir" fetch --depth 1 origin \
    "refs/tags/$PICO_SDK_VERSION:refs/tags/$PICO_SDK_VERSION"
fi
git -C "$sdk_dir" checkout --detach "tags/$PICO_SDK_VERSION"
git -C "$sdk_dir" submodule update --init --depth 1

picotool_src="$PICO_ROOT/picotool"
picotool_prefix="$PICO_ROOT/picotool-install"
version_file="$picotool_prefix/.version"

if [[ $FORCE == 1 || ! -x "$picotool_prefix/bin/picotool" \
      || "$(cat "$version_file" 2>/dev/null || true)" != "$PICOTOOL_VERSION" ]]; then
  if [[ ! -d "$picotool_src/.git" ]]; then
    git clone --branch "$PICOTOOL_VERSION" --depth 1 \
      https://github.com/raspberrypi/picotool.git "$picotool_src"
  else
    git -C "$picotool_src" fetch --depth 1 origin \
      "refs/tags/$PICOTOOL_VERSION:refs/tags/$PICOTOOL_VERSION"
  fi
  git -C "$picotool_src" checkout --detach "tags/$PICOTOOL_VERSION"
  rm -rf "$picotool_src/build"
  jobs="$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)"
  cmake -S "$picotool_src" -B "$picotool_src/build" -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DPICO_SDK_PATH="$sdk_dir" -DCMAKE_INSTALL_PREFIX="$picotool_prefix"
  cmake --build "$picotool_src/build" -j"$jobs"
  cmake --install "$picotool_src/build"
  mkdir -p "$picotool_prefix"
  printf '%s\n' "$PICOTOOL_VERSION" > "$version_file"
fi

cat > "$PICO_ROOT/README.txt" <<EOF
This directory is managed by pedal.project/firmware/setup-toolchain.sh.

Pinned contents:
  pico-sdk/          raspberrypi/pico-sdk $PICO_SDK_VERSION
  picotool/          raspberrypi/picotool $PICOTOOL_VERSION
  picotool-install/  installed picotool binary and CMake package

It holds no project source or unique state and can be deleted and recreated at any time.
EOF

echo "setup-toolchain.sh: ready in $PICO_ROOT (pico-sdk=$PICO_SDK_VERSION, picotool=$PICOTOOL_VERSION)"

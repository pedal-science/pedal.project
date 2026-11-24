#!/bin/sh
# Build the Pico firmware for the Pico 2 W. Leaves build/pedal-firmware.uf2.
#
# Pins, for the record (plan Phase 3, step 1):
#   SDK 2.3.1, board pico2_w. On a Raspberry Pi / Linux host, run
#   firmware/setup-toolchain.sh to populate $HOME/pico and install picotool.
#
# FW_ECHO=1 builds step 1's byte echo instead of the protocol firmware, for
# firmware/tools/echo-test.py.
set -e
cd "$(dirname "$0")"

PICO_ROOT="${PICO_ROOT:-$HOME/pico}"
PICO_SDK_PATH="${PICO_SDK_PATH:-$PICO_ROOT/pico-sdk}"
export PICO_SDK_PATH

if [ -n "${PICO_TOOLCHAIN_PATH:-}" ]; then
    export PICO_TOOLCHAIN_PATH
    PATH="$PICO_TOOLCHAIN_PATH/bin:$PATH"
    export PATH
elif [ -x "$PICO_ROOT/arm-gnu-toolchain-15.3.rel1/bin/arm-none-eabi-gcc" ]; then
    PICO_TOOLCHAIN_PATH="$PICO_ROOT/arm-gnu-toolchain-15.3.rel1"
    export PICO_TOOLCHAIN_PATH
    PATH="$PICO_TOOLCHAIN_PATH/bin:$PATH"
    export PATH
fi

if [ ! -f "$PICO_SDK_PATH/external/pico_sdk_import.cmake" ]; then
    echo "build.sh: Pico SDK not found at $PICO_SDK_PATH" >&2
    echo "Run firmware/setup-toolchain.sh (or set PICO_SDK_PATH)." >&2
    exit 1
fi

if ! command -v arm-none-eabi-gcc >/dev/null 2>&1; then
    echo "build.sh: arm-none-eabi-gcc not found in PATH" >&2
    echo "Run firmware/setup-toolchain.sh (or set PICO_TOOLCHAIN_PATH)." >&2
    exit 1
fi

if [ "${FW_ECHO:-0}" = "1" ]; then
    ECHO_OPT=ON
else
    ECHO_OPT=OFF
fi

if [ -f build/CMakeCache.txt ]; then
    cached_sdk=$(sed -n 's/^PICO_SDK_PATH:PATH=//p' build/CMakeCache.txt | head -n 1)
    cached_cc=$(sed -n 's/^CMAKE_C_COMPILER:STRING=//p' build/CMakeCache.txt | head -n 1)
    if { [ -n "$cached_sdk" ] && [ "$cached_sdk" != "$PICO_SDK_PATH" ]; } \
       || { [ -n "$cached_cc" ] && [ ! -x "$cached_cc" ]; }; then
        echo "build.sh: clearing stale CMake cache in build/" >&2
        rm -rf build
    fi
fi

set -- -S . -B build -G Ninja -DPICO_BOARD=pico2_w -DFW_ECHO="$ECHO_OPT"
if [ -d "$PICO_ROOT/picotool-install/lib/cmake/picotool" ]; then
    set -- "$@" -Dpicotool_DIR="$PICO_ROOT/picotool-install/lib/cmake/picotool"
fi
if [ -n "${PEDAL_FW_VERSION:-}" ]; then
    set -- "$@" -DPEDAL_FW_VERSION="$PEDAL_FW_VERSION"
fi

cmake "$@"
cmake --build build
ls -l build/pedal-firmware.uf2

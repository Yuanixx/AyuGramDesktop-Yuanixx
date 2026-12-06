#!/usr/bin/env bash
# Build the libraries that the published centos_env:latest image predates
# (ada, tde2e, tlottie), then run the official build.sh. Runs as root inside
# the container; the repo is mounted at /usr/src/tdesktop.
set -euo pipefail

REPO=/usr/src/tdesktop
NPROC=$(nproc)
export CCACHE_DISABLE=true
WORK=/tmp/extralibs
mkdir -p "$WORK"
cd "$WORK"

echo "=== [1/4] ada v3.2.4 ==="
git clone -b v3.2.4 --depth=1 https://github.com/ada-url/ada.git ada
cmake -S ada -B ada/build -DADA_TESTING=OFF -DADA_TOOLS=OFF -DADA_INCLUDE_URL_PATTERN=OFF
cmake --build ada/build -j"$NPROC"
cmake --install ada/build
rm -rf ada

echo "=== [2/4] tde2e (tdlib E2E subset) ==="
git init tde2e
cd tde2e
git remote add origin https://github.com/tdlib/td.git
git fetch --depth=1 origin 51743dfd01dff6179e2d8f7095729caa4e2222e9
git reset --hard FETCH_HEAD
cmake -B build . -DTD_E2E_ONLY=ON
cmake --build build -j"$NPROC"
cmake --install build
cd "$WORK"
rm -rf tde2e

echo "=== [3/4] tlottie (Rust static lib) ==="
git clone --depth=1 https://github.com/desktop-app/patches.git patches
cd patches
git fetch --depth=1 origin 519aaa084608fa6f9a2bfbd1959d133c44d94227
git reset --hard FETCH_HEAD
cd "$WORK"
export RUSTUP_HOME="$WORK/rustup" CARGO_HOME="$WORK/cargo"
wget -q -O rustup-init.sh https://sh.rustup.rs
sh rustup-init.sh -y --no-modify-path --profile minimal --default-toolchain 1.96.1
rm rustup-init.sh
export RUSTUP_TOOLCHAIN=1.96.1
export PATH="$CARGO_HOME/bin:$PATH"
git init tlottie
cd tlottie
git remote add origin https://github.com/dkaraush/tlottie.git
git fetch --depth=1 origin 31f1b542f88e7b4be9a01e749920d857535fc715
git reset --hard FETCH_HEAD
git apply "$WORK/patches/tlottie.patch"
cargo rustc --lib --release --locked \
    --features c-api --crate-type staticlib \
    --target x86_64-unknown-linux-gnu \
    -- --print native-static-libs
mkdir -p /usr/local/lib /usr/local/include/tlottie
objcopy --strip-debug target/x86_64-unknown-linux-gnu/release/libtlottie.a /usr/local/lib/libtlottie.a
cp include/tlottie.h /usr/local/include/tlottie/tlottie.h
cd "$WORK"
rm -rf tlottie rustup cargo patches

echo "=== [4/6] pipewire 0.3.62 (also missing from image) ==="
git clone -b 0.3.62 --depth=1 https://github.com/PipeWire/pipewire.git pipewire
cd pipewire
meson build --buildtype=plain -Dtests=disabled -Dexamples=disabled -Dspa-plugins=disabled -Dsession-managers=
meson compile -C build
meson install -C build
cd "$WORK"
rm -rf pipewire

echo "=== [5/6] tg_owt / webrtc at AyuGram's pin (image version mismatches tgcalls) ==="
git init tg_owt
cd tg_owt
git remote add origin https://github.com/desktop-app/tg_owt.git
git fetch --depth=1 origin 5c5c71258777d0196dbb3a09cc37d2f56ead28ab
git reset --hard FETCH_HEAD
git submodule update --init --recursive --depth=1
cmake -B build . -DTG_OWT_DLOPEN_PIPEWIRE=ON
cmake --build build -j"$NPROC"
cmake --install build
cd "$WORK"
rm -rf tg_owt

echo "=== [6/6] configure + build app ==="
cd "$REPO"
exec bash Telegram/build/docker/centos_env/build.sh "$@"
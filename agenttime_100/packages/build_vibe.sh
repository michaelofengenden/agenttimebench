#!/bin/bash
# Build Mistral Vibe for the task containers: the PyPI packages with a Python of their own, put together on Alpine, so
# one package serves glibc and musl images alike (it brings its own C library). Needs Linux and Docker; writes
# vibe-VERSION-linux-x64.tar.gz into the packages folder, never over a file that is there, and prints its sha256 for
# the model file. Nothing is taken away from Vibe: left out are only Python's own extras (pip, IDLE, Tk, headers).
#   bash packages/build_vibe.sh BUILD_FOLDER [PACKAGES_FOLDER]
# vibe-requirements.txt pins every package by hash: mistral-vibe 3.2.9, mistralai-vibe-harness 0.1.53 and the 95
# others, all as ready-made musl wheels. The package has to be unpacked at /opt/vibe: its
# Python names its C library, and its start files name their Python, by that path.
set -euo pipefail
V=3.2.9 P=cpython-3.13.18+20261215-x86_64-unknown-linux-musl-install_only_stripped.tar.gz A=${2:-${AGENTTIME_PACKAGES:-$HOME/.agenttime/packages}}
mkdir -p "$A"
B=$(mkdir -p "$1" && cd "$1" && pwd); LOCK=$(cd "$(dirname "$0")" && pwd)/vibe-requirements.txt; cd "$B"
out=$A/vibe-$V-linux-x64.tar.gz
[ ! -e "$out" ] || { echo "$out is there already; build under another name" >&2; exit 1; }
curl -fsSL -o python-musl.tar.gz "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/${P/+/%2B}"
echo "f093e613b828749f8c2bfc7eee4196a0bb1f45604f505d98a48ebe1d4d536f1d  python-musl.tar.gz" | sha256sum -c
rm -rf x; mkdir -p x/vibe
tar -xzf python-musl.tar.gz -C x/vibe --strip-components=1
# The compiled files are marked "never check the source": the archive below resets every date, and a Python that finds
# its compiled files out of date in root's folder would compile everything again at each start.
docker run --rm --cpus 4 -v "$B/x/vibe:/opt/vibe" -v "$LOCK:/lock.txt:ro" alpine:3.20 sh -c '
  set -e; export HOME=/tmp/h; mkdir -p $HOME; cd /opt/vibe
  bin/python3.13 -m pip install -q --no-cache-dir --no-compile --root-user-action ignore --require-hashes --only-binary :all: -r /lock.txt
  bin/python3.13 -m pip uninstall -q -y --root-user-action ignore pip
  rm -rf include share lib/tcl* lib/libtcl* lib/tk* lib/thread* lib/itcl* lib/pkgconfig lib/libpython3*
  cd lib/python3.13; rm -rf idlelib tkinter turtledemo ensurepip lib2to3 config-3.13-* lib-dynload/_tkinter*
  cd ../../bin; for f in *; do case $f in python|python3|python3.13|vibe|vibe-acp|vibe-app-server) ;; *) rm -f $f;; esac; done
  cd ..; find . -name __pycache__ -type d -prune -exec rm -rf {} +
  bin/python3.13 -m compileall -q -j 4 --invalidation-mode unchecked-hash lib/python3.13 || true
  apk add -q patchelf; cp -L /lib/ld-musl-x86_64.so.1 lib/
  patchelf --set-interpreter /opt/vibe/lib/ld-musl-x86_64.so.1 bin/python3.13
  chmod 755 lib/ld-musl-x86_64.so.1; bin/vibe --version'
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime=@0 -C x -cf - vibe | gzip -n -6 > "$out.part"
chmod 444 "$out.part"; mv -n "$out.part" "$out"; sha256sum "$out"

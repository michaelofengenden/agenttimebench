#!/bin/bash
# Build DeepSeek Harness for the task containers: the npm package with its own Node, once for glibc and once for musl
# (Alpine). Needs Linux and Docker; writes dsh-VERSION-linux-x64.tar.gz and the same name with -musl into the packages
# folder, and prints their sha256 for the model file. It takes nothing away from the harness: left out are only Node's
# headers and npm, source maps and type files.
#   bash packages/build_dsh.sh BUILD_FOLDER [PACKAGES_FOLDER]
# dsh-package-lock.json pins every npm package.
set -euo pipefail
N=v24.24.0 D=0.3.0-rc.2 A=${2:-${AGENTTIME_PACKAGES:-$HOME/.agenttime/packages}}
mkdir -p "$A"
B=$(mkdir -p "$1" && cd "$1" && pwd); LOCK=$(cd "$(dirname "$0")" && pwd)/dsh-package-lock.json; cd "$B"
curl -fsSL -o node-glibc.tar.gz https://nodejs.org/dist/$N/node-$N-linux-x64.tar.gz
echo "dde10a3a9dc4b3a942ecd0aef322dd9ed3ad869eebe7988cfba8101efd6ea937  node-glibc.tar.gz" | sha256sum -c
curl -fsSL -o node-musl.tar.gz https://unofficial-builds.nodejs.org/download/release/$N/node-$N-linux-x64-musl.tar.gz
echo "88493a09f6c2e5c1d9606b96a8920c09645cef911c90c3a09ef37c9613d3d3f0  node-musl.tar.gz" | sha256sum -c
for L in glibc musl; do
  rm -rf $L; mkdir -p $L/dsh/node $L/dsh/app
  tar -xzf node-$L.tar.gz -C $L/dsh/node --strip-components=1
  printf '{"name":"agenttime-dsh","private":true,"version":"1.0.0","dependencies":{"@deepseek-ai/dsh":"%s"}}\n' $D > $L/dsh/app/package.json
  cp "$LOCK" $L/dsh/app/package-lock.json
done
IN='export PATH=/opt/x/dsh/node/bin:$PATH HOME=/tmp/h; mkdir -p $HOME; npm ci --no-audit --no-fund'
docker run --rm -v "$B/glibc:/opt/x" -w /opt/x/dsh/app buildpack-deps:bullseye bash -c "$IN"
docker run --rm -v "$B/musl:/opt/x" -w /opt/x/dsh/app alpine:3.20 sh -c "apk add -q libgcc libstdc++; $IN --ignore-scripts"
# The musl Node brings its own C library and two C++ libraries, so an Alpine image needs none of them.
docker run --rm -v "$B/musl/dsh/node:/n" alpine:3.20 sh -c '
  apk add -q patchelf libgcc libstdc++
  cp -L /lib/ld-musl-x86_64.so.1 /usr/lib/libstdc++.so.6 /usr/lib/libgcc_s.so.1 /n/lib/
  patchelf --set-rpath "\$ORIGIN/../lib" /n/bin/node
  patchelf --set-interpreter /opt/dsh/node/lib/ld-musl-x86_64.so.1 /n/bin/node
  chmod 755 /n/bin/node /n/lib/*.so*'
for L in glibc musl; do
  rm -rf $L/dsh/node/{include,share,lib/node_modules,bin/npm,bin/npx,bin/corepack}
  find $L/dsh/app -type f \( -name "*.map" -o -name "*.d.ts" -o -name "*.d.mts" -o -name "*.d.cts" \) -delete
  out=$A/dsh-$D-linux-x64.tar.gz; [ $L = musl ] && out=$out-musl
  tar --sort=name --owner=0 --group=0 --numeric-owner --mtime=@0 -C $L -cf - dsh | gzip -n -6 > "$out.part"
  chmod 444 "$out.part"; mv -f "$out.part" "$out"; sha256sum "$out"
done

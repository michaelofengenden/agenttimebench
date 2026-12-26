#!/bin/bash
# Build MiniMax Code for the task containers: the npm package with its own Node, built on Alpine, so one package serves
# glibc and musl images alike (its Node brings its own C library and C++ libraries). Needs Linux and Docker;
# writes mcode-VERSION-linux-x64.tar.gz into the packages folder, never over a file that is there, and prints its
# sha256 for the model file. It takes nothing away from the package: left out are only Node's headers and npm, source
# maps and type files.
#   bash packages/build_mcode.sh BUILD_FOLDER [PACKAGES_FOLDER]
# mcode-package-lock.json pins every npm package, @minimax-ai/code 0.8.8's sha512 too.
set -euo pipefail
N=v24.24.0 V=0.8.8 A=${2:-${AGENTTIME_PACKAGES:-$HOME/.agenttime/packages}}
mkdir -p "$A"
B=$(mkdir -p "$1" && cd "$1" && pwd); LOCK=$(cd "$(dirname "$0")" && pwd)/mcode-package-lock.json; cd "$B"
out=$A/mcode-$V-linux-x64.tar.gz
[ ! -e "$out" ] || { echo "$out is there already; build under another name" >&2; exit 1; }
curl -fsSL -o node-musl.tar.gz https://unofficial-builds.nodejs.org/download/release/$N/node-$N-linux-x64-musl.tar.gz
echo "88493a09f6c2e5c1d9606b96a8920c09645cef911c90c3a09ef37c9613d3d3f0  node-musl.tar.gz" | sha256sum -c
rm -rf x; mkdir -p x/mcode/node x/mcode/app
tar -xzf node-musl.tar.gz -C x/mcode/node --strip-components=1
printf '{"name":"agenttime-mcode","private":true,"version":"1.0.0","dependencies":{"@minimax-ai/code":"%s"}}\n' $V > x/mcode/app/package.json
cp "$LOCK" x/mcode/app/package-lock.json
# The install steps run: better-sqlite3 fetches its musl build, and MiniMax Code checks its native parts.
docker run --rm --cpus 4 -v "$B/x:/opt/x" -w /opt/x/mcode/app alpine:3.20 sh -c '
  apk add -q libgcc libstdc++ && export PATH=/opt/x/mcode/node/bin:$PATH HOME=/tmp/h && mkdir -p $HOME
  npm ci --no-audit --no-fund && node -e "new (require(\"better-sqlite3\"))(\":memory:\").prepare(\"select 1\").get()"'
docker run --rm --cpus 4 -v "$B/x/mcode/node:/n" alpine:3.20 sh -c '
  apk add -q patchelf libgcc libstdc++
  cp -L /lib/ld-musl-x86_64.so.1 /usr/lib/libstdc++.so.6 /usr/lib/libgcc_s.so.1 /n/lib/
  patchelf --set-rpath "\$ORIGIN/../lib" /n/bin/node
  patchelf --set-interpreter /opt/mcode/node/lib/ld-musl-x86_64.so.1 /n/bin/node
  chmod 755 /n/bin/node /n/lib/*.so*'
rm -rf x/mcode/node/{include,share,lib/node_modules,bin/npm,bin/npx,bin/corepack}
find x/mcode/app -type f \( -name "*.map" -o -name "*.d.ts" -o -name "*.d.mts" -o -name "*.d.cts" \) -delete
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime=@0 -C x -cf - mcode | gzip -n -6 > "$out.part"
chmod 444 "$out.part"; mv -n "$out.part" "$out"; sha256sum "$out"

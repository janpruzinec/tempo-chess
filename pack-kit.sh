#!/usr/bin/env bash
# Build dist/tempo-kit.zip (generic, any Chess.com user) from the current sources.
set -euo pipefail; cd "$(dirname "$0")"
T=$(mktemp -d)/tempo
mkdir -p "$T"
cp analyze.py build.py themes.py template.html kit/setup.sh kit/run.sh kit/CLAUDE.md kit/PROMPT.txt kit/README.md "$T/"
rsync -a --exclude 'avatars' --exclude 'easter' --exclude 'landing' static/ "$T/static/"
(cd "$(dirname "$T")" && zip -qr tempo-kit.zip tempo -x '*.DS_Store')
mv -f "$(dirname "$T")/tempo-kit.zip" dist/tempo-kit.zip
echo "dist/tempo-kit.zip $(du -h dist/tempo-kit.zip | cut -f1)"

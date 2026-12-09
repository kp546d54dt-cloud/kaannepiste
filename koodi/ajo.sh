#!/bin/bash
# Yöajo: laskenta + julkaisu yksityiseen GitHub-repoon, josta MacBook hakee A4:n aamulla.
set -euo pipefail
J=/mnt/project-files/kaannepiste
R=/home/user/kaannepiste
cd /tmp
timeout 600 python3 -I "$J/koodi/kaannepiste.py"
if ! git -C "$R" rev-parse HEAD >/dev/null 2>&1; then
  (cd /home/user && git clone --depth 1 https://github.com/kp546d54dt-cloud/kaannepiste "$R")
fi
git -C "$R" pull -q --ff-only || true
mkdir -p "$R/tulokset" "$R/data" "$R/koodi" "$R/mac"
cp "$J"/tulokset/* "$R/tulokset/"
cp "$J/data/historia.csv" "$R/data/"
cp "$J"/koodi/*.py "$J"/koodi/*.json "$J"/koodi/*.sh "$R/koodi/"
cp "$J"/mac/* "$R/mac/"
cp "$J/LUEMINUT.md" "$R/README.md"
cd "$R"
git add -A
if ! git diff --cached --quiet; then
  git -c user.name="Käännepiste" -c user.email="noreply@anthropic.com" commit -qm "Ajo $(date -u +%Y-%m-%d)"
  git -c push.negotiate=true push -q origin main
fi
echo "Julkaistu repoon: $(git rev-parse --short HEAD)"

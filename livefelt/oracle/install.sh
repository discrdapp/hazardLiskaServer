#!/usr/bin/env bash
# Ubuntu 24.04 ARM64. Run from a checked-out revision of hazardLiskaServer.
set -euo pipefail
cd "$(dirname "$0")/.."
dest=/opt/hazard-vision
test "$(uname -m)" = aarch64
test "$(id -u)" = 0
apt-get update -q
apt-get install -y --no-install-recommends python3-venv curl ca-certificates libgomp1
install -d "$dest/services/vision" "$dest/packages/shared-types"
install -m 644 services/vision/{__init__,class_map,detector}.py "$dest/services/vision/"
install -m 644 packages/shared-types/cards.json "$dest/packages/shared-types/"
install -m 644 oracle/worker.py "$dest/"
python3 -m venv "$dest/venv"
"$dest/venv/bin/pip" install --only-binary=:all: -r oracle/requirements.txt
curl -fsSL --retry 3 https://huggingface.co/sroot/lgd-cards-gen3/resolve/b2e9e89cc0138a70fc3ac5661922f99b4e3ae135/model.onnx -o "$dest/model.tmp"
echo "8b767cdfed2c8e954a9134013ac3d2f2c53be048768d559675be01277a8a8fd1  $dest/model.tmp" | sha256sum -c -
mv "$dest/model.tmp" "$dest/model.onnx"
if ! test -s /etc/hazard-vision.env; then
  (umask 077; python3 -c 'import secrets;print("VISION_WORKER_KEY="+secrets.token_hex(32))' > /etc/hazard-vision.env)
fi
install -m 644 oracle/hazard-vision.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable hazard-vision
systemctl restart hazard-vision

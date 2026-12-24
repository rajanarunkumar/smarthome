#!/bin/sh
# Install hubcam on an AWS DeepLens so the hub can use it as a motion camera.
#   scripts/install-deeplens.sh aws_cam@10.0.0.x
# Needs SSH turned on for the DeepLens (see the README). Asks for the device password; sudo asks again on the device.
# Prints the token to paste into the hub (Settings → Camera); it isn't saved anywhere on this Mac.
set -eu
target="${1:?usage: scripts/install-deeplens.sh aws_cam@<DeepLens address>}"
here="$(cd "$(dirname "$0")/.." && pwd)"
token="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
echo "Copying hubcam to $target ..."
ssh "$target" 'mkdir -p ~/hubcam && chmod 700 ~/hubcam'
scp -q "$here/deeplens/hubcam.py" "$here/deeplens/hubcam.service" "$target:hubcam/"
ssh "$target" "umask 077; if [ -f ~/hubcam/config.json ]; then echo 'Keeping the existing token.'; else printf '{\"token\": \"%s\", \"port\": 8085}\n' '$token' > ~/hubcam/config.json; echo NEW; fi" > /tmp/hubcam.$$ 2>&1
cat /tmp/hubcam.$$ | grep -v NEW || true
new=$(grep -c NEW /tmp/hubcam.$$ || true); rm -f /tmp/hubcam.$$
echo "Installing the service (sudo on the DeepLens) ..."
ssh -t "$target" 'python3 -c "import cv2, numpy" && sudo cp ~/hubcam/hubcam.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now hubcam && sudo systemctl restart hubcam && sleep 3 && systemctl --no-pager --lines=5 status hubcam'
host="${target#*@}"
echo
echo "Done. In the hub: Settings → Camera → address  http://$host:8085"
if [ "$new" -gt 0 ]; then
  echo "and this token (shown once; to see it again: ssh $target cat hubcam/config.json):"
  echo "  $token"
fi

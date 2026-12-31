#!/bin/sh
# Remove Popcorn Pi (keeps ~/.config/popcorn-pi and ~/.cache/popcorn-pi; delete those by hand if wanted).
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
"$HOME/bin/popcorn-pi" --quit >/dev/null 2>&1 || true
systemctl --user disable --now popcorn-remote.service 2>/dev/null
rm -f "$HOME/.config/systemd/user/popcorn-remote.service"
systemctl --user daemon-reload
sudo systemctl disable --now popcorn-watch.service 2>/dev/null
sudo rm -f /etc/systemd/system/popcorn-watch.service
sudo rm -rf /usr/local/lib/popcorn-pi
sudo systemctl daemon-reload
rm -f "$HOME/.config/autostart/popcorn-pi.desktop" "$HOME/.local/share/applications/popcorn-pi.desktop" \
      "$HOME/Desktop/popcorn-pi.desktop" "$HOME/bin/popcorn-pi"
if crontab -l 2>/dev/null | grep -q "popcorn-pi/youtube_upload.py"; then
  crontab -l | grep -v "popcorn-pi/youtube_upload.py" | crontab -
fi
rm -rf "$HOME/popcorn-pi"
echo "Popcorn Pi removed. The TV remote no longer controls VLC; reinstall rpi-scripts' cec_vlc_remote if you want that back."

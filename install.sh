#!/bin/sh
# Install or update Popcorn Pi for the current user (run on the Pi as pi, from this folder).
set -e
SRC=$(cd "$(dirname "$0")" && pwd)
DEST="$HOME/popcorn-pi"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

echo "== packages"
sudo apt-get install -y -q python3-gi gir1.2-gtk-3.0 python3-evdev v4l-utils vlc ffmpeg \
     gir1.2-gtklayershell-0.1 python3-googleapi python3-google-auth-oauthlib >/dev/null

echo "== files"
mkdir -p "$DEST" "$HOME/bin" "$HOME/.config/systemd/user" "$HOME/.config/autostart" \
         "$HOME/.local/share/applications" "$HOME/.config/popcorn-pi"
install -m 755 "$SRC/popcorn_pi.py" "$SRC/popcorn_remote.py" \
        "$SRC/popcorn_banner.py" "$SRC/youtube_upload.py" "$DEST/"
ln -sf "$DEST/popcorn_pi.py" "$HOME/bin/popcorn-pi"
[ -f "$HOME/.config/popcorn-pi/config.ini" ] || install -m 644 "$SRC/config.ini.example" "$HOME/.config/popcorn-pi/config.ini"
sed "s|@HOME@|$HOME|g" "$SRC/popcorn-pi.desktop" > "$HOME/.local/share/applications/popcorn-pi.desktop"
sed "s|@HOME@|$HOME|g" "$SRC/popcorn-pi.desktop" > "$HOME/.config/autostart/popcorn-pi.desktop"
if [ -d "$HOME/Desktop" ]; then
  sed "s|@HOME@|$HOME|g" "$SRC/popcorn-pi.desktop" > "$HOME/Desktop/popcorn-pi.desktop"
  chmod 755 "$HOME/Desktop/popcorn-pi.desktop"
fi

echo "== remote service (user)"
# replaces the older stand-alone cec-vlc-remote service
if [ -f "$HOME/.config/systemd/user/cec-vlc-remote.service" ]; then
  systemctl --user disable --now cec-vlc-remote.service 2>/dev/null || true
  rm -f "$HOME/.config/systemd/user/cec-vlc-remote.service"
fi
install -m 644 "$SRC/popcorn-remote.service" "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable popcorn-remote.service >/dev/null 2>&1
systemctl --user restart popcorn-remote.service

echo "== YouTube uploads (daily, carries on after the quota runs out)"
if ! crontab -l 2>/dev/null | grep -q "popcorn-pi/youtube_upload.py"; then
  { crontab -l 2>/dev/null || true
    echo '0 6 * * * /usr/bin/python3 -I $HOME/popcorn-pi/youtube_upload.py --worker >> $HOME/youtube_worker.log 2>&1'
  } | crontab -
fi

echo "== watcher service (system)"
sudo install -d -m 755 /usr/local/lib/popcorn-pi
sudo install -m 755 "$SRC/popcorn_watch.py" /usr/local/lib/popcorn-pi/
sed "s|@USER@|$(id -un)|g" "$SRC/popcorn-watch.service" | sudo tee /etc/systemd/system/popcorn-watch.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable popcorn-watch.service >/dev/null 2>&1
sudo systemctl restart popcorn-watch.service

echo "== restart the menu (if it's running)"
"$HOME/bin/popcorn-pi" --quit >/dev/null 2>&1 || true
if [ -n "$WAYLAND_DISPLAY" ] || [ -S "$XDG_RUNTIME_DIR/wayland-0" ]; then
  WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}" setsid "$HOME/bin/popcorn-pi" >/dev/null 2>&1 < /dev/null &
fi
echo "Popcorn Pi installed. Settings: ~/.config/popcorn-pi/config.ini"

#!/usr/bin/env bash
# Install the Cornerstone desktop tools for this user, then say what was
# installed, what was skipped, and what this PC is missing.
#
# Usage: ./install.sh [options]
#   --dry-run       show what would happen and change nothing
#   --plugins       also install or update the Cornerstone Omarchy plugins
#   --configure     also tailor ~/.config/omarchy/shell.json to this PC (implies --plugins)
#   --all-systemd   copy every user service, even the ones this PC does not need
#   -h, --help      show this help
#
# Safe to run again. Existing service files are kept, never overwritten.
# It writes only under ~/.local, ~/.config and the browser native-messaging
# folders of browsers that are installed. It never runs sudo.
# Packages this needs are listed in the README; run `cornerstone-device --check`
# to see what is missing on this PC.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
DRY_RUN=0
DO_PLUGINS=0
DO_CONFIGURE=0
ALL_SYSTEMD=0

usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; }

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --plugins) DO_PLUGINS=1 ;;
    --configure) DO_PLUGINS=1; DO_CONFIGURE=1 ;;
    --all-systemd) ALL_SYSTEMD=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "install.sh: unknown option: $arg (try --help)" >&2; exit 2 ;;
  esac
done

command -v python3 >/dev/null || { echo "install.sh: python3 is required" >&2; exit 1; }

INSTALLED=()
SKIPPED=()
say() { printf '%s\n' "$*"; }
note_installed() { INSTALLED+=("$1"); }
note_skipped() { SKIPPED+=("$1"); }

# Create or refresh a symlink we own. Never replaces a real file or folder.
link() {
  local src="$1" dst="$2"
  if [[ -e $dst && ! -L $dst ]]; then
    note_skipped "$dst (a real file is there; left alone)"
    return 0
  fi
  if (( DRY_RUN )); then say "  would link $dst -> $src"; return 0; fi
  mkdir -p "$(dirname "$dst")"
  ln -sfn "$src" "$dst"
}

# Copy a user service into place, unless you already have a copy.
copy_unit() {
  local name="$1"
  local src="$here/systemd/$name"
  local dst="$HOME/.config/systemd/user/$name"
  if [[ -e $dst ]]; then
    note_skipped "systemd/$name (you already have a copy; kept)"
    return 0
  fi
  if (( DRY_RUN )); then say "  would copy systemd/$name"; return 0; fi
  mkdir -p "$(dirname "$dst")"
  cp "$src" "$dst"
  note_installed "service: $name"
}

# Facts about this PC that decide which services make sense.
profile_json="$("$here/bin/cornerstone-device" 2>/dev/null || echo '{}')"
read -r HAS_DISCRETE_GPU HAS_DICTATION_SERVER HAS_TAILSCALE < <(
  printf '%s' "$profile_json" | python3 -c '
import json, os, shutil, sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
gpu = int(bool(d.get("gpu", {}).get("hasDiscreteVram")))
dictation = int(os.path.isfile(os.path.join(os.path.expanduser("~"),
    ".local/share/cornerstone/dictation/app/stt_server.py")))
tail = int(shutil.which("tailscale") is not None)
print(gpu, dictation, tail)
' 2>/dev/null || echo "0 0 0"
)

say "Cornerstone desktop install"
(( DRY_RUN )) && say "(dry run: nothing will be changed)"
say ""

# 1. Commands on your PATH.
say "Commands (~/.local/bin):"
if (( ! DRY_RUN )); then mkdir -p "$HOME/.local/bin"; fi
count=0
for f in "$here"/bin/*; do
  [[ -f $f ]] || continue
  name="$(basename "$f")"
  if (( ! DRY_RUN )); then chmod +x "$f"; fi
  link "$f" "$HOME/.local/bin/$name"
  count=$((count + 1))
done
if (( ! DRY_RUN )); then
  link "$HOME/.local/bin/omarchy-dictation-cornerstone" "$HOME/.local/bin/cornerstone"
fi
note_installed "$count commands linked into ~/.local/bin"
say "  linked $count commands"

# 2. Shared folders the tools expect.
say "Shared folders:"
link "$here" "$HOME/.local/share/cornerstone-desktop"
link "$here/muse-agent" "$HOME/.local/share/muse-agent"
link "$here/jarvis/jarvisd.py" "$HOME/.local/share/cornerstone-jarvis/jarvisd.py"
link "$here/jarvis/jarvis_pc.py" "$HOME/.local/share/cornerstone-jarvis/jarvis_pc.py"
note_installed "shared folders linked under ~/.local/share"

# 3. Muse usage meter: register the native host for each browser that is installed.
say "Muse usage meter (browser native messaging):"
ext_id_file="$here/muse-agent/ext-id.txt"
if [[ ! -f $ext_id_file ]]; then
  note_skipped "Muse usage meter (muse-agent/ext-id.txt is missing)"
  say "  skipped: muse-agent/ext-id.txt is missing"
else
  ext_id="$(tr -d '[:space:]' < "$ext_id_file")"
  registered=0
  for pair in \
    "$HOME/.config/google-chrome:$HOME/.config/google-chrome/NativeMessagingHosts" \
    "$HOME/.config/chromium:$HOME/.config/chromium/NativeMessagingHosts" \
    "$HOME/.config/BraveSoftware/Brave-Browser:$HOME/.config/BraveSoftware/Brave-Browser/NativeMessagingHosts" \
    "$HOME/.config/vivaldi:$HOME/.config/vivaldi/NativeMessagingHosts" \
    "$HOME/.config/microsoft-edge:$HOME/.config/microsoft-edge/NativeMessagingHosts"; do
    browser_dir="${pair%%:*}"
    host_dir="${pair#*:}"
    [[ -d $browser_dir ]] || continue
    if (( DRY_RUN )); then
      if [[ -f "$host_dir/com.kushbeaverttv.muse_usage.json" ]] && grep -q 'usage-host.py' "$host_dir/com.kushbeaverttv.muse_usage.json"; then
        say "  would replace the old host manifest com.kushbeaverttv.muse_usage.json"
      fi
      say "  would register the host in $host_dir"
      registered=$((registered + 1))
      continue
    fi
    mkdir -p "$host_dir"
    chmod +x "$here/muse-agent/usage-host.py"
    # Older installs registered the host as com.kushbeaverttv.muse_usage. Remove
    # that manifest only when it points at this tool's helper.
    old_manifest="$host_dir/com.kushbeaverttv.muse_usage.json"
    if [[ -f $old_manifest ]] && grep -q 'usage-host.py' "$old_manifest"; then
      if (( DRY_RUN )); then say "  would remove old host manifest $old_manifest"; else rm -f "$old_manifest"; fi
      note_installed "replaced the old Muse host name (com.kushbeaverttv.muse_usage)"
    fi
    python3 - "$host_dir/cornerstone_muse.json" "$HOME/.local/share/muse-agent/usage-host.py" "$ext_id" <<'EOF_PY'
import json, sys
path, host, ext_id = sys.argv[1:4]
manifest = {
    "name": "cornerstone_muse",
    "description": "Saves Muse quota numbers for the Omarchy bar",
    "path": host,
    "type": "stdio",
    "allowed_origins": [f"chrome-extension://{ext_id}/"],
}
with open(path, "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, indent=2)
    fh.write("\n")
EOF_PY
    registered=$((registered + 1))
  done
  if (( registered > 0 )); then
    note_installed "Muse native messaging host for $registered browser(s)"
    say "  registered for $registered browser(s)"
  else
    note_skipped "Muse native messaging (no browser profile folder yet; open Chrome, Chromium or Brave once, then re-run)"
    say "  no browser profile folder yet; open the browser once, then run ./install.sh again"
  fi
fi

# 4. User services, only the ones this PC can use.
say "User services (~/.config/systemd/user):"
if (( ALL_SYSTEMD )); then
  for u in "$here"/systemd/*; do
    [[ -f $u ]] && copy_unit "$(basename "$u")"
  done
else
  copy_unit cornerstone-jarvis.service
  if (( HAS_DISCRETE_GPU )); then
    copy_unit cornerstone-gpu-watch.service
    copy_unit cornerstone-gpu-watch.timer
    (( HAS_DICTATION_SERVER )) && copy_unit cornerstone-stt-gpu.service
    (( HAS_DICTATION_SERVER )) && copy_unit cornerstone-stt-qwen.service
  else
    note_skipped "GPU watch and GPU speech servers (no discrete GPU found)"
  fi
  if (( HAS_DICTATION_SERVER )); then
    copy_unit cornerstone-stt.service
  else
    note_skipped "cornerstone-stt.service (no dictation server in ~/.local/share/cornerstone/dictation)"
  fi
  if (( HAS_TAILSCALE )); then
    copy_unit cornerstone-android-bridge.service
  else
    note_skipped "cornerstone-android-bridge.service (Tailscale is not installed)"
  fi
fi
if (( ! DRY_RUN )); then
  systemctl --user daemon-reload 2>/dev/null || true
fi

# 5. Optional: Omarchy plugins.
if (( DO_PLUGINS )); then
  say "Omarchy plugins:"
  if (( DRY_RUN )); then
    "$here/bin/cornerstone-sync" --dry-run
  else
    sync_args=()
    (( DO_CONFIGURE )) && sync_args+=(--configure)
    "$here/bin/cornerstone-sync" "${sync_args[@]}"
    note_installed "Omarchy plugins (see the cornerstone-sync output above)"
  fi
else
  note_skipped "Omarchy plugins (run ./install.sh --plugins to add them)"
fi

# 6. Report.
say ""
say "Installed:"
if (( ${#INSTALLED[@]} )); then printf '  - %s\n' "${INSTALLED[@]}"; else say "  - nothing new"; fi
say "Skipped:"
if (( ${#SKIPPED[@]} )); then printf '  - %s\n' "${SKIPPED[@]}"; else say "  - nothing"; fi
say ""
say "This PC:"
"$here/bin/cornerstone-device" --check 2>/dev/null | sed -n '/^What works/,$p' || say "  (could not check this PC)"
case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) say ""; say "Note: ~/.local/bin is not on your PATH yet. Add it to your shell profile." ;;
esac
(( DRY_RUN )) && say "" && say "Dry run finished. Run ./install.sh to apply."
exit 0

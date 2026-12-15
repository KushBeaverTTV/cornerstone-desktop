#!/usr/bin/env python3
"""Cornerstone Jarvis PC Master module: live PC vitals, persistent user memory,
desktop context builder, instant local fast-path command router, multi-step PC
rituals, audio sink switching, Hyprland window/workspace control, safe
confirmation gate, and screenshot / clipboard capture helpers.
"""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
import uuid

HOME = os.path.expanduser("~")
PLUGINS_DIR = os.path.join(HOME, ".config", "omarchy", "plugins")
CONF_DIR = os.path.join(HOME, ".config", "omarchy", "cornerstone-jarvis")
MEMORY_PATH = os.path.join(CONF_DIR, "memory.json")
GPU_SCRIPT = os.path.join(PLUGINS_DIR, "cornerstone.gpu", "bin", "gpu-vram.py")
RIG_SCRIPT = os.path.join(PLUGINS_DIR, "cornerstone.rig", "bin", "rig-state.py")
ELGATO_RESET = os.path.join(HOME, "Work", "reset-elgato-usb.sh")
ASOUND_CARDS = "/proc/asound/cards"
STORAGE_MOUNT = "/mnt/storage"
MAX_MEMORIES = 30


def wave3_present() -> bool:
    """True when this PC has an Elgato Wave:3 sound card (read from ALSA)."""
    try:
        with open(ASOUND_CARDS, encoding="utf-8", errors="replace") as fh:
            return "wave:3" in fh.read().lower()
    except OSError:
        return False


def storage_present() -> bool:
    """True when this PC has the optional /mnt/storage drive set up."""
    return os.path.isdir(STORAGE_MOUNT)

SINK_ALIASES = {
    "headphones": ("headset", "headphone", "corsair", "hs80", "bluez"),
    "headset": ("headset", "headphone", "corsair", "hs80", "bluez"),
    "corsair": ("corsair", "hs80", "headset"),
    "speakers": ("analog", "starship", "matisse", "speaker", "line"),
    "speaker": ("analog", "starship", "matisse", "speaker", "line"),
    "desktop": ("analog", "starship", "matisse", "speaker"),
    "monitor": ("hdmi", "displayport", "navi"),
    "hdmi": ("hdmi", "displayport", "navi"),
    "controller": ("dualsense", "sony", "ps5"),
    "ps5": ("dualsense", "sony", "ps5"),
}


def _desktop_env() -> dict:
    """Ensure OMARCHY_PATH and Wayland/Hyprland vars are set for desktop helpers."""
    env = dict(os.environ)
    env.setdefault("OMARCHY_PATH", "/usr/share/omarchy")
    if not env.get("HYPRLAND_INSTANCE_SIGNATURE") or not env.get("WAYLAND_DISPLAY"):
        try:
            out = subprocess.check_output(
                ["systemctl", "--user", "show-environment"],
                text=True, stderr=subprocess.DEVNULL, timeout=1.0,
            )
            for ln in out.splitlines():
                if "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                if k in ("HYPRLAND_INSTANCE_SIGNATURE", "WAYLAND_DISPLAY", "OMARCHY_PATH", "DISPLAY") and not env.get(k):
                    env[k] = v
        except Exception:
            pass
    return env


def _run_text(argv: list, timeout: float = 2.0) -> tuple:
    """Run a quick local command and return (rc, stdout, stderr)."""
    try:
        r = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_desktop_env(),
        )
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return -1, "", str(e)


def _run_json(argv: list, timeout: float = 2.0) -> dict:
    rc, out, _ = _run_text(argv, timeout=timeout)
    if rc != 0 or not out:
        return {}
    try:
        data = json.loads(out)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _run_json_list(argv: list, timeout: float = 1.5) -> list:
    rc, out, _ = _run_text(argv, timeout=timeout)
    if rc != 0 or not out:
        return []
    try:
        data = json.loads(out)
        return data if isinstance(data, list) else []
    except Exception:
        return []


# ── Persistent Jarvis Memory ────────────────────────────────────────────────

def load_memory(path: str = MEMORY_PATH) -> list:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            return []
    except Exception:
        return []
    out = []
    for item in data[-MAX_MEMORIES:]:
        if isinstance(item, str) and item.strip():
            out.append(item.strip()[:220])
        elif isinstance(item, dict) and str(item.get("text") or "").strip():
            out.append(str(item["text"]).strip()[:220])
    return out


def save_memory(items: list, path: str = MEMORY_PATH) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    clean = [str(x).strip()[:220] for x in items if str(x).strip()][-MAX_MEMORIES:]
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(clean, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def add_memory(note: str, path: str = MEMORY_PATH) -> tuple:
    clean = re.sub(r"\s+", " ", str(note or "")).strip()[:220]
    if not clean:
        return False, "Nothing to remember."
    items = load_memory(path)
    if any(x.lower() == clean.lower() for x in items):
        return True, f"Already remembered: {clean}"
    items.append(clean)
    save_memory(items, path)
    return True, f"Remembered (#{len(items)}): {clean}"


def remove_memory(selector: str, path: str = MEMORY_PATH) -> tuple:
    sel = str(selector or "").strip()
    items = load_memory(path)
    if not items:
        return False, "Memory is already empty."
    if sel.lower() in ("all", "clear"):
        save_memory([], path)
        return True, "Cleared all saved memories."
    if sel.lstrip("#").isdigit():
        idx = int(sel.lstrip("#")) - 1
        if 0 <= idx < len(items):
            removed = items.pop(idx)
            save_memory(items, path)
            return True, f"Forgot: {removed}"
        return False, f"No memory #{idx + 1} (you have {len(items)})."
    low = sel.lower()
    kept = [x for x in items if low not in x.lower()]
    if len(kept) == len(items):
        return False, f"No memory matching '{sel}'."
    save_memory(kept, path)
    return True, f"Forgot {len(items) - len(kept)} matching memory item(s)."


def format_memory_context(path: str = MEMORY_PATH) -> str:
    items = load_memory(path)
    if not items:
        return ""
    lines = [f"- {m}" for m in items[:15]]
    return "[User Memory]\n" + "\n".join(lines) + "\n\n"


# ── Live Vitals & Desktop State ─────────────────────────────────────────────

def _get_audio_summary() -> dict:
    if not shutil.which("wpctl"):
        return {"volumePct": None, "muted": False}
    rc, out, _ = _run_text(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], timeout=1.5)
    if rc != 0 or not out:
        return {"volumePct": None, "muted": False}
    m = re.search(r"Volume:\s*([0-9.]+)", out)
    vol = int(round(float(m.group(1)) * 100)) if m else None
    muted = "[MUTED]" in out
    return {"volumePct": vol, "muted": muted}


def list_audio_sinks() -> list:
    if not shutil.which("pactl"):
        return []
    rc, out, _ = _run_text(["pactl", "list", "sinks"], timeout=2.0)
    if rc != 0 or not out:
        return []
    sinks = []
    for blk in out.split("Sink #")[1:]:
        m_name = re.search(r"^\s*Name:\s*(.+)$", blk, re.M)
        m_desc = re.search(r"^\s*Description:\s*(.+)$", blk, re.M)
        if m_name:
            name = m_name.group(1).strip()
            desc = (m_desc.group(1).strip() if m_desc else name)
            sinks.append({"name": name, "description": desc})
    return sinks


def switch_audio_output(query: str) -> tuple:
    q = str(query or "").strip().lower()
    sinks = list_audio_sinks()
    if not sinks:
        return False, "No audio outputs found."
    if not q or q in ("list", "?"):
        names = ", ".join(s["description"].split(" Analog")[0].split(" Digital")[0] for s in sinks)
        return True, f"Available audio outputs: {names}."
    tokens = SINK_ALIASES.get(q, (q,))
    match = None
    for s in sinks:
        hay = f"{s['name']} {s['description']}".lower()
        if any(tok in hay for tok in tokens):
            match = s
            break
    if not match:
        names = ", ".join(s["description"].split(" Analog")[0] for s in sinks)
        return False, f"No audio output matching '{query}'. Available: {names}."
    rc, _, err = _run_text(["pactl", "set-default-sink", match["name"]], timeout=2.0)
    if rc != 0:
        return False, f"Couldn't switch audio output: {err}"
    short_desc = match["description"].split(" Analog")[0].split(" Digital")[0]
    return True, f"Switched audio output to {short_desc}."


def summon_app(query: str) -> tuple:
    """Focus an open Hyprland window matching query (class or title)."""
    q = str(query or "").strip()
    if not q:
        return False, "Tell me which app to summon."
    if not shutil.which("hyprctl"):
        return False, "hyprctl not available."
    clients = _run_json_list(["hyprctl", "clients", "-j"], timeout=1.5)
    ql = q.lower()
    ranked = []
    for c in clients:
        cls = str(c.get("class") or c.get("initialClass") or "")
        title = str(c.get("title") or "")
        hay = f"{cls} {title}".lower()
        if ql in hay:
            score = 0 if cls.lower() == ql else (1 if ql in cls.lower() else 2)
            ranked.append((score, int(c.get("focusHistoryID") or 999), c))
    if not ranked:
        return False, f"No open window matching '{q}'."
    ranked.sort(key=lambda x: (x[0], x[1]))
    win = ranked[0][2]
    addr = str(win.get("address") or "")
    ws = (win.get("workspace") or {}).get("id")
    if ws is not None:
        _run_text(["hyprctl", "dispatch", "workspace", str(ws)], timeout=1.5)
    if addr:
        _run_text(["hyprctl", "dispatch", "focuswindow", f"address:{addr}"], timeout=1.5)
    label = win.get("class") or win.get("title") or q
    return True, f"Focused {label}."


def switch_workspace(ws_str: str) -> tuple:
    ws = str(ws_str or "").strip()
    if not ws.isdigit():
        return False, f"Invalid workspace '{ws}'."
    rc, _, err = _run_text(["hyprctl", "dispatch", "workspace", ws], timeout=1.5)
    if rc != 0:
        return False, f"Couldn't switch workspace: {err}"
    return True, f"Switched to workspace {ws}."


def find_user_pid(query: str) -> tuple:
    """Find a user-owned PID matching process name for safe taskman-end."""
    q = str(query or "").strip().lower()
    if not q:
        return None, ""
    uid = os.getuid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pdir = os.path.join("/proc", entry)
        try:
            if os.stat(pdir).st_uid != uid:
                continue
            with open(os.path.join(pdir, "comm"), "r", encoding="utf-8", errors="ignore") as f:
                comm = f.read().strip()
            if q in comm.lower():
                return int(entry), comm
        except Exception:
            continue
    return None, ""


def _get_active_window() -> dict:
    if not shutil.which("hyprctl"):
        return {}
    data = _run_json(["hyprctl", "activewindow", "-j"], timeout=1.2)
    if not data:
        return {}
    ws = data.get("workspace") or {}
    return {
        "class": str(data.get("class") or data.get("initialClass") or "").strip(),
        "title": str(data.get("title") or "").strip()[:120],
        "workspace": str(ws.get("name") or ws.get("id") or "").strip(),
    }


def _get_failed_services() -> list:
    if not shutil.which("systemctl"):
        return []
    rc, out, _ = _run_text(
        ["systemctl", "--user", "list-units", "--state=failed", "--plain", "--no-legend", "--no-pager"],
        timeout=1.5,
    )
    if rc != 0 or not out:
        return []
    failed = []
    for line in out.splitlines():
        parts = line.split()
        if parts:
            failed.append(parts[0].removesuffix(".service"))
    return failed[:8]


def _get_stt_status() -> bool:
    if not shutil.which("systemctl"):
        return True
    for unit in ("cornerstone-stt-qwen.service", "cornerstone-stt-gpu.service"):
        rc, out, _ = _run_text(["systemctl", "--user", "is-active", unit], timeout=1.0)
        if rc == 0 and out == "active":
            return True
    return False


INBOX_PATH = os.path.join(HOME, ".local", "state", "omarchy", "dynamic-island", "inbox.json")


def get_recent_messages(inbox_path: str = INBOX_PATH) -> list:
    """Read recent unread Google Messages notifications from Dynamic Island inbox."""
    try:
        with open(inbox_path, "r", encoding="utf-8") as f:
            rows = json.load(f)
    except Exception:
        return []
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        app = str(r.get("app") or "").lower()
        entry = str(r.get("desktopEntry") or "").lower()
        summary = str(r.get("summary") or "")
        body = str(r.get("body") or "")
        hay = f"{app} {entry} {summary}".lower()
        if "messages.google" in hay or "google messages" in hay or (app in ("chrome", "google-chrome", "chromium") and "messages" in hay):
            out.append({
                "sender": summary.strip() or "Text message",
                "body": body.strip(),
                "time": r.get("time") or 0,
            })
    return out[:10]


def format_recent_messages_reply(inbox_path: str = INBOX_PATH) -> str:
    msgs = get_recent_messages(inbox_path)
    if not msgs:
        return "No unread Google Messages in your inbox. Say `/messages` to open Google Messages."
    lines = [f"You have {len(msgs)} recent text(s) in Google Messages:"]
    for m in msgs[:5]:
        body = m["body"][:140] + ("…" if len(m["body"]) > 140 else "")
        lines.append(f"- **{m['sender']}**: {body}")
    return "\n".join(lines)


def _get_recent_crash(since: str = "10 minutes ago") -> dict:
    if not shutil.which("coredumpctl"):
        return {}
    rc, out, _ = _run_text(
        ["coredumpctl", "list", "--since", since, "--no-legend", "--no-pager"],
        timeout=1.5,
    )
    if rc != 0 or not out:
        return {}
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return {}
    last = lines[-1]
    parts = last.split()
    exe = ""
    sig = ""
    pid = ""
    for tok in parts:
        if tok.startswith("/"):
            exe = os.path.basename(tok)
        elif tok.startswith("SIG"):
            sig = tok
    if len(parts) >= 5 and parts[4].isdigit():
        pid = parts[4]
    if not exe:
        exe = parts[-1] if parts else "unknown"
    return {
        "exe": exe,
        "signal": sig,
        "pid": pid,
        "summary": f"{exe} ({sig})" if sig else exe,
        "raw": last[:180],
    }


def collect_vitals(include_crash: bool = True) -> dict:
    """Gather a lightweight live snapshot of PC health & desktop state."""
    gpu = _run_json([GPU_SCRIPT, "--brief"], timeout=1.8) if os.path.isfile(GPU_SCRIPT) else {}
    rig = _run_json([RIG_SCRIPT], timeout=1.8) if os.path.isfile(RIG_SCRIPT) else {}
    audio = _get_audio_summary()
    win = _get_active_window()
    failed = _get_failed_services()
    stt_ok = _get_stt_status()
    crash = _get_recent_crash() if include_crash else {}
    recent_msgs = get_recent_messages()

    used_mb = float(gpu.get("usedMb") or 0.0)
    total_mb = float(gpu.get("totalMb") or 0.0)
    vram_pct = int(round((used_mb / total_mb) * 100)) if total_mb > 0 else 0
    temp_c = float(gpu.get("tempC") or 0.0)
    busy_pct = int(gpu.get("busyPct") or 0)

    warnings = []
    if rig and wave3_present() and not rig.get("wave3Alsa", True) and rig.get("wave3Usb", False):
        warnings.append("Wave:3 USB needs reset")
    if rig and storage_present() and not rig.get("storageMounted", True):
        warnings.append("/mnt/storage unmounted")
    if failed:
        warnings.append(f"Failed: {', '.join(failed[:3])}")
    if crash:
        warnings.append(f"Crash: {crash.get('summary')}")
    if vram_pct >= 90:
        warnings.append(f"VRAM {vram_pct}%")

    return {
        "updatedAt": time.time(),
        "gpu": {
            "usedGb": round(used_mb / 1024.0, 1),
            "totalGb": round(total_mb / 1024.0, 1),
            "vramPct": vram_pct,
            "busyPct": busy_pct,
            "tempC": round(temp_c, 0),
            "qwenActive": bool(gpu.get("qwenActive")),
            "whisperActive": bool(gpu.get("whisperActive")),
        },
        "rig": {
            "lanMouse": bool(rig.get("lanMouse")),
            "sunshine": bool(rig.get("sunshine")),
            "storageMounted": bool(rig.get("storageMounted", True)),
            "onedrive": bool(rig.get("onedrive", True)),
            "wave3Alsa": bool(rig.get("wave3Alsa", True)),
            "wave3Usb": bool(rig.get("wave3Usb", True)),
        },
        "audio": audio,
        "window": win,
        "sttOk": stt_ok,
        "failedServices": failed,
        "recentCrash": crash,
        "unreadMessages": len(recent_msgs),
        "latestMessage": recent_msgs[0] if recent_msgs else None,
        "warnings": warnings,
    }


def build_pc_context(vitals: dict, attachments: dict = None) -> str:
    """Format a compact ~80-150 token desktop state block for agy prompts."""
    lines = []
    win = (vitals or {}).get("window") or {}
    if win.get("class") or win.get("title"):
        ws = f" [ws {win['workspace']}]" if win.get("workspace") else ""
        lines.append(f"Focused window: {win.get('class', '?')} — {win.get('title', '')}{ws}")

    gpu = (vitals or {}).get("gpu") or {}
    if gpu.get("totalGb"):
        lines.append(
            f"GPU: {gpu['usedGb']}/{gpu['totalGb']} GB VRAM ({gpu['vramPct']}%), "
            f"{gpu['busyPct']}% load, {int(gpu['tempC'])}°C"
        )

    audio = (vitals or {}).get("audio") or {}
    if audio.get("volumePct") is not None:
        m = " (muted)" if audio.get("muted") else ""
        lines.append(f"Audio: {audio['volumePct']}%{m}")

    warnings = (vitals or {}).get("warnings") or []
    if warnings:
        lines.append("Active alerts: " + "; ".join(warnings))
    unread_msgs = int((vitals or {}).get("unreadMessages") or 0)
    if unread_msgs > 0:
        latest = (vitals or {}).get("latestMessage") or {}
        who = latest.get("sender") or "someone"
        lines.append(f"Unread Google Messages: {unread_msgs} (latest from {who})")

    att = attachments or {}
    if att.get("screenshotPath") and os.path.isfile(att["screenshotPath"]):
        lines.append(
            f"Attached screenshot: {att['screenshotPath']} "
            "(inspect this image with read_file if relevant to the user's question)"
        )
    for mf in (att.get("mediaFiles") or []):
        p = str(mf.get("path") or "")
        k = str(mf.get("kind") or "file")
        if p and os.path.isfile(p):
            lines.append(
                f"Attached {k}: {p} "
                f"(inspect this {k} natively with read_file if relevant)"
            )
    if att.get("clipboard"):
        clip = str(att["clipboard"])[:2400]
        lines.append(f"Attached clipboard text:\n```\n{clip}\n```")

    if not lines:
        return ""
    return "[Live PC Context]\n" + "\n".join(lines) + "\n\n"


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".avif", ".tiff"}
PDF_EXTS = {".pdf"}
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".opus", ".aac", ".wma"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".flv"}
MIME_IMAGE_EXTS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}


def classify_media_file(path: str) -> str:
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in PDF_EXTS:
        return "pdf"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in VIDEO_EXTS:
        return "video"
    return "file"


def make_media_entry(path: str, label: str = "") -> tuple:
    """Validate and describe any local file (image, pdf, audio, video, text/code)."""
    raw = str(path or "").strip()
    if raw.startswith("file://"):
        raw = urllib.parse.unquote(urllib.parse.urlparse(raw).path)
    p = os.path.expanduser(raw)
    if not os.path.isfile(p):
        return None, f"File not found: {raw}"
    kind = classify_media_file(p)
    name = label or os.path.basename(p) or p
    return {"kind": kind, "path": os.path.abspath(p), "label": name[:48]}, ""


def capture_screenshot(state_dir: str) -> tuple:
    """Capture the current display to a PNG inside state_dir using grim."""
    if not shutil.which("grim"):
        return "", "grim is not installed"
    out_path = os.path.join(state_dir, "context-screen.png")
    argv = ["grim"]
    if shutil.which("hyprctl"):
        mons = _run_json_list(["hyprctl", "monitors", "-j"], timeout=1.2)
        focused = next((m.get("name") for m in mons if m.get("focused")), "")
        if focused:
            argv += ["-o", focused]
    argv.append(out_path)
    rc, _, err = _run_text(argv, timeout=4.0)
    if rc != 0 or not os.path.isfile(out_path):
        return "", err or "Screenshot capture failed"
    return out_path, ""


def capture_clipboard(state_dir: str, text_limit: int = 3500) -> tuple:
    """Smart multi-media clipboard reader: handles images, copied files (PDF/audio/video/image/code), and text."""
    if not shutil.which("wl-paste"):
        return None, "wl-paste is not installed"
    rc_t, types_out, _ = _run_text(["wl-paste", "--list-types"], timeout=1.5)
    types = [t.strip().lower() for t in types_out.splitlines() if t.strip()] if rc_t == 0 else []

    # 1. Copied local file URIs (from Folio / file manager: PDFs, videos, audio, images, code)
    if "text/uri-list" in types:
        rc_u, uri_out, _ = _run_text(["wl-paste", "--no-newline", "--type", "text/uri-list"], timeout=2.0)
        if rc_u == 0 and uri_out:
            entries = []
            for ln in uri_out.splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                ent, _ = make_media_entry(ln)
                if ent:
                    entries.append(ent)
            if entries:
                return {"type": "files", "files": entries[:4]}, ""

    # 2. Copied bitmap image (screenshot, browser copy-image, Pinta, etc.)
    for mime, ext in MIME_IMAGE_EXTS.items():
        if mime in types:
            out_path = os.path.join(state_dir, f"context-clip{ext}")
            try:
                r = subprocess.run(
                    ["wl-paste", "--type", mime],
                    capture_output=True, timeout=3.0, env=_desktop_env(),
                )
                if r.returncode == 0 and r.stdout:
                    with open(out_path, "wb") as f:
                        f.write(r.stdout)
                    return {
                        "type": "files",
                        "files": [{"kind": "image", "path": out_path, "label": f"Clipboard image ({ext.lstrip('.').upper()})"}],
                    }, ""
            except Exception:
                pass

    # 3. Text clipboard (also auto-detects if the copied string is a direct file path!)
    txt, err = read_clipboard(limit=text_limit)
    if err:
        return None, err
    if "\n" not in txt and (txt.startswith("/") or txt.startswith("~/") or txt.startswith("file://")):
        ent, _ = make_media_entry(txt)
        if ent:
            return {"type": "files", "files": [ent]}, ""
    return {"type": "text", "text": txt}, ""


def read_clipboard(limit: int = 3500) -> tuple:
    """Read current Wayland text clipboard via wl-paste."""
    if not shutil.which("wl-paste"):
        return "", "wl-paste is not installed"
    rc, out, err = _run_text(["wl-paste", "--no-newline", "--type", "text"], timeout=2.0)
    if rc != 0 or not out:
        return "", err or "Clipboard is empty"
    if len(out) > limit:
        out = out[:limit] + "…"
    return out, ""


def media_control(action: str) -> tuple:
    """Control any active MPRIS media player (Spotify, Chrome/YouTube, VLC, mpv, etc.)."""
    act = str(action or "toggle").strip().lower()
    ipc_map = {"toggle": "mediaToggle", "play": "mediaToggle", "pause": "mediaToggle", "next": "mediaNext", "prev": "mediaPrev"}
    ipc_fn = ipc_map.get(act)
    if ipc_fn and shutil.which("omarchy-shell"):
        rc, out, _ = _run_text(["omarchy-shell", "dynamic-island", ipc_fn], timeout=2.0)
        if rc == 0 and out == "ok":
            labels = {"toggle": "Toggled playback.", "play": "Resumed playback.", "pause": "Paused playback.", "next": "Skipped to next track.", "prev": "Went to previous track."}
            return True, labels.get(act, "Updated media playback.")
    # D-Bus MPRIS fallback if island has no active player
    if shutil.which("busctl"):
        rc, out, _ = _run_text(["busctl", "--user", "list", "--no-legend"], timeout=1.5)
        players = [ln.split()[0] for ln in out.splitlines() if "org.mpris.MediaPlayer2." in ln] if rc == 0 else []
        if players:
            method_map = {"toggle": "PlayPause", "play": "Play", "pause": "Pause", "next": "Next", "prev": "Previous"}
            method = method_map.get(act, "PlayPause")
            rc2, _, err2 = _run_text(
                ["busctl", "--user", "call", players[0], "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player", method],
                timeout=2.0,
            )
            if rc2 == 0:
                return True, f"Sent {method} to {players[0].split('MediaPlayer2.', 1)[-1]}."
            return False, f"Media control failed: {err2}"
    return False, "No active media player found."


# ── Actions & Multi-Step PC Rituals ─────────────────────────────────────────

def _make_action(
    action_id: str,
    label: str,
    detail: str,
    argv: list = None,
    reply: str = "Done.",
    destructive: bool = False,
    handler=None,
) -> dict:
    return {
        "id": action_id or f"act-{uuid.uuid4().hex[:8]}",
        "label": label,
        "detail": detail,
        "argv": argv or [],
        "reply": reply,
        "destructive": destructive,
        "handler": handler,
    }


def _ritual_gaming() -> tuple:
    _run_text(["omarchy-shell", "cornerstone-gpu", "freeVram"], timeout=5.0)
    v = collect_vitals(include_crash=False)
    gpu = v.get("gpu") or {}
    free_gb = round(max(0.0, float(gpu.get("totalGb") or 0) - float(gpu.get("usedGb") or 0)), 1)
    audio = v.get("audio") or {}
    issues = []
    if wave3_present() and not (v.get("rig") or {}).get("wave3Alsa", True):
        issues.append("Wave:3 missing")
    if audio.get("muted"):
        issues.append("audio is muted")
    tail = f" Heads up: {', '.join(issues)}." if issues else " Audio and rig look ready."
    return True, f"Gaming Prep done — reclaimed local AI VRAM. {free_gb} GB VRAM free ({int(gpu.get('tempC') or 0)}°C).{tail}"


def _ritual_stream() -> tuple:
    v = collect_vitals(include_crash=True)
    rig = v.get("rig") or {}
    gpu = v.get("gpu") or {}
    rc_clips, out_clips, _ = _run_text(["systemctl", "--user", "is-active", "cornerstone-clips.service"], timeout=1.5)
    clips_ok = (rc_clips == 0 and out_clips == "active")
    checks = []
    if wave3_present():
        checks.append(f"Wave:3 {'OK' if rig.get('wave3Alsa', True) else 'NEEDS RESET'}")
    if storage_present():
        checks.append(f"Storage {'OK' if rig.get('storageMounted', True) else 'UNMOUNTED'}")
    checks.append(f"Replay Buffer {'ON' if clips_ok else 'OFF'}")
    checks.append(f"GPU {gpu.get('usedGb', 0)}/{gpu.get('totalGb', 0)}G ({int(gpu.get('tempC') or 0)}°C)")
    warns = v.get("warnings") or []
    if warns:
        return True, "Stream Prep check — " + ", ".join(checks) + ". Alerts: " + "; ".join(warns) + "."
    return True, "Stream Prep green — " + ", ".join(checks) + ". All systems go."


def _ritual_focus() -> tuple:
    _run_text(["omarchy-shell", "dynamic-island", "timer", "25m", "Focus"], timeout=2.0)
    d_state = _run_json(["discord-ctl", "state"], timeout=1.5)
    extra = ""
    if d_state.get("open", 0) > 0 and not d_state.get("muted", False):
        _run_text(["discord-ctl", "mute"], timeout=1.5)
        extra = " Muted Discord."
    return True, f"Focus Mode started — 25 minute timer running on the island.{extra}"


def _ritual_recover() -> tuple:
    _run_text(
        ["systemctl", "--user", "restart", "pipewire.service", "pipewire-pulse.service", "wireplumber.service"],
        timeout=10.0,
    )
    time.sleep(0.5)
    v = collect_vitals(include_crash=False)
    failed = v.get("failedServices") or []
    wave_ok = (v.get("rig") or {}).get("wave3Alsa", True)
    parts = ["Restarted PipeWire audio stack."]
    if wave3_present():
        parts.append("Wave:3 is online." if wave_ok else "Wave:3 still missing from ALSA — run /fix-wave3.")
    if failed:
        parts.append(f"Failed units: {', '.join(failed[:4])}.")
    return True, " ".join(parts)


def execute_action(action: dict) -> tuple:
    """Execute a fast-path action dict and return (ok, human_reply)."""
    handler = action.get("handler")
    if callable(handler):
        try:
            return handler()
        except Exception as e:
            return False, f"Action failed: {e}"
    argv = action.get("argv") or []
    if not argv:
        return True, action.get("reply") or "Done."
    rc, out, err = _run_text(argv, timeout=15.0)
    if rc != 0:
        detail = err or out or f"exited {rc}"
        return False, f"Failed to {action.get('label', 'run action').lower()}: {detail}"
    reply = action.get("reply") or "Done."
    if "{out}" in reply:
        reply = reply.replace("{out}", out or "ok")
    return True, reply


def resolve_quick_action(name: str, vitals: dict = None) -> dict:
    """Map a 1-click PC Control Deck action id to an executable action or agent prompt."""
    key = str(name or "").strip().lower()
    if key == "gaming":
        return {
            "kind": "action",
            "action": _make_action(
                "gaming", "Gaming Prep", "Reclaims AI VRAM and checks audio/GPU readiness",
                handler=_ritual_gaming,
            ),
        }
    if key == "stream":
        return {
            "kind": "action",
            "action": _make_action(
                "stream", "Stream Prep", "Verifies Wave:3, storage, replay buffer, and GPU",
                handler=_ritual_stream,
            ),
        }
    if key == "focus":
        return {
            "kind": "action",
            "action": _make_action(
                "focus", "Focus Mode (25m)", "Starts a 25m focus timer and mutes Discord if open",
                handler=_ritual_focus,
            ),
        }
    if key == "recover":
        return {
            "kind": "action",
            "action": _make_action(
                "recover", "Rig Recovery", "Restarts PipeWire audio and checks Wave:3 & failed units",
                destructive=True, handler=_ritual_recover,
            ),
        }
    if key == "gamemode":
        return {
            "kind": "action",
            "action": _make_action(
                "gamemode", "Toggle Game Mode", "Switches local AI VRAM services for gaming",
                ["omarchy-shell", "cornerstone-gpu", "gameModeToggle"],
                "Game Mode is now {out}.",
            ),
        }
    if key == "reclaim":
        return {
            "kind": "action",
            "action": _make_action(
                "reclaim", "Reclaim AI VRAM", "Stops local STT GPU services to free VRAM",
                ["omarchy-shell", "cornerstone-gpu", "freeVram"],
                "Reclaimed local AI VRAM.",
            ),
        }
    if key == "clip":
        return {
            "kind": "action",
            "action": _make_action(
                "clip", "Save 30s replay clip", "Saves the replay buffer via cornerstone-capture",
                ["cornerstone-capture", "clip", "save"],
                "Saved your replay clip.",
            ),
        }
    if key == "record":
        return {
            "kind": "action",
            "action": _make_action(
                "record", "Toggle screen recording", "Starts or stops screen recording via cornerstone-capture",
                ["cornerstone-capture", "record", "toggle"],
                "Toggled screen recording.",
            ),
        }
    if key == "discord-mute":
        return {
            "kind": "action",
            "action": _make_action(
                "discord-mute", "Toggle Discord mute", "Sends mute shortcut to Discord",
                ["discord-ctl", "mute"],
                "Toggled Discord mute.",
            ),
        }
    if key == "discord-deafen":
        return {
            "kind": "action",
            "action": _make_action(
                "discord-deafen", "Toggle Discord deafen", "Sends deafen shortcut to Discord",
                ["discord-ctl", "deafen"],
                "Toggled Discord deafen.",
            ),
        }
    if key == "discord-open":
        return {
            "kind": "action",
            "action": _make_action(
                "discord-open", "Summon Discord", "Brings Discord to your current workspace",
                ["discord-ctl", "open"],
                "Brought up Discord.",
            ),
        }
    if key == "hq":
        return {
            "kind": "action",
            "action": _make_action(
                "hq", "Open Cornerstone HQ", "Summons the Cornerstone HQ window",
                ["cornerstone-hq-open"],
                "Opened Cornerstone HQ.",
            ),
        }
    if key == "messages":
        return {
            "kind": "action",
            "action": _make_action(
                "messages", "Open Google Messages", "Summons the Google Messages web app window",
                ["messages-ctl", "open"],
                "Opened Google Messages.",
            ),
        }
    if key == "muse":
        return {
            "kind": "action",
            "action": _make_action(
                "muse", "Open Muse", "Summons the Muse Agent window",
                ["muse-ctl", "open"],
                "Opened Muse.",
            ),
        }
    if key == "sunshine":
        if not os.path.isfile(RIG_SCRIPT):
            return {"kind": "reply", "reply": "Sunshine controls need the Cornerstone rig plugin, which is not installed here."}
        return {
            "kind": "action",
            "action": _make_action(
                "sunshine", "Toggle Sunshine", "Starts or stops Sunshine streaming host",
                ["omarchy-shell", "cornerstone-rig", "toggleSunshine"],
                "Toggled Sunshine.",
            ),
        }
    if key == "lanmouse":
        if not os.path.isfile(RIG_SCRIPT):
            return {"kind": "reply", "reply": "LAN Mouse controls need the Cornerstone rig plugin, which is not installed here."}
        return {
            "kind": "action",
            "action": _make_action(
                "lanmouse", "Toggle LAN Mouse", "Starts or stops LAN Mouse",
                ["omarchy-shell", "cornerstone-rig", "toggleLanMouse"],
                "Toggled LAN Mouse.",
            ),
        }
    if key == "fix-audio":
        return {
            "kind": "action",
            "action": _make_action(
                "fix-audio", "Restart PipeWire audio", "Restarts pipewire, pipewire-pulse, and wireplumber",
                ["systemctl", "--user", "restart", "pipewire.service", "pipewire-pulse.service", "wireplumber.service"],
                "Restarted PipeWire audio stack.",
                destructive=True,
            ),
        }
    if key == "fix-wave3":
        if not (wave3_present() and os.path.isfile(ELGATO_RESET)):
            return {"kind": "reply", "reply": "The Wave:3 reset is not set up on this PC."}
        return {
            "kind": "action",
            "action": _make_action(
                "fix-wave3", "Reset Elgato Wave:3 USB", f"Runs {ELGATO_RESET} to recover Wave:3",
                [ELGATO_RESET],
                "Reset Elgato Wave:3 USB device.",
                destructive=True,
            ),
        }
    if key == "audio-mute-toggle":
        return {
            "kind": "action",
            "action": _make_action(
                "audio-mute-toggle", "Toggle Mute", "Toggles default PipeWire output mute",
                ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"],
                "Toggled audio mute.",
            ),
        }
    if key == "vol-down":
        return {
            "kind": "action",
            "action": _make_action(
                "vol-down", "Volume -10%", "Decreases volume by 10%",
                ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "10%-"],
                "Volume lowered.",
            ),
        }
    if key == "vol-up":
        return {
            "kind": "action",
            "action": _make_action(
                "vol-up", "Volume +10%", "Increases volume by 10%",
                ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "10%+"],
                "Volume raised.",
            ),
        }
    if key in ("media-toggle", "media-next", "media-prev"):
        sub = key.split("-", 1)[1]
        return {
            "kind": "action",
            "action": _make_action(
                key, f"Media {sub}", f"Controls active MPRIS media player ({sub})",
                handler=lambda a=sub: media_control(a),
            ),
        }
    if key == "diagnose-crash":
        crash = (vitals or {}).get("recentCrash") or {}
        if crash:
            return {
                "kind": "prompt",
                "prompt": f"Diagnose why {crash.get('summary', 'the recent app')} just crashed using coredumpctl and give me the root cause and fix.",
            }
        return {
            "kind": "prompt",
            "prompt": "Check coredumpctl and my failed user systemd services to see if anything crashed or broke recently, and summarize what needs attention.",
        }
    if key == "check-plugins":
        return {
            "kind": "prompt",
            "prompt": "Quick health check on my Cornerstone Omarchy plugins and user services — flag anything broken or degraded.",
        }
    return {"kind": "none"}


def format_vitals_reply(vitals: dict) -> str:
    """Turn collected vitals into a crisp, spoken-friendly PC status report."""
    gpu = vitals.get("gpu") or {}
    audio = vitals.get("audio") or {}
    rig = vitals.get("rig") or {}
    parts = []
    if gpu.get("totalGb"):
        parts.append(
            f"GPU is at {gpu['usedGb']}/{gpu['totalGb']} GB VRAM ({gpu['vramPct']}%), "
            f"{gpu['busyPct']}% load, {int(gpu['tempC'])}°C."
        )
    if audio.get("volumePct") is not None:
        parts.append(f"Volume is {audio['volumePct']}%" + (" (muted)." if audio.get("muted") else "."))
    rig_bits = []
    if rig.get("sunshine"):
        rig_bits.append("Sunshine on")
    if rig.get("lanMouse"):
        rig_bits.append("LAN Mouse on")
    if wave3_present() and not rig.get("wave3Alsa", True):
        rig_bits.append("Wave:3 missing from ALSA")
    if rig_bits:
        parts.append("Rig: " + ", ".join(rig_bits) + ".")
    warnings = vitals.get("warnings") or []
    if warnings:
        parts.append("Heads up: " + "; ".join(warnings) + ".")
    else:
        parts.append("All watched services look healthy.")
    return " ".join(parts)


FAST_HELP_TEXT = (
    "Instant PC Master commands (<150ms, zero AI wait):\n"
    "- /gaming, /stream, /focus, /recover — multi-step PC rituals\n"
    "- /pc or /gpu — live GPU VRAM, temp, audio & rig health\n"
    "- /gamemode — toggle Game Mode | /reclaim — free AI VRAM\n"
    "- /clip — save 30s replay clip | /rec — toggle recording\n"
    "- /mute, /unmute, /vol <0-100>, /output <headset|speakers|hdmi> — audio\n"
    "- /discord [open|mute|deafen|hide] — Discord controls\n"
    "- /summon <app>, /ws <1-10>, /kill <app> — windows & processes\n"
    "- /hq, /muse, /sunshine, /lanmouse — Cornerstone apps & rig\n"
    "- /timer <dur> [label] — Dynamic Island timer (e.g. /timer 10m break)\n"
    "- /remember <fact>, /memory, /forget <#> — Jarvis long-term memory\n"
    "- /fix-audio, /fix-wave3, /diagnose, /plugins — recovery & diagnostics"
)


def try_fast_path(text: str, vitals: dict = None, memory_path: str = MEMORY_PATH) -> dict:
    """Match instant local PC commands (slash commands or clear spoken phrases)."""
    raw = str(text or "").strip()
    if not raw:
        return {"kind": "none"}
    low = re.sub(r"[.!?]+$", "", raw.lower()).strip()

    # ---- Help & Status
    if low in ("/help", "/commands"):
        return {"kind": "reply", "reply": FAST_HELP_TEXT}
    if low in ("/pc", "/status", "/vitals", "pc status", "system status", "rig status", "how is my pc", "how's my pc"):
        v = collect_vitals(include_crash=True)
        return {"kind": "reply", "reply": format_vitals_reply(v)}
    if low in ("/gpu", "/vram", "gpu status", "check gpu", "check vram", "how much vram", "vram usage"):
        v = collect_vitals(include_crash=False)
        gpu = v.get("gpu") or {}
        if gpu.get("totalGb"):
            return {
                "kind": "reply",
                "reply": (
                    f"GPU is using {gpu['usedGb']} of {gpu['totalGb']} GB VRAM ({gpu['vramPct']}%), "
                    f"at {gpu['busyPct']}% load and {int(gpu['tempC'])}°C."
                ),
            }
        return {"kind": "reply", "reply": "Couldn't read GPU VRAM right now."}

    # ---- Persistent Memory
    if low in ("/memory", "/memories", "what do you remember"):
        items = load_memory(memory_path)
        if not items:
            return {"kind": "reply", "reply": "No saved memories yet. Use `/remember <fact>` to save preferences or rig notes."}
        lines = ["Saved Jarvis memories:"] + [f"{i + 1}. {m}" for i, m in enumerate(items)]
        return {"kind": "reply", "reply": "\n".join(lines)}
    m = re.match(r"^(?:/remember|remember that)\s+(.+)$", raw, flags=re.I)
    if m:
        _, msg = add_memory(m.group(1), path=memory_path)
        return {"kind": "reply", "reply": msg}
    m = re.match(r"^/forget\s+(.+)$", raw, flags=re.I)
    if m:
        _, msg = remove_memory(m.group(1), path=memory_path)
        return {"kind": "reply", "reply": msg}

    # ---- Multi-Step PC Rituals
    if low in ("/gaming", "gaming prep", "prep for gaming", "ready for gaming"):
        return resolve_quick_action("gaming", vitals)
    if low in ("/stream", "stream prep", "prep for stream", "check stream rig"):
        return resolve_quick_action("stream", vitals)
    if low in ("/focus", "focus mode", "start focus"):
        return resolve_quick_action("focus", vitals)
    if low in ("/recover", "emergency recovery", "rig recovery"):
        return resolve_quick_action("recover", vitals)

    # ---- Direct Quick Actions
    if low in ("/gamemode", "/game", "game mode", "toggle game mode", "turn on game mode", "turn off game mode", "enable game mode", "disable game mode"):
        return resolve_quick_action("gamemode", vitals)
    if low in ("/reclaim", "/free-vram", "reclaim vram", "free vram", "free up vram", "clear vram"):
        return resolve_quick_action("reclaim", vitals)
    if low in ("/clip", "save clip", "save a clip", "clip that", "save replay", "save the clip"):
        return resolve_quick_action("clip", vitals)
    if low in ("/rec", "/record", "toggle recording", "start recording", "stop recording"):
        return resolve_quick_action("record", vitals)
    if low in ("/hq", "open hq", "summon hq", "open cornerstone hq"):
        return resolve_quick_action("hq", vitals)
    if low in ("/muse", "open muse", "summon muse"):
        return resolve_quick_action("muse", vitals)
    if low in ("/sunshine", "toggle sunshine"):
        return resolve_quick_action("sunshine", vitals)
    if low in ("/lanmouse", "toggle lan mouse"):
        return resolve_quick_action("lanmouse", vitals)
    if low in ("/fix-audio", "restart pipewire", "restart audio", "fix audio"):
        return resolve_quick_action("fix-audio", vitals)
    if low in ("/fix-wave3", "/wave3", "fix wave 3", "fix wave3", "reset wave 3", "reset wave3", "reset elgato"):
        return resolve_quick_action("fix-wave3", vitals)
    if low in ("/diagnose", "/crash"):
        return resolve_quick_action("diagnose-crash", vitals or collect_vitals(include_crash=True))
    if low in ("/plugins", "check plugins", "check my plugins"):
        return resolve_quick_action("check-plugins", vitals)

    # ---- Audio Output Switcher
    m = re.match(r"^(?:/output(?:\s+(.+))?|switch\s+(?:audio\s+)?(?:output\s+)?to\s+(.+))$", low)
    if m:
        target = (m.group(1) or m.group(2) or "").strip()
        if raw.startswith("/output") or target in SINK_ALIASES:
            return {
                "kind": "action",
                "action": _make_action(
                    "audio-output", f"Switch audio output ({target or 'list'})",
                    "Switches default PipeWire sink",
                    handler=lambda q=target: switch_audio_output(q),
                ),
            }

    # ---- Google Messages (open, read unread texts, draft text)
    if low in ("/messages", "open messages", "open google messages", "summon messages", "show messages"):
        return resolve_quick_action("messages", vitals)
    if low in ("/texts", "check texts", "check my texts", "read texts", "read my texts", "any new texts", "any texts", "unread texts"):
        return {"kind": "reply", "reply": format_recent_messages_reply()}
    m = re.match(r"^(?:/text|text message)\s+(.+)$", raw, flags=re.I)
    if m:
        draft = m.group(1).strip()
        return {
            "kind": "action",
            "action": _make_action(
                "messages-draft", "Draft text in Google Messages",
                "Copies draft to clipboard and opens Google Messages",
                ["messages-ctl", "new", draft],
                f"Opened Google Messages with your draft copied to clipboard: \"{draft[:80]}\"",
            ),
        }

    # ---- Discord
    m = re.match(r"^(?:/discord\s+(open|hide|close|mute|deafen)|(mute|deafen|open|hide|close)\s+discord)$", low)
    if m:
        sub = m.group(1) or m.group(2)
        if sub == "mute":
            return resolve_quick_action("discord-mute", vitals)
        if sub == "deafen":
            return resolve_quick_action("discord-deafen", vitals)
        if sub == "open":
            return resolve_quick_action("discord-open", vitals)
        return {
            "kind": "action",
            "action": _make_action(
                f"discord-{sub}", f"{sub.capitalize()} Discord", f"Runs discord-ctl {sub}",
                ["discord-ctl", sub], f"Discord: {sub} done.",
                destructive=(sub == "close"),
            ),
        }

    # ---- Universal Media Playback (MPRIS: Spotify, Chrome/YouTube, VLC, mpv, etc.)
    if low in ("/play", "/pause", "/playpause", "play music", "pause music", "resume music", "pause video", "play video", "toggle playback"):
        act = "pause" if "pause" in low else ("play" if "play" in low and "toggle" not in low else "toggle")
        return {
            "kind": "action",
            "action": _make_action(f"media-{act}", f"Media {act}", "Controls active media player", handler=lambda a=act: media_control(a)),
        }
    if low in ("/next", "next song", "next track", "skip track", "skip song"):
        return resolve_quick_action("media-next", vitals)
    if low in ("/prev", "/previous", "previous song", "previous track", "last song"):
        return resolve_quick_action("media-prev", vitals)

    # ---- Audio Volume / Mute
    if low in ("/mute", "mute", "mute audio", "mute sound", "mute volume"):
        return {
            "kind": "action",
            "action": _make_action(
                "audio-mute", "Mute audio", "Mutes default PipeWire output",
                ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"], "Audio muted.",
            ),
        }
    if low in ("/unmute", "unmute", "unmute audio", "unmute sound", "unmute volume"):
        return {
            "kind": "action",
            "action": _make_action(
                "audio-unmute", "Unmute audio", "Unmutes default PipeWire output",
                ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"], "Audio unmuted.",
            ),
        }
    m = re.match(r"^(?:/vol(?:ume)?\s+|(?:set\s+)?volume\s+(?:to\s+)?)(\d{1,3})\s*%?$", low)
    if m:
        pct = max(0, min(150, int(m.group(1))))
        return {
            "kind": "action",
            "action": _make_action(
                f"vol-{pct}", f"Set volume to {pct}%", "Sets default PipeWire sink volume",
                ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{pct}%"], f"Volume set to {pct}%.",
            ),
        }

    # ---- Windows, Workspaces & Safe Kill
    m = re.match(r"^(?:/ws\s+|(?:switch\s+to\s+)?workspace\s+)(\d{1,2})$", low)
    if m:
        ws = m.group(1)
        return {
            "kind": "action",
            "action": _make_action(
                f"ws-{ws}", f"Workspace {ws}", f"Switches Hyprland to workspace {ws}",
                handler=lambda w=ws: switch_workspace(w),
            ),
        }
    m = re.match(r"^/summon\s+(.+)$", raw, flags=re.I)
    if m:
        target = m.group(1).strip()
        return {
            "kind": "action",
            "action": _make_action(
                "summon", f"Focus {target}", f"Focuses open Hyprland window matching {target}",
                handler=lambda q=target: summon_app(q),
            ),
        }
    m = re.match(r"^/kill\s+(.+)$", raw, flags=re.I)
    if m:
        target = m.group(1).strip()
        pid, comm = find_user_pid(target)
        if not pid:
            return {"kind": "reply", "reply": f"No user process found matching '{target}'."}
        return {
            "kind": "action",
            "action": _make_action(
                f"kill-{pid}", f"End {comm} (PID {pid})", f"Ends {comm} via taskman-end",
                ["taskman-end", str(pid)], f"Ended {comm}.",
                destructive=True,
            ),
        }

    # ---- Dynamic Island Timer
    m = re.match(r"^/timer\s+(\S+)(?:\s+(.+))?$", raw, flags=re.I)
    if m:
        dur = m.group(1).strip()
        label = (m.group(2) or "").strip()
        return {
            "kind": "action",
            "action": _make_action(
                "timer", f"Start {dur} timer", f"Starts Dynamic Island timer ({dur})",
                ["omarchy-shell", "dynamic-island", "timer", dur, label],
                f"Started a {dur} timer" + (f" for {label}." if label else "."),
            ),
        }
    m = re.match(
        r"^(?:set|start)\s+(?:a\s+)?(\d+)\s*(second|seconds|sec|s|minute|minutes|min|m|hour|hours|hr|h)\s+timer(?:\s+(?:for|called|named)\s+(.+))?$",
        low,
    )
    if m:
        num = m.group(1)
        unit = m.group(2)[0]
        dur = f"{num}{unit}"
        label = (m.group(3) or "").strip()
        return {
            "kind": "action",
            "action": _make_action(
                "timer", f"Start {dur} timer", f"Starts Dynamic Island timer ({dur})",
                ["omarchy-shell", "dynamic-island", "timer", dur, label],
                f"Started a {dur} timer" + (f" for {label}." if label else "."),
            ),
        }

    return {"kind": "none"}

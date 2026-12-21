"""
Video Studio - Clipchamp benzeri kirp/birlestir araci
-------------------------------------------------------
- Arka planda Flask ile yerel bir web sunucusu calisir, varsayilan
  tarayicida (Edge/Chrome) http://127.0.0.1:<port> acilir.
- Dosya sec / kaydet gibi native pencereler icin tkinter kullanilir
  (tkinter ana thread'de calisir, Flask ayri bir thread'de).
- Video kirpma: kullanici "S" tusuyla oynatma konumunda kesim noktasi
  ekler (Clipchamp'teki "split" gibi), istemedigi parcayi "Sil" ile
  isaretler. Birlestirirken sadece tutulan (silinmemis) parcalar,
  aralarindaki bosluklar atlanarak sirayla birlestirilir.
- Kesim noktalarinin TAM istenen karede olmasi icin (video sikistirma
  yapisi geregi) sadece kirpilan videolarin tutulan parcalari kisa bir
  sure yeniden encode edilir; hic kirpilmamis videolar aynen once oldugu
  gibi tamamen kayipsiz (-c copy) olarak gecer. Son birlestirme adimi
  her zaman -c copy (kayipsiz) ile yapilir.
"""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser

from flask import Flask, Response, jsonify, request, send_file

# ---------------------------------------------------------------------------
# ffmpeg / ffprobe yol tespiti (gomulu binari varsa onu kullan)
# ---------------------------------------------------------------------------

def get_tool_path(name):
    exe_name = name + (".exe" if sys.platform == "win32" else "")
    if getattr(sys, "frozen", False):
        candidates = [
            os.path.join(getattr(sys, "_MEIPASS", ""), exe_name),
            os.path.join(os.path.dirname(sys.executable), exe_name),
        ]
        for c in candidates:
            if c and os.path.isfile(c):
                return c
    return exe_name


FFMPEG = get_tool_path("ffmpeg")
FFPROBE = get_tool_path("ffprobe")

VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".mkv", ".avi", ".m4v", ".ts", ".mts",
    ".m2ts", ".wmv", ".flv", ".webm", ".mpg", ".mpeg",
}

# ---------------------------------------------------------------------------
# tkinter native dialog koprusu (Flask thread'inden ana thread'e istek atar)
# ---------------------------------------------------------------------------


class DialogBridge:
    def __init__(self):
        self.requests = queue.Queue()

    def _call(self, kind, kwargs=None):
        result_holder = {}
        done = threading.Event()
        self.requests.put((kind, kwargs or {}, result_holder, done))
        done.wait()
        return result_holder.get("value")

    def ask_open_filenames(self):
        return self._call("open_filenames")

    def ask_save_filename(self, default_ext):
        return self._call("save_filename", {"default_ext": default_ext})

    def pump(self, root):
        """Tk mainloop icinde periyodik cagrilir; bekleyen istekleri isler."""
        try:
            while True:
                kind, kwargs, result_holder, done = self.requests.get_nowait()
                try:
                    if kind == "open_filenames":
                        from tkinter import filedialog, Toplevel
                        # Onde gorunmesi icin gecici, topmost bir pencereden ac
                        top = Toplevel(root)
                        top.attributes("-topmost", True)
                        top.withdraw()
                        top.lift()
                        top.focus_force()
                        paths = filedialog.askopenfilenames(
                            parent=top,
                            title="Video Dosyalari Sec",
                            filetypes=[
                                ("Video dosyalari", " ".join(f"*{e}" for e in VIDEO_EXTENSIONS)),
                                ("Tum dosyalar", "*.*"),
                            ],
                        )
                        top.destroy()
                        result_holder["value"] = list(paths)
                    elif kind == "save_filename":
                        from tkinter import filedialog, Toplevel
                        top = Toplevel(root)
                        top.attributes("-topmost", True)
                        top.withdraw()
                        top.lift()
                        top.focus_force()
                        ext = kwargs.get("default_ext") or ".mp4"
                        path = filedialog.asksaveasfilename(
                            parent=top,
                            title="Cikti Dosyasini Sec",
                            defaultextension=ext,
                            filetypes=[("Video dosyasi", f"*{ext}"), ("Tum dosyalar", "*.*")],
                        )
                        top.destroy()
                        result_holder["value"] = path or None
                except Exception:
                    result_holder["value"] = None
                finally:
                    done.set()
        except queue.Empty:
            pass
        root.after(80, lambda: self.pump(root))


dialogs = DialogBridge()

# ---------------------------------------------------------------------------
# Proje durumu (bellekte tutulur)
# ---------------------------------------------------------------------------


class ProjectState:
    def __init__(self):
        self.lock = threading.Lock()
        self.videos = []  # her biri: {id, path, duration, segments:[{start,end,keep}]}
        self.status = {"busy": False, "message": ""}

    def to_json(self):
        with self.lock:
            return {
                "videos": [
                    {
                        "id": v["id"],
                        "name": os.path.basename(v["path"]),
                        "duration": v["duration"],
                        "segments": v["segments"],
                    }
                    for v in self.videos
                ],
                "status": dict(self.status),
            }

    def find(self, video_id):
        for v in self.videos:
            if v["id"] == video_id:
                return v
        return None


state = ProjectState()

# ---------------------------------------------------------------------------
# ffprobe yardimcilari
# ---------------------------------------------------------------------------


def probe_duration(path):
    cmd = [FFPROBE, "-v", "error", "-show_entries", "format=duration",
           "-of", "json", path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    data = json.loads(result.stdout)
    return float(data["format"]["duration"])


def probe_streams(path):
    cmd = [FFPROBE, "-v", "error", "-print_format", "json", "-show_streams", path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    data = json.loads(result.stdout)
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    return {
        "path": path,
        "v_codec": v.get("codec_name") if v else None,
        "width": v.get("width") if v else None,
        "height": v.get("height") if v else None,
        "pix_fmt": v.get("pix_fmt") if v else None,
        "fps": v.get("r_frame_rate") if v else None,
        "a_codec": a.get("codec_name") if a else None,
        "sample_rate": a.get("sample_rate") if a else None,
        "channels": a.get("channels") if a else None,
    }


def check_compatibility(paths):
    details = []
    errors = []
    for p in paths:
        try:
            details.append(probe_streams(p))
        except Exception as e:
            errors.append(f"{os.path.basename(p)}: {e}")
    if errors:
        return False, "Bazi dosyalar okunamadi:\n" + "\n".join(errors)
    if len(details) < 2:
        return True, "Tek dosya var, karsilastirmaya gerek yok."

    fields = [
        ("v_codec", "Video codec"), ("width", "Genislik"), ("height", "Yukseklik"),
        ("pix_fmt", "Piksel formati"), ("fps", "FPS"), ("a_codec", "Ses codec"),
        ("sample_rate", "Ses sample rate"), ("channels", "Ses kanal sayisi"),
    ]
    mismatches = []
    for key, label in fields:
        values = {d[key] for d in details}
        if len(values) > 1:
            mismatches.append(
                f"- {label} farkli: " + ", ".join(f"{os.path.basename(d['path'])}={d[key]}" for d in details)
            )
    if mismatches:
        return False, "UYUMSUZLUK BULUNDU:\n" + "\n".join(mismatches) + (
            "\n\nBirlestirme yine de denenebilir ancak sorun cikabilir."
        )
    return True, "Tum dosyalar uyumlu gorunuyor."


# ---------------------------------------------------------------------------
# Kirpma / birlestirme mantigi
# ---------------------------------------------------------------------------


def is_untouched(video):
    segs = video["segments"]
    return (
        len(segs) == 1
        and segs[0]["keep"]
        and not segs[0].get("mute")
        and abs(segs[0]["start"]) < 0.02
        and abs(segs[0]["end"] - video["duration"]) < 0.05
    )


def extract_segment_reencoded(src_path, start, end, out_path, mute=False):
    """Kare-hassas kesim icin ilgili bolumu yeniden encode eder.
    mute=True ise ses yerine sessiz bir ses izi yazilir (boylece diger
    parcalarla -c copy birlestirme bozulmaz)."""
    duration = max(0.0, end - start)
    silent_audio = None
    if mute:
        info = probe_streams(src_path)
        if info.get("a_codec"):
            channels = info.get("channels") or 2
            layout = "mono" if channels == 1 else "stereo"
            rate = info.get("sample_rate") or "48000"
            silent_audio = f"anullsrc=channel_layout={layout}:sample_rate={rate}"

    cmd = [FFMPEG, "-y", "-ss", f"{start:.3f}", "-i", src_path]
    if silent_audio:
        cmd += ["-f", "lavfi", "-t", f"{duration:.3f}", "-i", silent_audio,
                "-map", "0:v:0", "-map", "1:a:0"]
    cmd += [
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        out_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr[-2000:])


def concat_copy(piece_paths, output_path, workdir):
    list_file = os.path.join(workdir, "_concat_list.txt")
    with open(list_file, "w", encoding="utf-8") as f:
        for p in piece_paths:
            escaped = p.replace("\\", "/").replace("'", "'\\''")
            f.write(f"file '{escaped}'\n")
    cmd = [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy", output_path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr[-2000:])


def run_merge(output_path):
    with state.lock:
        videos_snapshot = [dict(v, segments=[dict(s) for s in v["segments"]]) for v in state.videos]

    if not videos_snapshot:
        raise RuntimeError("Listede video yok.")

    tmpdir = tempfile.mkdtemp(prefix="video_studio_")
    pieces = []
    try:
        for video in videos_snapshot:
            if is_untouched(video):
                pieces.append(video["path"])
                continue
            for seg in video["segments"]:
                if not seg["keep"]:
                    continue
                if seg["end"] - seg["start"] < 0.05:
                    continue
                out_piece = os.path.join(tmpdir, f"piece_{uuid.uuid4().hex}.mp4")
                extract_segment_reencoded(video["path"], seg["start"], seg["end"], out_piece, mute=bool(seg.get("mute")))
                pieces.append(out_piece)

        if not pieces:
            raise RuntimeError("Birlestirilecek herhangi bir parca kalmadi (hepsi silinmis).")

        concat_copy(pieces, output_path, tmpdir)
    finally:
        for p in pieces:
            if p.startswith(tmpdir):
                try:
                    os.remove(p)
                except OSError:
                    pass
        try:
            os.remove(os.path.join(tmpdir, "_concat_list.txt"))
        except OSError:
            pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Flask uygulamasi
# ---------------------------------------------------------------------------

app = Flask(__name__)


@app.route("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html")


@app.route("/api/state")
def api_state():
    return jsonify(state.to_json())


@app.route("/api/add_files", methods=["POST"])
def api_add_files():
    paths = dialogs.ask_open_filenames()
    added = 0
    if paths:
        with state.lock:
            existing = {v["path"] for v in state.videos}
            for p in paths:
                ext = os.path.splitext(p)[1].lower()
                if ext not in VIDEO_EXTENSIONS or p in existing:
                    continue
                try:
                    duration = probe_duration(p)
                except Exception as e:
                    return jsonify({"ok": False, "error": f"{os.path.basename(p)} okunamadi: {e}"}), 400
                state.videos.append({
                    "id": uuid.uuid4().hex,
                    "path": p,
                    "duration": duration,
                    "segments": [{"start": 0.0, "end": duration, "keep": True, "mute": False}],
                })
                added += 1
    return jsonify({"ok": True, "added": added, "state": state.to_json()})


UPLOAD_DIR = os.path.join(tempfile.gettempdir(), "video_studio_uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)


@app.route("/api/upload", methods=["POST"])
def api_upload():
    """Tarayiciya surukle-birakilan dosyalar buraya gelir (native dosya
    diyalogu yerine, tarayici guvenligi geregi gercek dosya yolunu
    veremedigi icin icerik kopyalanarak alinir)."""
    files = request.files.getlist("files")
    added = 0
    errors = []
    with state.lock:
        for f in files:
            filename = f.filename or "video"
            ext = os.path.splitext(filename)[1].lower()
            if ext not in VIDEO_EXTENSIONS:
                errors.append(f"{filename}: desteklenmeyen video turu")
                continue
            dest = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}_{filename}")
            try:
                f.save(dest)
                duration = probe_duration(dest)
            except Exception as e:
                errors.append(f"{filename}: {e}")
                try:
                    os.remove(dest)
                except OSError:
                    pass
                continue
            state.videos.append({
                "id": uuid.uuid4().hex,
                "path": dest,
                "duration": duration,
                "segments": [{"start": 0.0, "end": duration, "keep": True, "mute": False}],
            })
            added += 1
    return jsonify({"ok": True, "added": added, "errors": errors, "state": state.to_json()})


@app.route("/api/remove", methods=["POST"])
def api_remove():
    video_id = request.json.get("id")
    with state.lock:
        state.videos = [v for v in state.videos if v["id"] != video_id]
    return jsonify(state.to_json())


@app.route("/api/sort", methods=["POST"])
def api_sort():
    by = request.json.get("by")
    with state.lock:
        if by == "name":
            state.videos.sort(key=lambda v: os.path.basename(v["path"]).lower())
        elif by == "date":
            def created(v):
                try:
                    return os.path.getctime(v["path"])
                except OSError:
                    return 0
            state.videos.sort(key=created)
    return jsonify(state.to_json())


@app.route("/api/move", methods=["POST"])
def api_move():
    video_id = request.json.get("id")
    direction = request.json.get("direction")
    with state.lock:
        idx = next((i for i, v in enumerate(state.videos) if v["id"] == video_id), None)
        if idx is not None:
            new_idx = idx - 1 if direction == "up" else idx + 1
            if 0 <= new_idx < len(state.videos):
                state.videos[idx], state.videos[new_idx] = state.videos[new_idx], state.videos[idx]
    return jsonify(state.to_json())


@app.route("/api/split", methods=["POST"])
def api_split():
    video_id = request.json.get("id")
    at_time = float(request.json.get("time"))
    with state.lock:
        video = state.find(video_id)
        if not video:
            return jsonify({"ok": False, "error": "video bulunamadi"}), 404
        segs = video["segments"]
        for i, seg in enumerate(segs):
            if seg["start"] + 0.05 < at_time < seg["end"] - 0.05:
                new_seg = {"start": at_time, "end": seg["end"], "keep": seg["keep"], "mute": seg.get("mute", False)}
                seg["end"] = at_time
                segs.insert(i + 1, new_seg)
                break
    return jsonify(state.to_json())


@app.route("/api/toggle_keep", methods=["POST"])
def api_toggle_keep():
    video_id = request.json.get("id")
    seg_index = int(request.json.get("seg_index"))
    with state.lock:
        video = state.find(video_id)
        if not video or not (0 <= seg_index < len(video["segments"])):
            return jsonify({"ok": False, "error": "segment bulunamadi"}), 404
        video["segments"][seg_index]["keep"] = not video["segments"][seg_index]["keep"]
    return jsonify(state.to_json())


@app.route("/api/toggle_mute", methods=["POST"])
def api_toggle_mute():
    video_id = request.json.get("id")
    seg_index = int(request.json.get("seg_index"))
    with state.lock:
        video = state.find(video_id)
        if not video or not (0 <= seg_index < len(video["segments"])):
            return jsonify({"ok": False, "error": "segment bulunamadi"}), 404
        seg = video["segments"][seg_index]
        seg["mute"] = not seg.get("mute", False)
    return jsonify(state.to_json())


@app.route("/api/keep_only", methods=["POST"])
def api_keep_only():
    """Sadece secilen parcayi tutar, digerlerini siler."""
    video_id = request.json.get("id")
    seg_index = int(request.json.get("seg_index"))
    with state.lock:
        video = state.find(video_id)
        if not video or not (0 <= seg_index < len(video["segments"])):
            return jsonify({"ok": False, "error": "segment bulunamadi"}), 404
        for i, seg in enumerate(video["segments"]):
            seg["keep"] = (i == seg_index)
    return jsonify(state.to_json())


@app.route("/video/<video_id>")
def video_stream(video_id):
    video = state.find(video_id)
    if not video:
        return "Bulunamadi", 404
    return send_file(video["path"], conditional=True)


@app.route("/api/check_compat", methods=["POST"])
def api_check_compat():
    with state.lock:
        paths = [v["path"] for v in state.videos]
    if len(paths) < 2:
        return jsonify({"ok": True, "compatible": True, "report": "Karsilastirmak icin en az 2 video gerekli."})
    try:
        compatible, report = check_compatibility(paths)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "compatible": compatible, "report": report})


@app.route("/api/merge", methods=["POST"])
def api_merge():
    with state.lock:
        if state.status["busy"]:
            return jsonify({"ok": False, "error": "Zaten islem yapiliyor."}), 409
        if not state.videos:
            return jsonify({"ok": False, "error": "Listede video yok."}), 400
        first_ext = os.path.splitext(state.videos[0]["path"])[1] or ".mp4"

    output_path = dialogs.ask_save_filename(first_ext)
    if not output_path:
        return jsonify({"ok": False, "error": "Cikti konumu secilmedi."}), 400

    with state.lock:
        state.status["busy"] = True
        state.status["message"] = "Birlestiriliyor..."

    def worker():
        try:
            run_merge(output_path)
            with state.lock:
                state.status["message"] = f"Tamamlandi: {output_path}"
        except Exception as e:
            with state.lock:
                state.status["message"] = f"Hata: {e}"
        finally:
            with state.lock:
                state.status["busy"] = False

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"ok": True, "message": "Birlestirme baslatildi.", "output_path": output_path})


@app.route("/api/status")
def api_status():
    with state.lock:
        return jsonify(dict(state.status))


# ---------------------------------------------------------------------------
# Frontend (tek dosyada gomulu HTML/CSS/JS)
# ---------------------------------------------------------------------------

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="tr">
<head>
<meta charset="utf-8">
<title>Video Studio</title>
<style>
  :root { --bg:#1e1e24; --panel:#2a2a33; --accent:#5b8cff; --danger:#e0555f; --text:#eee; --muted:#9a9aa5; }
  * { box-sizing: border-box; }
  body { margin:0; font-family: Segoe UI, Arial, sans-serif; background:var(--bg); color:var(--text); }
  header { padding:10px 16px; background:#17171c; display:flex; align-items:center; gap:12px; }
  header h1 { font-size:16px; margin:0; font-weight:600; }
  .layout { display:flex; height: calc(100vh - 46px); }
  .sidebar { width:280px; background:var(--panel); padding:10px; overflow-y:auto; display:flex; flex-direction:column; gap:8px; }
  .sidebar .btnrow { display:flex; flex-wrap:wrap; gap:6px; }
  button { background:#3a3a45; color:var(--text); border:none; border-radius:6px; padding:7px 10px; cursor:pointer; font-size:12.5px; }
  button:hover { background:#46465500; filter:brightness(1.2); }
  button.primary { background:var(--accent); }
  button.danger { background:var(--danger); }
  ul#videoList { list-style:none; padding:0; margin:8px 0; flex:1; overflow-y:auto; }
  ul#videoList li { padding:8px; border-radius:6px; margin-bottom:4px; background:#33333d; cursor:pointer; font-size:12.5px; display:flex; justify-content:space-between; align-items:center; gap:6px; }
  ul#videoList li.active { outline: 2px solid var(--accent); }
  .main { flex:1; display:flex; flex-direction:column; padding:16px; gap:12px; overflow-y:auto; }
  video { width:100%; max-height:50vh; background:black; border-radius:8px; }
  .timeline-wrap { background:var(--panel); border-radius:8px; padding:12px; }
  .timeline { position:relative; height:60px; background:#111; border-radius:6px; overflow:hidden; }
  .seg { position:absolute; top:0; bottom:0; border-right:2px solid var(--bg); cursor:pointer; display:flex; align-items:center; justify-content:center; font-size:11px; }
  .seg.keep { background:#3d6b3f; }
  .seg.removed { background:#5a2a2e; text-decoration:line-through; opacity:0.6; }
  .seg.sel { outline:2px solid #ffd24d; outline-offset:-2px; z-index:3; }
  .segrow { display:flex; align-items:center; gap:6px; flex-wrap:wrap; padding:6px 8px; border-radius:6px; background:#33333d; margin-top:6px; font-size:12.5px; }
  .segrow.sel { outline:2px solid #ffd24d; }
  .segrow .tag { padding:2px 6px; border-radius:4px; font-size:11px; }
  .tag.keep { background:#3d6b3f; } .tag.removed { background:#5a2a2e; } .tag.mute { background:#6b5a2a; }
  .splitbar { display:flex; gap:6px; align-items:center; flex-wrap:wrap; margin-top:10px; }
  .splitbar input { background:#17171c; color:var(--text); border:1px solid #444; border-radius:6px; padding:6px 8px; width:140px; }
  .playhead { position:absolute; top:0; bottom:0; width:2px; background:#ffd24d; z-index:5; }
  .hint { color:var(--muted); font-size:12px; }
  .statusbar { padding:8px 12px; background:#17171c; font-size:12.5px; color:var(--muted); }
  .empty { color:var(--muted); padding:24px; text-align:center; }
  .dropzone { border:2px dashed #555; border-radius:8px; padding:14px 8px; text-align:center; font-size:12px; color:var(--muted); transition: all .15s; }
  .dropzone.dragover { border-color:var(--accent); color:var(--text); background:#2a2a4a; }
</style>
</head>
<body>
<header>
  <h1>🎬 Video Studio</h1>
  <span class="hint">Video sec &rarr; <b>S</b> ile ya da saniye yazarak kes &rarr; parcayi sil / sesini kapat &rarr; Birlestir</span>
</header>
<div class="layout">
  <div class="sidebar">
    <div class="btnrow">
      <button class="primary" onclick="addFiles()">+ Video Ekle</button>
      <button onclick="sortBy('name')">Isme Gore Sirala</button>
      <button onclick="sortBy('date')">Tarihe Gore Sirala</button>
    </div>
    <div id="dropZone" class="dropzone">Videolari buraya surukleyip birakabilirsin</div>
    <ul id="videoList"></ul>
    <div class="btnrow">
      <button onclick="checkCompat()">Uyumlulugu Kontrol Et</button>
      <button class="primary" onclick="mergeAll()">Birlestir...</button>
    </div>
  </div>
  <div class="main">
    <div id="playerArea">
      <div class="empty">Once sol taraftan bir video ekleyip listeden secin.</div>
    </div>
  </div>
</div>
<div class="statusbar" id="statusbar">Hazir.</div>

<script>
let currentState = { videos: [], status: {} };
let activeId = null;

async function refresh() {
  const res = await fetch('/api/state');
  currentState = await res.json();
  renderList();
  renderPlayer();
  renderStatus();
}

function renderStatus() {
  const s = currentState.status || {};
  document.getElementById('statusbar').textContent = s.message || (s.busy ? 'Islem yapiliyor...' : 'Hazir.');
}

function renderList() {
  const ul = document.getElementById('videoList');
  ul.innerHTML = '';
  currentState.videos.forEach(v => {
    const li = document.createElement('li');
    li.className = v.id === activeId ? 'active' : '';
    const kept = v.segments.filter(s => s.keep).length;
    li.innerHTML = `<span onclick="selectVideo('${v.id}')" style="flex:1">${v.name}<br><small style="color:#9a9aa5">${v.segments.length} parca, ${kept} tutulan</small></span>`;
    const controls = document.createElement('span');
    controls.innerHTML = `
      <button onclick="moveVideo('${v.id}','up')">↑</button>
      <button onclick="moveVideo('${v.id}','down')">↓</button>
      <button class="danger" onclick="removeVideo('${v.id}')">Sil</button>`;
    li.appendChild(controls);
    ul.appendChild(li);
  });
}

function currentVideo() {
  return currentState.videos.find(v => v.id === activeId);
}

let selectedSeg = null;

function fmt(t) { const m = Math.floor(t / 60); const s = t - m * 60; return m + ':' + s.toFixed(1).padStart(4, '0'); }
function parseTime(str) {
  str = String(str).trim().replace(',', '.');
  if (str.includes(':')) { const p = str.split(':'); return parseFloat(p[0]) * 60 + parseFloat(p[1]); }
  return parseFloat(str);
}

function renderPlayer() {
  const area = document.getElementById('playerArea');
  const v = currentVideo();
  selectedSeg = null;
  if (!v) {
    area.innerHTML = '<div class="empty">Once sol taraftan bir video ekleyip listeden secin.</div>';
    return;
  }
  area.innerHTML = `
    <video id="player" src="/video/${v.id}" controls></video>
    <div class="timeline-wrap">
      <div class="timeline" id="timeline"></div>
      <div class="splitbar">
        <input id="splitTime" placeholder="saniye: 45 ya da 1:30">
        <button class="primary" onclick="splitFromInput()">Bu saniyede kes</button>
        <button onclick="splitFromPlayer()">Oynatma konumunda kes (S)</button>
      </div>
      <div class="hint" style="margin-top:6px">Zaman cizelgesine tiklayarak konuma git. Yesil parca birlestirmede kalir, kirmizi parca atlanir, 🔇 isaretli parcanin sesi kapatilir.</div>
      <div id="segList"></div>
    </div>
  `;
  drawEditor(v);
  const player = document.getElementById('player');
  player.onloadedmetadata = () => drawEditor(currentVideo());
  player.ontimeupdate = () => onTimeUpdate();
}

function drawEditor(v) { if (!v) return; drawTimeline(v); drawSegList(v); }

function drawTimeline(v) {
  const tl = document.getElementById('timeline');
  if (!tl) return;
  tl.innerHTML = '<div class="playhead" id="playhead" style="left:0"></div>';
  const dur = v.duration || 1;
  v.segments.forEach((seg, idx) => {
    const div = document.createElement('div');
    div.className = 'seg ' + (seg.keep ? 'keep' : 'removed') + (idx === selectedSeg ? ' sel' : '');
    div.style.left = (seg.start / dur) * 100 + '%';
    div.style.width = ((seg.end - seg.start) / dur) * 100 + '%';
    div.textContent = (idx + 1) + (seg.mute ? ' 🔇' : '');
    div.title = `${fmt(seg.start)} - ${fmt(seg.end)}`;
    div.onclick = (e) => {
      const rect = tl.getBoundingClientRect();
      const t = ((e.clientX - rect.left) / rect.width) * dur;
      const player = document.getElementById('player');
      if (player) player.currentTime = t;
      selectedSeg = idx;
      drawEditor(currentVideo());
    };
    tl.appendChild(div);
  });
}

function drawSegList(v) {
  const box = document.getElementById('segList');
  if (!box) return;
  box.innerHTML = '';
  v.segments.forEach((seg, idx) => {
    const row = document.createElement('div');
    row.className = 'segrow' + (idx === selectedSeg ? ' sel' : '');
    row.innerHTML = `
      <b>Bolum ${idx + 1}</b> <span>${fmt(seg.start)} &ndash; ${fmt(seg.end)}</span>
      <span class="tag ${seg.keep ? 'keep' : 'removed'}">${seg.keep ? 'Tutulur' : 'Silinir'}</span>
      ${seg.mute ? '<span class="tag mute">🔇 Ses kapali</span>' : ''}
      <button onclick="playSeg(${idx})">Oynat</button>
      <button onclick="toggleKeep('${v.id}', ${idx})">${seg.keep ? 'Sil' : 'Geri al'}</button>
      <button onclick="toggleMute('${v.id}', ${idx})">${seg.mute ? 'Sesi ac' : 'Sesi kapat'}</button>
      <button onclick="keepOnly('${v.id}', ${idx})">Sadece bunu tut</button>`;
    box.appendChild(row);
  });
}

function playSeg(idx) {
  const v = currentVideo(); const player = document.getElementById('player');
  if (!v || !player) return;
  selectedSeg = idx;
  player.currentTime = v.segments[idx].start;
  player.play();
  drawEditor(v);
}

function onTimeUpdate() {
  const v = currentVideo();
  const player = document.getElementById('player');
  const ph = document.getElementById('playhead');
  if (!v || !player) return;
  if (ph && v.duration) ph.style.left = (player.currentTime / v.duration) * 100 + '%';
  const seg = v.segments.find(s => player.currentTime >= s.start && player.currentTime < s.end);
  player.muted = !!(seg && seg.mute);
}

async function addFiles() {
  setStatus('Dosya secme penceresi aciliyor (baska bir pencerede acilmis olabilir, kontrol et)...');
  const res = await fetch('/api/add_files', { method: 'POST' });
  const data = await res.json();
  if (!data.ok) { alert(data.error || 'Hata'); }
  currentState = data.state || currentState;
  if (!activeId && currentState.videos && currentState.videos.length) {
    activeId = currentState.videos[currentState.videos.length - 1].id;
  }
  renderList(); renderPlayer(); renderStatus();
}

async function uploadFiles(fileList) {
  if (!fileList || !fileList.length) return;
  const formData = new FormData();
  for (const f of fileList) formData.append('files', f);
  setStatus(`${fileList.length} video yukleniyor, lutfen bekleyin...`);
  try {
    const res = await fetch('/api/upload', { method: 'POST', body: formData });
    const data = await res.json();
    if (data.errors && data.errors.length) alert(data.errors.join('\n'));
    currentState = data.state || currentState;
    if (!activeId && currentState.videos && currentState.videos.length) {
      activeId = currentState.videos[currentState.videos.length - 1].id;
    }
    renderList(); renderPlayer(); renderStatus();
  } catch (e) {
    alert('Yukleme hatasi: ' + e);
    setStatus('Hazir.');
  }
}

const dropZone = document.getElementById('dropZone');
['dragenter', 'dragover'].forEach(evt => {
  document.addEventListener(evt, (e) => {
    e.preventDefault();
    dropZone.classList.add('dragover');
  });
});
['dragleave', 'drop'].forEach(evt => {
  document.addEventListener(evt, (e) => {
    e.preventDefault();
    if (evt === 'drop') {
      const files = e.dataTransfer && e.dataTransfer.files;
      uploadFiles(files);
    }
    dropZone.classList.remove('dragover');
  });
});

async function sortBy(by) {
  const res = await fetch('/api/sort', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({by}) });
  currentState = await res.json();
  renderList(); renderPlayer();
}

async function moveVideo(id, direction) {
  const res = await fetch('/api/move', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({id, direction}) });
  currentState = await res.json();
  renderList();
}

async function removeVideo(id) {
  const res = await fetch('/api/remove', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({id}) });
  currentState = await res.json();
  if (activeId === id) activeId = null;
  renderList(); renderPlayer();
}

function selectVideo(id) {
  activeId = id;
  renderList(); renderPlayer();
}

async function postState(url, body) {
  const res = await fetch(url, { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body) });
  currentState = await res.json();
  renderList();
  drawEditor(currentVideo());
}
function toggleKeep(id, segIndex) { return postState('/api/toggle_keep', {id, seg_index: segIndex}); }
function toggleMute(id, segIndex) { return postState('/api/toggle_mute', {id, seg_index: segIndex}); }
function keepOnly(id, segIndex) { return postState('/api/keep_only', {id, seg_index: segIndex}); }

async function splitAt(id, time) {
  const v = currentVideo();
  const before = v ? v.segments.length : 0;
  await postState('/api/split', {id, time});
  const after = currentVideo() ? currentVideo().segments.length : 0;
  if (after === before) alert('Bu noktada kesilemedi (video siniri ya da mevcut bir kesime cok yakin).');
}
function splitFromPlayer() {
  const v = currentVideo(); const player = document.getElementById('player');
  if (v && player) splitAt(v.id, player.currentTime);
}
function splitFromInput() {
  const v = currentVideo(); if (!v) return;
  const t = parseTime(document.getElementById('splitTime').value);
  if (isNaN(t) || t <= 0 || t >= v.duration) {
    alert('Gecerli bir saniye gir (0 ile ' + v.duration.toFixed(1) + ' arasinda). Ornek: 45 ya da 1:30');
    return;
  }
  splitAt(v.id, t);
}

async function checkCompat() {
  setStatus('Uyumluluk kontrol ediliyor...');
  const res = await fetch('/api/check_compat', { method: 'POST' });
  const data = await res.json();
  alert(data.report || data.error || 'Bilinmeyen sonuc');
  setStatus('Hazir.');
}

async function mergeAll() {
  setStatus('Cikti konumu seciliyor...');
  const res = await fetch('/api/merge', { method: 'POST' });
  const data = await res.json();
  if (!data.ok) { alert(data.error || 'Hata'); setStatus('Hazir.'); return; }
  setStatus('Birlestiriliyor, lutfen bekleyin...');
  pollStatus();
}

function pollStatus() {
  const interval = setInterval(async () => {
    const res = await fetch('/api/status');
    const s = await res.json();
    if (!s.busy) {
      clearInterval(interval);
      alert(s.message || 'Tamamlandi.');
    }
    renderStatus2(s);
  }, 1000);
}
function renderStatus2(s) { document.getElementById('statusbar').textContent = s.message || (s.busy ? 'Islem yapiliyor...' : 'Hazir.'); }
function setStatus(msg) { document.getElementById('statusbar').textContent = msg; }

document.addEventListener('keydown', (e) => {
  const tag = (e.target && e.target.tagName) || '';
  if (tag === 'INPUT' || tag === 'TEXTAREA') return;
  if (e.key === 's' || e.key === 'S') {
    e.preventDefault();
    splitFromPlayer();
  }
});

refresh();
setInterval(async () => { try { const r = await fetch('/api/status'); renderStatus2(await r.json()); } catch (e) {} }, 4000);
</script>
</body>
</html>
"""


def run_flask(port):
    app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)


def main():
    port = 8743
    flask_thread = threading.Thread(target=run_flask, args=(port,), daemon=True)
    flask_thread.start()

    time.sleep(0.6)
    webbrowser.open(f"http://127.0.0.1:{port}")

    # Native dosya diyaloglari icin gizli bir tkinter kok penceresi ana thread'de calisir.
    import tkinter as tk
    root = tk.Tk()
    root.withdraw()
    root.title("Video Studio (arka plan)")
    dialogs.pump(root)
    root.mainloop()


if __name__ == "__main__":
    main()

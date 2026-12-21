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
                        "name": v.get("name") or os.path.basename(v["path"]),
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
                "name": filename,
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


@app.route("/api/join", methods=["POST"])
def api_join():
    """Secilen bolumu bir onceki bolumle birlestirir (kesimi kaldirir)."""
    video_id = request.json.get("id")
    seg_index = int(request.json.get("seg_index"))
    with state.lock:
        video = state.find(video_id)
        if not video or not (1 <= seg_index < len(video["segments"])):
            return jsonify({"ok": False, "error": "segment bulunamadi"}), 404
        segs = video["segments"]
        segs[seg_index - 1]["end"] = segs[seg_index]["end"]
        del segs[seg_index]
    return jsonify(state.to_json())


@app.route("/api/make_preview", methods=["POST"])
def api_make_preview():
    """Tarayicinin oynatamadigi videolar (HEVC, MKV vb.) icin hafif bir
    onizleme kopyasi uretir. Birlestirme yine orijinal dosyadan yapilir."""
    video_id = request.json.get("id")
    video = state.find(video_id)
    if not video:
        return jsonify({"ok": False, "error": "video bulunamadi"}), 404
    if video.get("preview") and os.path.isfile(video["preview"]):
        return jsonify({"ok": True})
    out = os.path.join(UPLOAD_DIR, f"preview_{uuid.uuid4().hex}.mp4")
    cmd = [FFMPEG, "-y", "-i", video["path"],
           "-vf", "scale=-2:'min(480,ih)'",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", out]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        return jsonify({"ok": False, "error": result.stderr[-300:]}), 500
    video["preview"] = out
    return jsonify({"ok": True})


@app.route("/video/<video_id>")
def video_stream(video_id):
    video = state.find(video_id)
    if not video:
        return "Bulunamadi", 404
    preview = video.get("preview")
    if preview and os.path.isfile(preview):
        return send_file(preview, conditional=True)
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
  :root { --bg:#16161b; --panel:#22222a; --panel2:#2c2c36; --accent:#5b8cff; --danger:#e0555f; --ok:#3f8f46; --text:#eee; --muted:#9a9aa5; --gold:#ffd24d; }
  * { box-sizing:border-box; }
  html, body { height:100%; margin:0; }
  body { font-family: Segoe UI, Arial, sans-serif; background:var(--bg); color:var(--text); display:flex; flex-direction:column; overflow:hidden; }
  header { padding:8px 16px; background:#101014; display:flex; align-items:center; gap:16px; flex-wrap:wrap; }
  header h1 { font-size:15px; margin:0; font-weight:600; }
  .keys { display:flex; gap:12px; flex-wrap:wrap; font-size:12px; color:var(--muted); }
  kbd { background:#33333d; border:1px solid #4a4a58; border-bottom-width:2px; border-radius:4px; padding:1px 6px; font-size:11.5px; color:var(--text); font-family:inherit; }
  .app { flex:1; display:flex; min-height:0; }
  .sidebar { width:250px; background:var(--panel); padding:10px; display:flex; flex-direction:column; gap:8px; overflow:hidden; }
  .btnrow { display:flex; flex-wrap:wrap; gap:6px; }
  button { background:#3a3a46; color:var(--text); border:none; border-radius:6px; padding:7px 11px; cursor:pointer; font-size:12.5px; font-family:inherit; }
  button:hover { filter:brightness(1.25); }
  button:disabled { opacity:.4; cursor:default; }
  button.primary { background:var(--accent); }
  button.danger { background:var(--danger); }
  button.big { font-size:14px; padding:9px 18px; font-weight:600; }
  .dropzone { border:2px dashed #55556a; border-radius:8px; padding:12px 8px; text-align:center; font-size:12px; color:var(--muted); }
  .dropzone.dragover { border-color:var(--accent); color:var(--text); background:#26264a; }
  ul#videoList { list-style:none; padding:0; margin:0; flex:1; overflow-y:auto; min-height:0; }
  ul#videoList li { padding:8px; border-radius:6px; margin-bottom:5px; background:var(--panel2); cursor:pointer; font-size:12.5px; }
  ul#videoList li.active { outline:2px solid var(--accent); }
  ul#videoList .name { word-break:break-all; }
  ul#videoList small { color:var(--muted); }
  ul#videoList .mini { margin-top:6px; display:flex; gap:4px; }
  ul#videoList .mini button { padding:3px 8px; font-size:11.5px; }
  main { flex:1; min-width:0; display:flex; flex-direction:column; padding:12px; gap:10px; min-height:0; }
  .stage { flex:1; min-height:160px; background:#000; border-radius:8px; position:relative; display:flex; align-items:center; justify-content:center; overflow:hidden; }
  video { max-width:100%; max-height:100%; width:100%; height:100%; object-fit:contain; cursor:pointer; }
  .overlay { position:absolute; inset:0; display:flex; align-items:center; justify-content:center; text-align:center; padding:20px; color:var(--muted); font-size:14px; pointer-events:none; }
  .transport { display:flex; align-items:center; gap:8px; flex-wrap:wrap; background:var(--panel); border-radius:8px; padding:8px 10px; }
  .time { font-variant-numeric:tabular-nums; font-size:14px; min-width:120px; }
  .transport .sp { flex:1; }
  .transport select, .transport input[type=text] { background:#101014; color:var(--text); border:1px solid #444; border-radius:6px; padding:6px 8px; font-size:12.5px; }
  .transport input[type=text] { width:120px; }
  .timeline-wrap { background:var(--panel); border-radius:8px; padding:10px 12px 12px; }
  .ruler { position:relative; height:18px; font-size:10.5px; color:var(--muted); user-select:none; }
  .ruler span { position:absolute; top:0; transform:translateX(-50%); white-space:nowrap; }
  .ruler i { position:absolute; bottom:0; width:1px; height:5px; background:#555; }
  .timeline { position:relative; height:64px; background:#0c0c10; border-radius:6px; cursor:pointer; user-select:none; }
  .segs { position:absolute; inset:0; border-radius:6px; overflow:hidden; }
  .seg { position:absolute; top:0; bottom:0; border-right:2px solid var(--gold); display:flex; align-items:center; justify-content:center; font-size:12px; color:#fff; overflow:hidden; white-space:nowrap; }
  .seg:last-child { border-right:none; }
  .seg.keep { background:#2f6a36; }
  .seg.removed { background:repeating-linear-gradient(45deg,#4a2226,#4a2226 8px,#3a191d 8px,#3a191d 16px); opacity:.85; }
  .seg.current { box-shadow: inset 0 0 0 2px rgba(255,255,255,.55); }
  .playhead { position:absolute; top:-4px; bottom:-4px; width:2px; background:var(--gold); pointer-events:none; z-index:6; }
  .playhead::before { content:''; position:absolute; top:0; left:-6px; border:7px solid transparent; border-top:9px solid var(--gold); border-bottom:0; }
  .current-panel { display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-top:10px; font-size:13px; }
  .tag { padding:2px 8px; border-radius:10px; font-size:11.5px; }
  .tag.keep { background:#2f6a36; } .tag.removed { background:#7a2c33; } .tag.mute { background:#7a6a2c; }
  .seglist { max-height:130px; overflow-y:auto; margin-top:8px; }
  .segrow { display:flex; align-items:center; gap:6px; flex-wrap:wrap; padding:5px 8px; border-radius:6px; background:var(--panel2); margin-bottom:4px; font-size:12.5px; }
  .segrow.current { outline:2px solid var(--gold); }
  .segrow button { padding:3px 8px; font-size:11.5px; }
  .check { font-size:12.5px; color:var(--muted); display:flex; align-items:center; gap:5px; }
  .statusbar { padding:7px 14px; background:#101014; font-size:12.5px; color:var(--muted); }
</style>
</head>
<body>
<header>
  <h1>🎬 Video Studio</h1>
  <div class="keys">
    <span><kbd>Boşluk</kbd> oynat / durdur</span>
    <span><kbd>S</kbd> bulunduğun yerden kes</span>
    <span><kbd>←</kbd><kbd>→</kbd> 1 sn geri / ileri</span>
    <span><kbd>,</kbd><kbd>.</kbd> tek kare</span>
    <span><kbd>Del</kbd> bölümü sil / geri al</span>
    <span><kbd>M</kbd> bölümün sesini kapat / aç</span>
  </div>
</header>
<div class="app">
  <div class="sidebar">
    <div class="btnrow">
      <button class="primary" onclick="addFiles()">+ Video Ekle</button>
      <button onclick="sortBy('name')">İsme göre</button>
      <button onclick="sortBy('date')">Tarihe göre</button>
    </div>
    <div id="dropZone" class="dropzone">Videoları buraya sürükleyip bırak</div>
    <ul id="videoList"></ul>
    <div class="btnrow">
      <button onclick="checkCompat()">Uyumluluğu kontrol et</button>
      <button class="primary big" onclick="mergeAll()">Birleştir…</button>
    </div>
  </div>
  <main>
    <div class="stage">
      <video id="player" playsinline preload="auto"></video>
      <div class="overlay" id="overlay">Soldan bir video ekle ve listeden seç.</div>
    </div>
    <div class="transport">
      <button class="primary big" id="playBtn" onclick="togglePlay()" disabled>▶ Oynat</button>
      <button onclick="seekBy(-1)" title="1 saniye geri (←)">⏪ 1sn</button>
      <button onclick="seekBy(1)" title="1 saniye ileri (→)">1sn ⏩</button>
      <span class="time" id="timeLabel">0:00.0 / 0:00.0</span>
      <select id="speed" onchange="player.playbackRate=parseFloat(this.value)">
        <option value="0.5">0.5x</option><option value="1" selected>1x</option><option value="1.5">1.5x</option><option value="2">2x</option>
      </select>
      <label class="check"><input type="checkbox" id="skipRemoved" checked> Silinenleri atla</label>
      <span class="sp"></span>
      <input type="text" id="splitTime" placeholder="45 veya 1:30">
      <button onclick="splitFromInput()">Bu saniyede kes</button>
      <button class="primary big" id="cutBtn" onclick="cutNow()" disabled>✂ Kes (S)</button>
    </div>
    <div class="timeline-wrap">
      <div class="ruler" id="ruler"></div>
      <div class="timeline" id="tl">
        <div class="segs" id="segs"></div>
        <div class="playhead" id="playhead" style="left:0"></div>
      </div>
      <div class="current-panel" id="currentPanel"></div>
      <div class="seglist" id="segList"></div>
    </div>
  </main>
</div>
<div class="statusbar" id="statusbar">Hazır.</div>

<script>
let currentState = { videos: [], status: {} };
let activeId = null, loadedId = null, lastIdx = -1;
const player = document.getElementById('player');
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const triedProxy = new Set();

function fmt(t) { t = Math.max(0, t || 0); const m = Math.floor(t / 60); const s = t - m * 60; return m + ':' + s.toFixed(1).padStart(4, '0'); }
function parseTime(str) {
  str = String(str).trim().replace(',', '.');
  if (str.includes(':')) { const p = str.split(':'); return parseFloat(p[0]) * 60 + parseFloat(p[1]); }
  return parseFloat(str);
}
function setStatus(msg) { $('statusbar').textContent = msg; }
function cur() { return currentState.videos.find(v => v.id === activeId); }
function segAt(v, t) {
  for (let i = 0; i < v.segments.length; i++) { const s = v.segments[i]; if (t >= s.start && t < s.end) return i; }
  return v.segments.length - 1;
}

async function api(url, body) {
  const opt = { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body || {}) };
  const res = await fetch(url, opt);
  return res.json();
}

/* ---------- çizim ---------- */
function drawAll() { renderList(); renderStage(); drawTimeline(); drawCurrent(); drawSegList(); }

function renderList() {
  const ul = $('videoList'); ul.innerHTML = '';
  currentState.videos.forEach(v => {
    const li = document.createElement('li');
    li.className = v.id === activeId ? 'active' : '';
    const kept = v.segments.filter(s => s.keep).length;
    li.innerHTML = `<div class="name">${esc(v.name)}</div><small>${fmt(v.duration)} · ${v.segments.length} bölüm, ${kept} tutulan</small>
      <div class="mini"><button data-a="up">↑</button><button data-a="down">↓</button><button class="danger" data-a="del">Kaldır</button></div>`;
    li.onclick = (e) => {
      const a = e.target.dataset && e.target.dataset.a;
      if (a === 'up' || a === 'down') { e.stopPropagation(); moveVideo(v.id, a); }
      else if (a === 'del') { e.stopPropagation(); removeVideo(v.id); }
      else selectVideo(v.id);
    };
    ul.appendChild(li);
  });
}

function renderStage() {
  const v = cur();
  $('playBtn').disabled = !v; $('cutBtn').disabled = !v;
  if (!v) { $('overlay').textContent = 'Soldan bir video ekle ve listeden seç.'; $('overlay').style.display = 'flex'; if (loadedId) { player.removeAttribute('src'); player.load(); loadedId = null; } return; }
  if (loadedId !== v.id) {
    loadedId = v.id; lastIdx = -1;
    $('overlay').style.display = 'none';
    player.src = '/video/' + v.id;
    player.playbackRate = parseFloat($('speed').value);
  }
}

function drawTimeline() {
  const v = cur(); const box = $('segs'); const ruler = $('ruler');
  box.innerHTML = ''; ruler.innerHTML = '';
  if (!v) return;
  const dur = v.duration || 1;
  const ci = segAt(v, player.currentTime || 0);
  v.segments.forEach((seg, idx) => {
    const d = document.createElement('div');
    d.className = 'seg ' + (seg.keep ? 'keep' : 'removed') + (idx === ci ? ' current' : '');
    d.style.left = (seg.start / dur * 100) + '%';
    d.style.width = ((seg.end - seg.start) / dur * 100) + '%';
    d.textContent = (seg.keep ? '' : '✕ ') + (idx + 1) + (seg.mute ? ' 🔇' : '');
    box.appendChild(d);
  });
  const steps = [1,2,5,10,15,30,60,120,300,600,1200,1800,3600];
  let step = steps.find(s => dur / s <= 12) || 3600;
  for (let t = 0; t <= dur + 0.001; t += step) {
    const sp = document.createElement('span'); sp.style.left = (t / dur * 100) + '%'; sp.textContent = fmt(t).replace(/\.0$/, '');
    ruler.appendChild(sp);
    const tick = document.createElement('i'); tick.style.left = (t / dur * 100) + '%'; ruler.appendChild(tick);
  }
}

function drawCurrent() {
  const v = cur(); const p = $('currentPanel');
  if (!v) { p.innerHTML = ''; return; }
  const i = segAt(v, player.currentTime || 0); const s = v.segments[i];
  p.innerHTML = `<b>Şu anki bölüm: ${i + 1}</b> <span>${fmt(s.start)} – ${fmt(s.end)}</span>
    <span class="tag ${s.keep ? 'keep' : 'removed'}">${s.keep ? 'Tutulur' : 'Silinir'}</span>
    ${s.mute ? '<span class="tag mute">🔇 Ses kapalı</span>' : ''}
    <button onclick="toggleKeep(${i})">${s.keep ? 'Sil (Del)' : 'Geri al (Del)'}</button>
    <button onclick="toggleMute(${i})">${s.mute ? 'Sesi aç (M)' : 'Sesi kapat (M)'}</button>
    <button onclick="keepOnly(${i})">Sadece bunu tut</button>
    ${i > 0 ? `<button onclick="joinPrev(${i})">Kesimi kaldır (öncekiyle birleştir)</button>` : ''}`;
}

function drawSegList() {
  const v = cur(); const box = $('segList'); box.innerHTML = '';
  if (!v) return;
  const ci = segAt(v, player.currentTime || 0);
  v.segments.forEach((s, i) => {
    const r = document.createElement('div');
    r.className = 'segrow' + (i === ci ? ' current' : '');
    r.innerHTML = `<b>Bölüm ${i + 1}</b> <span>${fmt(s.start)} – ${fmt(s.end)}</span>
      <span class="tag ${s.keep ? 'keep' : 'removed'}">${s.keep ? 'Tutulur' : 'Silinir'}</span>${s.mute ? '<span class="tag mute">🔇</span>' : ''}
      <button onclick="playSeg(${i})">Oynat</button>
      <button onclick="toggleKeep(${i})">${s.keep ? 'Sil' : 'Geri al'}</button>
      <button onclick="toggleMute(${i})">${s.mute ? 'Sesi aç' : 'Sesi kapat'}</button>
      <button onclick="keepOnly(${i})">Sadece bunu tut</button>`;
    box.appendChild(r);
  });
}

/* ---------- oynatıcı ---------- */
function togglePlay() { if (!cur()) return; if (player.paused) player.play().catch(() => {}); else player.pause(); }
function seekBy(d) { const v = cur(); if (!v) return; player.currentTime = Math.min(Math.max(0, player.currentTime + d), v.duration); }
function playSeg(i) { const v = cur(); if (!v) return; player.currentTime = v.segments[i].start; player.play().catch(() => {}); }
player.addEventListener('play', () => $('playBtn').textContent = '⏸ Durdur');
player.addEventListener('pause', () => $('playBtn').textContent = '▶ Oynat');
player.addEventListener('click', togglePlay);
player.addEventListener('error', async () => {
  const v = cur(); if (!v || triedProxy.has(v.id)) return;
  triedProxy.add(v.id);
  $('overlay').style.display = 'flex';
  $('overlay').textContent = 'Tarayıcı bu videoyu doğrudan oynatamıyor. Önizleme hazırlanıyor, birkaç saniye bekle… (Birleştirme orijinal videodan yapılır, kalite etkilenmez.)';
  const r = await api('/api/make_preview', { id: v.id });
  if (r.ok) { $('overlay').style.display = 'none'; player.src = '/video/' + v.id + '?p=' + Date.now(); }
  else $('overlay').textContent = 'Önizleme hazırlanamadı: ' + (r.error || 'bilinmeyen hata');
});

function loop() {
  const v = cur();
  if (v && loadedId === v.id) {
    const t = player.currentTime || 0;
    $('playhead').style.left = Math.min(100, t / v.duration * 100) + '%';
    $('timeLabel').textContent = fmt(t) + ' / ' + fmt(v.duration);
    const i = segAt(v, t);
    if (i !== lastIdx) { lastIdx = i; drawTimeline(); drawCurrent(); drawSegList(); }
    const seg = v.segments[i];
    player.muted = !!seg.mute;
    if (!player.paused && !seg.keep && $('skipRemoved').checked) {
      const next = v.segments.findIndex((s, j) => j > i && s.keep);
      if (next >= 0) player.currentTime = v.segments[next].start; else player.pause();
    }
  }
  requestAnimationFrame(loop);
}
requestAnimationFrame(loop);

/* zaman çizelgesinde tıkla / sürükle */
let dragging = false, wasPlaying = false;
function seekFromEvent(e) {
  const v = cur(); if (!v) return;
  const rect = $('tl').getBoundingClientRect();
  const x = Math.min(Math.max(0, e.clientX - rect.left), rect.width);
  player.currentTime = (x / rect.width) * v.duration;
}
$('tl').addEventListener('mousedown', (e) => { if (!cur()) return; dragging = true; wasPlaying = !player.paused; player.pause(); seekFromEvent(e); e.preventDefault(); });
window.addEventListener('mousemove', (e) => { if (dragging) seekFromEvent(e); });
window.addEventListener('mouseup', () => { if (dragging) { dragging = false; if (wasPlaying) player.play().catch(() => {}); } });

/* ---------- işlemler ---------- */
async function afterState(data) { currentState = data; lastIdx = -1; drawAll(); }
async function toggleKeep(i) { const v = cur(); if (v) afterState(await api('/api/toggle_keep', { id: v.id, seg_index: i })); }
async function toggleMute(i) { const v = cur(); if (v) afterState(await api('/api/toggle_mute', { id: v.id, seg_index: i })); }
async function keepOnly(i) { const v = cur(); if (v) afterState(await api('/api/keep_only', { id: v.id, seg_index: i })); }
async function joinPrev(i) { const v = cur(); if (v) afterState(await api('/api/join', { id: v.id, seg_index: i })); }

async function splitAt(time) {
  const v = cur(); if (!v) return;
  const before = v.segments.length;
  const data = await api('/api/split', { id: v.id, time });
  await afterState(data);
  const after = cur().segments.length;
  setStatus(after > before ? `✂ ${fmt(time)} noktasından kesildi. Şimdi ${after} bölüm var.` : 'Bu noktada kesilemedi (videonun başı/sonu ya da mevcut bir kesime çok yakın).');
}
function cutNow() { splitAt(player.currentTime); }
function splitFromInput() {
  const v = cur(); if (!v) return;
  const t = parseTime($('splitTime').value);
  if (isNaN(t) || t <= 0 || t >= v.duration) { alert('Geçerli bir saniye gir (0 ile ' + v.duration.toFixed(1) + ' arasında). Örnek: 45 ya da 1:30'); return; }
  player.currentTime = t; splitAt(t);
}

async function refresh() { const res = await fetch('/api/state'); currentState = await res.json(); drawAll(); }
async function addFiles() {
  setStatus('Dosya seçme penceresi açılıyor (başka bir pencerede açılmış olabilir, kontrol et)…');
  const data = await api('/api/add_files');
  if (!data.ok) alert(data.error || 'Hata');
  if (data.state) currentState = data.state;
  if (!activeId && currentState.videos.length) activeId = currentState.videos[currentState.videos.length - 1].id;
  drawAll(); setStatus('Hazır.');
}
async function uploadFiles(fileList) {
  if (!fileList || !fileList.length) return;
  const fd = new FormData(); for (const f of fileList) fd.append('files', f);
  setStatus(fileList.length + ' video yükleniyor, lütfen bekle…');
  try {
    const res = await fetch('/api/upload', { method: 'POST', body: fd });
    const data = await res.json();
    if (data.errors && data.errors.length) alert(data.errors.join('\n'));
    currentState = data.state || currentState;
    if (!activeId && currentState.videos.length) activeId = currentState.videos[currentState.videos.length - 1].id;
    drawAll(); setStatus('Hazır.');
  } catch (e) { alert('Yükleme hatası: ' + e); setStatus('Hazır.'); }
}
async function sortBy(by) { currentState = await api('/api/sort', { by }); drawAll(); }
async function moveVideo(id, direction) { currentState = await api('/api/move', { id, direction }); drawAll(); }
async function removeVideo(id) { currentState = await api('/api/remove', { id }); if (activeId === id) activeId = null; drawAll(); }
function selectVideo(id) { activeId = id; drawAll(); }

async function checkCompat() {
  setStatus('Uyumluluk kontrol ediliyor…');
  const data = await api('/api/check_compat');
  alert(data.report || data.error || 'Bilinmeyen sonuç'); setStatus('Hazır.');
}
async function mergeAll() {
  setStatus('Çıktı konumu seçiliyor…');
  const data = await api('/api/merge');
  if (!data.ok) { alert(data.error || 'Hata'); setStatus('Hazır.'); return; }
  setStatus('Birleştiriliyor, lütfen bekle…');
  const iv = setInterval(async () => {
    const s = await (await fetch('/api/status')).json();
    setStatus(s.message || 'İşlem yapılıyor…');
    if (!s.busy) { clearInterval(iv); alert(s.message || 'Tamamlandı.'); }
  }, 1000);
}

/* sürükle-bırak */
['dragenter', 'dragover'].forEach(evt => document.addEventListener(evt, (e) => { e.preventDefault(); $('dropZone').classList.add('dragover'); }));
['dragleave', 'drop'].forEach(evt => document.addEventListener(evt, (e) => {
  e.preventDefault();
  if (evt === 'drop') uploadFiles(e.dataTransfer && e.dataTransfer.files);
  $('dropZone').classList.remove('dragover');
}));

/* klavye */
document.addEventListener('click', (e) => { if (e.target.tagName === 'BUTTON') e.target.blur(); });
document.addEventListener('keydown', (e) => {
  const tag = (e.target && e.target.tagName) || '';
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const v = cur(); if (!v) return;
  const k = e.key;
  if (e.code === 'Space' || k === ' ') { e.preventDefault(); togglePlay(); }
  else if (e.code === 'KeyS' || k === 's' || k === 'S') { e.preventDefault(); cutNow(); }
  else if (k === 'ArrowLeft') { e.preventDefault(); seekBy(e.shiftKey ? -5 : -1); }
  else if (k === 'ArrowRight') { e.preventDefault(); seekBy(e.shiftKey ? 5 : 1); }
  else if (k === ',') { e.preventDefault(); player.pause(); seekBy(-0.04); }
  else if (k === '.') { e.preventDefault(); player.pause(); seekBy(0.04); }
  else if (k === 'Delete' || k === 'Backspace') { e.preventDefault(); toggleKeep(segAt(v, player.currentTime)); }
  else if (e.code === 'KeyM' || k === 'm' || k === 'M') { e.preventDefault(); toggleMute(segAt(v, player.currentTime)); }
  else if (k === 'Home') { e.preventDefault(); player.currentTime = 0; }
  else if (k === 'End') { e.preventDefault(); player.currentTime = v.duration; }
});

refresh();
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

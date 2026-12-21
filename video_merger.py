"""
Video Birlestirici (Video Merger)
----------------------------------
Windows icin basit bir arayuzle, kayipsiz (re-encode yapmadan) video
birlestirme araci. FFmpeg'in "concat demuxer" + "-c copy" yontemini kullanir.

Ozellikler:
  - Surukle-birak ile video ekleme (tkinterdnd2 gerektirir)
  - "Dosya Ekle" butonu ile klasik dosya secme
  - Isme gore sirala
  - Olusturma tarihine gore sirala
  - Secili dosyayi elle yukari / asagi tasima
  - Birlestirmeden once video ozelliklerini (codec, cozunurluk, fps, pix_fmt,
    ses codec/sample rate/kanal) karsilastirip uyumsuzluk varsa uyarma
  - Cikti dosyasi konumu secme
  - FFmpeg -c copy ile (yeniden encode etmeden) birlestirme
  - Videoyu girilen saniyeden iki bolume ayirma; bolumleri ayri kaydetme
  - Her bolumun sesini bagimsiz kapatma

Gereksinimler (kaynaktan calistirmak icin, .exe kullanan biri icin GEREKMEZ):
  - Python 3.9+
  - ffmpeg ve ffprobe, PATH icinde ya da .exe'nin yaninda bulunmali
  - pip install tkinterdnd2   (surukle-birak icin; yoksa program yine calisir,
    sadece surukle-birak devre disi kalir ve "Dosya Ekle" ile eklenir)

Calistirma (kaynak koddan):
  python video_merger.py

Hazir .exe: bu proje GitHub Actions ile Windows uzerinde otomatik olarak
derlenip FFmpeg gomulu tek bir VideoBirlestirici.exe olarak paketlenir.
Detaylar icin README.md dosyasina bakin.
"""

import json
import os
import subprocess
import sys
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

# ---------------------------------------------------------------------------
# Surukle-birak destegi opsiyonel: tkinterdnd2 kuruluysa kullan, degilse
# programin geri kalani normal calismaya devam etsin.
# ---------------------------------------------------------------------------
DND_AVAILABLE = True
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:
    DND_AVAILABLE = False

VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".mkv", ".avi", ".m4v", ".ts", ".mts",
    ".m2ts", ".wmv", ".flv", ".webm", ".mpg", ".mpeg",
}


def get_tool_path(name):
    """
    ffmpeg/ffprobe icin calistirilabilir yolu bulur.
    Once .exe icine gomulmus (PyInstaller ile paketlenmis) binariye bakar,
    yoksa sistem PATH'indeki komuta guvenir.
    """
    exe_name = name + (".exe" if sys.platform == "win32" else "")
    if getattr(sys, "frozen", False):
        # PyInstaller --onefile calistiginda dosyalar gecici bir klasore
        # (sys._MEIPASS) acilir; --onedir/normal calistirmada exe'nin
        # yaninda olur.
        candidates = [
            os.path.join(getattr(sys, "_MEIPASS", ""), exe_name),
            os.path.join(os.path.dirname(sys.executable), exe_name),
        ]
        for c in candidates:
            if c and os.path.isfile(c):
                return c
    return exe_name  # PATH'te ara


def resource_path_ffmpeg_ok():
    """ffmpeg ve ffprobe'un (gomulu ya da PATH'teki) calisir durumda olup olmadigini kontrol eder."""
    for name in ("ffmpeg", "ffprobe"):
        path = get_tool_path(name)
        try:
            subprocess.run(
                [path, "-version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
        except Exception:
            return False, name
    return True, None


def ffprobe_info(path):
    """ffprobe ile dosyanin video/ses akis bilgilerini JSON olarak dondurur."""
    cmd = [
        get_tool_path("ffprobe"), "-v", "error",
        "-print_format", "json",
        "-show_streams",
        path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe hata verdi: {path}\n{result.stderr}")
    data = json.loads(result.stdout)
    video_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)

    info = {"path": path}
    if video_stream:
        info["v_codec"] = video_stream.get("codec_name")
        info["width"] = video_stream.get("width")
        info["height"] = video_stream.get("height")
        info["pix_fmt"] = video_stream.get("pix_fmt")
        info["fps"] = video_stream.get("r_frame_rate")
    else:
        info["v_codec"] = None
        info["width"] = None
        info["height"] = None
        info["pix_fmt"] = None
        info["fps"] = None

    if audio_stream:
        info["a_codec"] = audio_stream.get("codec_name")
        info["sample_rate"] = audio_stream.get("sample_rate")
        info["channels"] = audio_stream.get("channels")
    else:
        info["a_codec"] = None
        info["sample_rate"] = None
        info["channels"] = None

    return info


def check_compatibility(paths):
    """
    Tum dosyalarin video/ses parametrelerini karsilastirir.
    Donen deger: (uyumlu_mu: bool, rapor_metni: str, detaylar: list[dict])
    """
    details = []
    errors = []
    for p in paths:
        try:
            details.append(ffprobe_info(p))
        except Exception as e:
            errors.append(str(e))

    if errors:
        return False, "Bazi dosyalar okunamadi:\n" + "\n".join(errors), details

    if not details:
        return False, "Karsilastirilacak dosya yok.", details

    ref = details[0]
    mismatches = []
    fields = [
        ("v_codec", "Video codec"),
        ("width", "Genislik"),
        ("height", "Yukseklik"),
        ("pix_fmt", "Piksel formati"),
        ("fps", "FPS"),
        ("a_codec", "Ses codec"),
        ("sample_rate", "Ses sample rate"),
        ("channels", "Ses kanal sayisi"),
    ]

    for f_key, f_label in fields:
        values = {d[f_key] for d in details}
        if len(values) > 1:
            mismatches.append(
                f"- {f_label} farkli: "
                + ", ".join(f"{os.path.basename(d['path'])}={d[f_key]}" for d in details)
            )

    if mismatches:
        report = (
            "UYUMSUZLUK BULUNDU. '-c copy' ile birlestirme sorun cikarabilir "
            "(ses/goruntu kayma, oynatma hatasi, bazi oynaticilarda bozuk cikti vb).\n\n"
            + "\n".join(mismatches)
            + "\n\nDevam etmek isterseniz birlestirme yine de -c copy ile denenecek, "
            "ancak sonucu mutlaka kontrol edin. Guvenli cozum: tum videolari ayni "
            "codec/cozunurluk/fps'e getirecek sekilde yeniden encode etmektir "
            "(bu arac bunu yapmiyor, kasitli olarak sadece kopyalama yapiyor)."
        )
        return False, report, details

    return True, "Tum dosyalar uyumlu gorunuyor. Birlestirmeye hazir.", details


class VideoMergerApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Video Birlestirici (FFmpeg -c copy)")
        self.root.geometry("720x520")
        self.root.minsize(640, 460)

        self.file_paths = []  # sirali dosya listesi

        self._build_ui()

        ok, missing = resource_path_ffmpeg_ok()
        if not ok:
            messagebox.showwarning(
                "FFmpeg bulunamadi",
                f"'{missing}' komutu PATH icinde bulunamadi.\n\n"
                "Lutfen FFmpeg'i kurup PATH'e ekleyin: https://ffmpeg.org/download.html",
            )

    # ------------------------------------------------------------------
    # UI kurulumu
    # ------------------------------------------------------------------
    def _build_ui(self):
        top_frame = ttk.Frame(self.root, padding=10)
        top_frame.pack(fill="both", expand=True)

        # Liste + scrollbar
        list_frame = ttk.Frame(top_frame)
        list_frame.pack(fill="both", expand=True)

        self.listbox = tk.Listbox(list_frame, selectmode="extended", activestyle="dotbox")
        self.listbox.pack(side="left", fill="both", expand=True)

        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.listbox.yview)
        scrollbar.pack(side="right", fill="y")
        self.listbox.config(yscrollcommand=scrollbar.set)

        if DND_AVAILABLE:
            self.listbox.drop_target_register(DND_FILES)
            self.listbox.dnd_bind("<<Drop>>", self._on_drop)
            hint = "Videolari buraya surukleyip birakabilirsiniz, ya da 'Dosya Ekle' kullanin."
        else:
            hint = (
                "Surukle-birak icin 'pip install tkinterdnd2' calistirin. "
                "Simdilik 'Dosya Ekle' butonunu kullanin."
            )
        ttk.Label(top_frame, text=hint, foreground="#555").pack(anchor="w", pady=(6, 0))

        # Sag taraftaki islem butonlari
        btns = ttk.Frame(top_frame)
        btns.pack(fill="x", pady=8)

        ttk.Button(btns, text="Dosya Ekle", command=self._add_files).pack(side="left")
        ttk.Button(btns, text="Sil", command=self._remove_selected).pack(side="left", padx=4)
        ttk.Button(btns, text="Temizle", command=self._clear_all).pack(side="left", padx=4)

        ttk.Separator(btns, orient="vertical").pack(side="left", fill="y", padx=8)

        ttk.Button(btns, text="Isme Gore Sirala", command=self._sort_by_name).pack(side="left")
        ttk.Button(btns, text="Tarihe Gore Sirala", command=self._sort_by_date).pack(side="left", padx=4)

        ttk.Separator(btns, orient="vertical").pack(side="left", fill="y", padx=8)

        ttk.Button(btns, text="Yukari \u2191", command=self._move_up).pack(side="left")
        ttk.Button(btns, text="Asagi \u2193", command=self._move_down).pack(side="left", padx=4)

        # Uyumluluk kontrolu ve birlestirme
        bottom = ttk.Frame(top_frame)
        bottom.pack(fill="x", pady=(4, 0))

        ttk.Button(bottom, text="Uyumlulugu Kontrol Et", command=self._check_compat).pack(side="left")
        ttk.Button(bottom, text="Video Kes / Ses Kapat...", command=self._open_cut_window).pack(side="left", padx=8)
        ttk.Button(bottom, text="Birlestir...", command=self._merge).pack(side="right")

        self.status_var = tk.StringVar(value="Hazir.")
        status_bar = ttk.Label(self.root, textvariable=self.status_var, relief="sunken", anchor="w", padding=4)
        status_bar.pack(fill="x", side="bottom")

    # ------------------------------------------------------------------
    # Dosya listesi islemleri
    # ------------------------------------------------------------------
    def _refresh_listbox(self):
        self.listbox.delete(0, "end")
        for p in self.file_paths:
            self.listbox.insert("end", f"{os.path.basename(p)}    [{p}]")

    def _add_paths(self, paths):
        added = 0
        for p in paths:
            p = p.strip()
            if not p:
                continue
            ext = os.path.splitext(p)[1].lower()
            if ext not in VIDEO_EXTENSIONS:
                continue
            if p not in self.file_paths:
                self.file_paths.append(p)
                added += 1
        self._refresh_listbox()
        self.status_var.set(f"{added} dosya eklendi. Toplam: {len(self.file_paths)}")

    def _add_files(self):
        paths = filedialog.askopenfilenames(
            title="Video Dosyalari Sec",
            filetypes=[("Video dosyalari", " ".join(f"*{e}" for e in VIDEO_EXTENSIONS)), ("Tum dosyalar", "*.*")],
        )
        if paths:
            self._add_paths(paths)

    def _on_drop(self, event):
        # tkinterdnd2, birden fazla dosyayi {path with spaces} formatinda verebilir
        raw = event.data
        paths = self.root.tk.splitlist(raw)
        self._add_paths(paths)

    def _remove_selected(self):
        selected = list(self.listbox.curselection())
        for idx in reversed(selected):
            del self.file_paths[idx]
        self._refresh_listbox()

    def _clear_all(self):
        self.file_paths = []
        self._refresh_listbox()

    def _sort_by_name(self):
        self.file_paths.sort(key=lambda p: os.path.basename(p).lower())
        self._refresh_listbox()
        self.status_var.set("Isme gore siralandi.")

    def _sort_by_date(self):
        def created(p):
            try:
                # Windows'ta getctime gercek olusturma tarihidir.
                return os.path.getctime(p)
            except OSError:
                return 0
        self.file_paths.sort(key=created)
        self._refresh_listbox()
        self.status_var.set("Olusturma tarihine gore siralandi.")

    def _move_up(self):
        selected = list(self.listbox.curselection())
        if not selected or selected[0] == 0:
            return
        for idx in selected:
            self.file_paths[idx - 1], self.file_paths[idx] = self.file_paths[idx], self.file_paths[idx - 1]
        self._refresh_listbox()
        new_sel = [i - 1 for i in selected]
        for i in new_sel:
            self.listbox.selection_set(i)

    def _move_down(self):
        selected = list(self.listbox.curselection())
        if not selected or selected[-1] == len(self.file_paths) - 1:
            return
        for idx in reversed(selected):
            self.file_paths[idx + 1], self.file_paths[idx] = self.file_paths[idx], self.file_paths[idx + 1]
        self._refresh_listbox()
        new_sel = [i + 1 for i in selected]
        for i in new_sel:
            self.listbox.selection_set(i)

    # ------------------------------------------------------------------
    # Uyumluluk kontrolu
    # ------------------------------------------------------------------
    def _check_compat(self):
        if len(self.file_paths) < 2:
            messagebox.showinfo("Bilgi", "Kontrol icin en az 2 video ekleyin.")
            return

        ok, missing = resource_path_ffmpeg_ok()
        if not ok:
            messagebox.showerror("FFmpeg bulunamadi", f"'{missing}' komutu bulunamadi. FFmpeg kurulu mu?")
            return

        self.status_var.set("Uyumluluk kontrol ediliyor...")
        self.root.update_idletasks()

        try:
            compatible, report, _details = check_compatibility(self.file_paths)
        except Exception as e:
            messagebox.showerror("Hata", str(e))
            self.status_var.set("Hata olustu.")
            return

        if compatible:
            messagebox.showinfo("Uyumluluk Kontrolu", report)
        else:
            messagebox.showwarning("Uyumluluk Kontrolu", report)
        self.status_var.set("Uyumluluk kontrolu tamamlandi.")

    # ------------------------------------------------------------------
    # Video kesme ve bolumlerin sesini kapatma
    # ------------------------------------------------------------------
    def _open_cut_window(self):
        ok, missing = resource_path_ffmpeg_ok()
        if not ok:
            messagebox.showerror("FFmpeg bulunamadi", f"'{missing}' komutu bulunamadi.")
            return

        path = filedialog.askopenfilename(
            title="Kesilecek videoyu sec",
            filetypes=[("Video dosyalari", " ".join(f"*{e}" for e in VIDEO_EXTENSIONS)),
                       ("Tum dosyalar", "*.*")]
        )
        if not path:
            return

        try:
            probe = subprocess.run(
                [get_tool_path("ffprobe"), "-v", "error", "-show_entries",
                 "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path],
                capture_output=True, text=True, check=True
            )
            duration = float(probe.stdout.strip())
            if duration <= 0:
                raise ValueError("Video suresi okunamadi.")
        except Exception as e:
            messagebox.showerror("Video okunamadi", f"Video suresi alinamadi:\n{e}")
            return

        win = tk.Toplevel(self.root)
        win.title("Video Kes / Ses Kapat")
        win.geometry("500x390")
        win.resizable(False, False)
        win.transient(self.root)
        win.grab_set()

        frame = ttk.Frame(win, padding=16)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text=f"Dosya: {os.path.basename(path)}",
                  wraplength=455).pack(anchor="w")
        ttk.Label(frame, text=f"Toplam sure: {self._format_duration(duration)}").pack(anchor="w", pady=(4, 14))

        ttk.Label(frame, text="Kesim noktasi (saniye):").pack(anchor="w")
        cut_var = tk.StringVar(value=f"{duration / 2:.3f}".rstrip("0").rstrip("."))
        ttk.Entry(frame, textvariable=cut_var, width=18).pack(anchor="w", pady=(3, 12))
        ttk.Label(frame, text="Ornek: 65 yazarsan video 01:05 noktasindan iki bolume ayrilir.",
                  foreground="#555", wraplength=455).pack(anchor="w", pady=(0, 12))

        ttk.Separator(frame).pack(fill="x", pady=5)
        ttk.Label(frame, text="Kaydedilecek bolumler ve ses ayarlari:",
                  font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(5, 8))

        first_var = tk.BooleanVar(value=True)
        first_mute_var = tk.BooleanVar(value=False)
        second_var = tk.BooleanVar(value=True)
        second_mute_var = tk.BooleanVar(value=False)

        ttk.Checkbutton(frame, text="1. bolumu kaydet (baslangictan kesim noktasina kadar)",
                        variable=first_var).pack(anchor="w")
        ttk.Checkbutton(frame, text="1. bolumun sesini kapat", variable=first_mute_var).pack(anchor="w", padx=(22, 0))
        ttk.Checkbutton(frame, text="2. bolumu kaydet (kesim noktasindan videonun sonuna kadar)",
                        variable=second_var).pack(anchor="w", pady=(5, 0))
        ttk.Checkbutton(frame, text="2. bolumun sesini kapat", variable=second_mute_var).pack(anchor="w", padx=(22, 0))

        ttk.Label(frame, text="Not: Kesim hassasiyeti icin goruntu yeniden kodlanir (H.264, CRF 18). "
                              "Ses aciksa AAC olarak aktarilir. Orijinal dosya degistirilmez.",
                  foreground="#555", wraplength=455).pack(anchor="w", pady=(12, 10))

        def do_cut():
            try:
                cut = float(cut_var.get().replace(",", "."))
            except ValueError:
                messagebox.showerror("Gecersiz deger", "Kesim noktasini saniye olarak girin.", parent=win)
                return
            if not 0 < cut < duration:
                messagebox.showerror("Gecersiz deger",
                                     f"Kesim noktasi 0 ile {duration:.3f} saniye arasinda olmali.", parent=win)
                return
            if not first_var.get() and not second_var.get():
                messagebox.showwarning("Bolum secilmedi", "En az bir bolum secmelisiniz.", parent=win)
                return

            base = filedialog.asksaveasfilename(
                parent=win, title="Cikti dosyalarinin temel adini sec",
                initialfile=os.path.splitext(os.path.basename(path))[0] + "_kesilmis.mp4",
                defaultextension=".mp4",
                filetypes=[("MP4 video", "*.mp4"), ("Tum dosyalar", "*.*")]
            )
            if not base:
                return

            root_name, _ = os.path.splitext(base)
            jobs = []
            if first_var.get():
                jobs.append(("1. bolum", 0.0, cut, first_mute_var.get(), root_name + "_bolum1.mp4"))
            if second_var.get():
                jobs.append(("2. bolum", cut, duration - cut, second_mute_var.get(), root_name + "_bolum2.mp4"))

            # Ayni cikti dosyasinin yanlislikla kaynakla ayni olmasini engelle.
            source_abs = os.path.normcase(os.path.abspath(path))
            for _, _, _, _, output in jobs:
                if os.path.normcase(os.path.abspath(output)) == source_abs:
                    messagebox.showerror("Cikti hatasi", "Cikti dosyasi kaynak videonun uzerine yazamaz.", parent=win)
                    return

            win.config(cursor="watch")
            win.update_idletasks()
            try:
                for label, start, length, mute, output in jobs:
                    cmd = [
                        get_tool_path("ffmpeg"), "-y", "-ss", f"{start:.6f}",
                        "-i", path, "-t", f"{length:.6f}",
                        "-map", "0:v:0"
                    ]
                    if mute:
                        cmd += ["-an"]
                    else:
                        cmd += ["-map", "0:a:0?"]
                    cmd += [
                        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                        "-pix_fmt", "yuv420p"
                    ]
                    if not mute:
                        cmd += ["-c:a", "aac", "-b:a", "192k"]
                    cmd += ["-movflags", "+faststart", output]

                    result = subprocess.run(cmd, capture_output=True, text=True)
                    if result.returncode != 0:
                        raise RuntimeError(f"{label} olusturulamadi:\n{result.stderr[-2500:]}")
            except Exception as e:
                messagebox.showerror("Kesme hatasi", str(e), parent=win)
                self.status_var.set("Video kesme basarisiz.")
                return
            finally:
                win.config(cursor="")

            outputs = "\n".join(job[4] for job in jobs)
            messagebox.showinfo("Tamamlandi", f"Secilen bolumler olusturuldu:\n\n{outputs}", parent=win)
            self.status_var.set("Video kesme tamamlandi.")
            win.destroy()

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(4, 0))
        ttk.Button(buttons, text="Vazgec", command=win.destroy).pack(side="right")
        ttk.Button(buttons, text="Kes ve Kaydet", command=do_cut).pack(side="right", padx=8)

    @staticmethod
    def _format_duration(seconds):
        total = int(seconds)
        hours, remainder = divmod(total, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours:
            return f"{hours:02d}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"

    # ------------------------------------------------------------------
    # Birlestirme
    # ------------------------------------------------------------------
    def _merge(self):
        if len(self.file_paths) < 2:
            messagebox.showinfo("Bilgi", "Birlestirmek icin en az 2 video ekleyin.")
            return

        ok, missing = resource_path_ffmpeg_ok()
        if not ok:
            messagebox.showerror("FFmpeg bulunamadi", f"'{missing}' komutu bulunamadi. FFmpeg kurulu mu?")
            return

        # Once uyumluluk kontrolu yapip kullaniciyi bilgilendir, devam etmesini sor.
        try:
            compatible, report, _details = check_compatibility(self.file_paths)
        except Exception as e:
            messagebox.showerror("Hata", str(e))
            return

        if not compatible:
            proceed = messagebox.askyesno(
                "Uyumsuzluk Bulundu",
                report + "\n\nYine de -c copy ile birlestirmeyi denemek istiyor musunuz?",
            )
            if not proceed:
                return

        # Cikti dosyasi konumu
        first_ext = os.path.splitext(self.file_paths[0])[1] or ".mp4"
        output_path = filedialog.asksaveasfilename(
            title="Cikti Dosyasini Sec",
            defaultextension=first_ext,
            filetypes=[("Video dosyasi", f"*{first_ext}"), ("Tum dosyalar", "*.*")],
        )
        if not output_path:
            return

        # FFmpeg concat demuxer icin gecici liste dosyasi olustur
        list_file_path = os.path.join(os.path.dirname(output_path) or ".", "_video_merger_list.txt")
        try:
            with open(list_file_path, "w", encoding="utf-8") as f:
                for p in self.file_paths:
                    escaped = p.replace("\\", "/").replace("'", "'\\''")
                    f.write(f"file '{escaped}'\n")
        except OSError as e:
            messagebox.showerror("Hata", f"Gecici liste dosyasi olusturulamadi:\n{e}")
            return

        cmd = [
            get_tool_path("ffmpeg"), "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", list_file_path,
            "-c", "copy",
            output_path,
        ]

        self.status_var.set("Birlestiriliyor, lutfen bekleyin...")
        self.root.update_idletasks()

        try:
            result = subprocess.run(cmd, capture_output=True, text=True)
        finally:
            try:
                os.remove(list_file_path)
            except OSError:
                pass

        if result.returncode != 0:
            messagebox.showerror(
                "FFmpeg Hatasi",
                "Birlestirme basarisiz oldu.\n\n" + result.stderr[-2000:],
            )
            self.status_var.set("Birlestirme basarisiz.")
            return

        messagebox.showinfo("Basarili", f"Birlestirme tamamlandi:\n{output_path}")
        self.status_var.set(f"Tamamlandi: {output_path}")


def main():
    if DND_AVAILABLE:
        root = TkinterDnD.Tk()
    else:
        root = tk.Tk()

    style = ttk.Style()
    try:
        style.theme_use("vista" if sys.platform == "win32" else style.theme_use())
    except tk.TclError:
        pass

    app = VideoMergerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

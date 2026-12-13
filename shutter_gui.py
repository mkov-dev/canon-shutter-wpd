"""Canon Shutter Count — simple GUI for photographers.

Double-click, press Read, see the shutter count. Wraps canon_shutter_wpd.py.
Build: pyinstaller --onefile --windowed --name CanonShutterCount shutter_gui.py
"""
import ctypes
import json
import os
import queue
import tempfile
import threading
import tkinter as tk
from tkinter import ttk

import canon_shutter_wpd as core

LOG_PATH = os.path.join(tempfile.gettempdir(), "canon-shutter-wpd.log")
LANG_PATH = os.path.join(tempfile.gettempdir(), "canon-shutter-wpd-lang.txt")


def default_lang():
    try:
        saved = open(LANG_PATH, encoding="utf-8").read().strip()
        if saved in ("ru", "en"):
            return saved
    except OSError:
        pass
    try:
        # primary language of the Windows UI: 0x19 = Russian
        return "ru" if (ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0xFF) == 0x19 else "en"
    except Exception:
        return "en"

STR = {
    "en": {
        "title": "Canon Shutter Count",
        "read": "Read shutter count",
        "reading": "Reading camera...",
        "copy": "Copy report",
        "copied": "Copied!",
        "hint": "Camera: USB connected, powered ON, Wi-Fi OFF. Close EOS Utility first. "
                "Newer bodies (250D, 850D, 90D, EOS R...) report rounded to 1000 — the true value is in the shown range.",
        "no_camera": "No Canon camera found.\nConnect it via USB, turn it on, disable its Wi-Fi and close EOS Utility, then press Read.\nIf it was connected but disappeared, it fell asleep: wake it (half-press the shutter) or set Auto power off to Disable in the camera menu.",
        "model": "Model",
        "firmware": "Firmware",
        "total_exact": "Shutter count (exact)",
        "total": "Total releases",
        "mech": "Mechanical shutter",
        "range": "true value {lo}-{hi}, rounded up to 1000",
        "raw": "Raw counters",
        "error": "ERROR",
        "note": "Note",
        "warning": "WARNING: event mode was not restored",
        "done": "Done.",
    },
    "ru": {
        "title": "Пробег затвора Canon",
        "read": "Считать пробег",
        "reading": "Чтение камеры...",
        "copy": "Копировать отчёт",
        "copied": "Скопировано!",
        "hint": "Камера: подключена по USB, включена, Wi-Fi выключен. EOS Utility заранее закройте. "
                "Новые модели (250D, 850D, 90D, EOS R...) отдают пробег с округлением до 1000 — истинное значение в указанном диапазоне.",
        "no_camera": "Камера Canon не найдена.\nПодключите её по USB, включите, выключите на ней Wi-Fi, закройте EOS Utility и нажмите «Считать пробег».\nЕсли камера была подключена, но пропала — она уснула: разбудите её (полунажатие спуска) или отключите автоотключение питания в меню камеры.",
        "model": "Модель",
        "firmware": "Прошивка",
        "total_exact": "Пробег затвора (точно)",
        "total": "Всего срабатываний",
        "mech": "Механический затвор",
        "range": "истинное значение {lo}-{hi}, округлено вверх до 1000",
        "raw": "Сырые счётчики",
        "error": "ОШИБКА",
        "note": "Примечание",
        "warning": "ПРЕДУПРЕЖДЕНИЕ: режим событий не восстановлен",
        "done": "Готово.",
    },
}


def format_report(r, t):
    lines = []
    if "error" in r:
        lines.append(f"{t['error']}: {r['error']}")
    else:
        lines.append(f"{t['model']}: {r.get('model')}  ({t['firmware']}: {r.get('firmware')})")
        if r.get("source") == "0xD1AC":
            lines.append(f"{t['total_exact']}: {r['total']}")
        elif r.get("source") == "0xD167":
            total, mech = r.get("total"), r.get("mechanical")
            if r.get("precision") == "thousands":
                total_lo, total_hi = core.rounded_range(total)
                lines.append(f"{t['total']}: {total}  ({t['range'].format(lo=total_lo, hi=total_hi)})")
                if mech is not None:
                    mech_lo, mech_hi = core.rounded_range(mech)
                    lines.append(f"{t['mech']}: {mech}  ({t['range'].format(lo=mech_lo, hi=mech_hi)})")
            else:
                lines.append(f"{t['raw']}: {r.get('raw_words')}")
        else:
            lines.append(json.dumps(r, ensure_ascii=False))
    if r.get("event_mode_restore_error"):
        lines.append(f"{t['warning']}: {r['event_mode_restore_error']}")
    return "\n".join(lines)


class App:
    def __init__(self, root):
        self.root = root
        self.lang = default_lang()
        self.q = queue.Queue()
        self.last_results = None
        self.busy = False
        self.copied_recently = False

        root.title(self.t()["title"])
        root.geometry("640x430")
        root.minsize(520, 360)
        top = ttk.Frame(root, padding=10)
        top.pack(fill="x")
        self.read_btn = ttk.Button(top, text=self.t()["read"], command=self.start_read)
        self.read_btn.pack(side="left")
        self.copy_btn = ttk.Button(top, text=self.t()["copy"], command=self.copy, state="disabled")
        self.copy_btn.pack(side="left", padx=8)
        self.lang_box = ttk.Combobox(top, values=["Русский", "English"], width=9, state="readonly")
        self.lang_box.set("Русский" if self.lang == "ru" else "English")
        self.lang_box.pack(side="right")
        self.lang_box.bind("<<ComboboxSelected>>", self.on_lang)
        self.status = ttk.Label(top, text="")
        self.status.pack(side="right", padx=8)

        self.text = tk.Text(root, wrap="word", height=12, font=("Segoe UI", 11))
        self.text.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        self.text.configure(state="disabled")
        self.hint = tk.Label(root, text=self.t()["hint"], justify="left", anchor="w",
                             fg="#555", wraplength=600)
        self.hint.pack(fill="x", padx=10, pady=(0, 10))
        root.bind("<Configure>", self.on_resize)
        root.after(200, self.poll)
        root.after(300, self.start_read)

    def t(self):
        return STR[self.lang]

    def on_resize(self, event):
        if event.widget is self.root:
            self.hint.configure(wraplength=max(200, event.width - 24))

    def on_lang(self, _event=None):
        self.lang = "ru" if self.lang_box.get() == "Русский" else "en"
        try:
            with open(LANG_PATH, "w", encoding="utf-8") as f:
                f.write(self.lang)
        except OSError:
            pass
        t = self.t()
        self.root.title(t["title"])
        self.read_btn.config(text=t["read"])
        self.copy_btn.config(text=t["copied"] if self.copied_recently else t["copy"])
        self.hint.config(text=t["hint"])
        if not self.busy:
            self.status.config(text=t["done"] if self.last_results else "")
        if self.last_results is not None:
            self.show(self.render(self.last_results))

    def render(self, results):
        t = self.t()
        return "\n\n".join(
            t["no_camera"] if r.get("error") == "NO_CAMERA" else format_report(r, t)
            for r in results)

    def show(self, text):
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", text)
        self.text.configure(state="disabled")

    def start_read(self):
        if self.busy:
            return
        self.busy = True
        self.read_btn.config(state="disabled")
        self.status.config(text=self.t()["reading"])
        threading.Thread(target=self.worker, daemon=True).start()

    def worker(self):
        import comtypes
        co_ok = False
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            co_ok = True
        except OSError:
            pass  # already initialized on this thread
        results = []
        try:
            devices = core.list_canon_devices()
            if not devices:
                results = [{"error": "NO_CAMERA"}]
            for pnp in devices:
                try:
                    results.append(core.read_camera(pnp))
                except Exception as e:
                    results.append({"error": f"{type(e).__name__}: {e}"})
        except Exception as e:
            results = [{"error": f"{type(e).__name__}: {e}"}]
        finally:
            if co_ok:
                comtypes.CoUninitialize()
        try:
            with open(LOG_PATH, "w", encoding="utf-8") as f:
                json.dump(results, f, indent=2, ensure_ascii=False)
        except OSError:
            pass
        self.q.put(results)

    def poll(self):
        try:
            results = self.q.get_nowait()
        except queue.Empty:
            results = None
        if results is not None:
            self.last_results = results
            self.show(self.render(results))
            self.status.config(text=self.t()["done"])
            self.read_btn.config(state="normal")
            self.copy_btn.config(state="normal")
            self.busy = False
        # keep polling forever: stopping after the first result would freeze
        # every later read (result sits in the queue, button stays disabled)
        self.root.after(150, self.poll)

    def copy(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.render(self.last_results or []))
        self.copy_btn.config(text=self.t()["copied"])
        self.copied_recently = True
        self.root.after(1500, self.reset_copy)

    def reset_copy(self):
        self.copied_recently = False
        self.copy_btn.config(text=self.t()["copy"])


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()

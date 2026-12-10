"""Folder Mover — move heavy folders to another drive and leave a junction behind."""
import os, sys, json, time, shutil, ctypes, threading, queue, subprocess
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
    HAVE_DND = True
except Exception:
    HAVE_DND = False

VERSION = "1.0.1"
APP = "FolderMover"
OLD_SUFFIX = ".fm_old"
RESTORE_SUFFIX = ".fm_restore"
CNW = 0x08000000  # CREATE_NO_WINDOW

BG, PANEL, FG, DIM, ACCENT = "#17181b", "#202226", "#e4e4e4", "#8b8d93", "#ff8a3d"


class UserError(Exception):
    pass


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- helpers
def fmt(n):
    if n is None:
        return "—"
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def is_reparse(p):
    try:
        a = ctypes.windll.kernel32.GetFileAttributesW(p)
        return a != -1 and bool(a & 0x400)
    except Exception:
        return os.path.islink(p)


def stats(p):
    """(bytes, files, has_nested_links). Nested links are not followed."""
    total = files = 0
    nested = False
    for root, dirs, fs in os.walk(p):
        keep = []
        for d in dirs:
            if is_reparse(os.path.join(root, d)):
                nested = True
            else:
                keep.append(d)
        dirs[:] = keep
        for f in fs:
            fp = os.path.join(root, f)
            if is_reparse(fp):
                nested = True
                continue
            try:
                total += os.path.getsize(fp)
                files += 1
            except OSError:
                pass
    return total, files, nested


def dir_size(p):
    t = 0
    for root, _, fs in os.walk(p):
        for f in fs:
            try:
                t += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return t


def rmtree_safe(p):
    def _h(func, path, exc):
        try:
            os.chmod(path, 0o700)
            func(path)
        except Exception:
            pass
    shutil.rmtree(p, onerror=_h)


def protected(p):
    p = os.path.normcase(os.path.abspath(p)).rstrip("\\")
    if len(p) <= 2:
        return True
    for var in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)"):
        v = os.environ.get(var)
        if v:
            v = os.path.normcase(v)
            if p == v or p.startswith(v + "\\"):
                return True
    pd = os.environ.get("ProgramData")  # only the folder itself is protected, not its subfolders
    if pd and p == os.path.normcase(pd):
        return True
    home = os.path.normcase(os.path.expanduser("~"))
    bad = {home, os.path.dirname(home), os.path.join(home, "appdata"),
           os.path.join(home, "appdata", "local"), os.path.join(home, "appdata", "roaming")}
    return p in bad


def drive(p):
    return os.path.splitdrive(os.path.abspath(p))[0].lower()


def history_path():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    d = os.path.join(base, APP)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "moves.json")


def load_history():
    try:
        with open(history_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_history(h):
    try:
        with open(history_path(), "w", encoding="utf-8") as f:
            json.dump(h, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def robocopy(src, dst, total, progress, cancel):
    cmd = ["robocopy", src, dst, "/E", "/COPY:DAT", "/DCOPY:DAT", "/R:2", "/W:2",
           "/MT:8", "/XJ", "/NFL", "/NDL", "/NJH", "/NJS", "/NP"]
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=CNW)
    last = 0
    while p.poll() is None:
        if cancel.is_set():
            p.terminate()
            p.wait()
            raise Cancelled()
        now = time.time()
        if now - last > 1.0:
            last = now
            if total:
                progress(min(0.99, dir_size(dst) / total))
        time.sleep(0.2)
    if p.returncode >= 8:
        raise RuntimeError(f"robocopy failed (code {p.returncode})")


def verify(a, b):
    sa, fa, _ = stats(a)
    sb, fb, _ = stats(b)
    if (sa, fa) != (sb, fb):
        raise RuntimeError(f"verification failed: {fa} files / {fmt(sa)} vs {fb} files / {fmt(sb)}")


# ---------------------------------------------------------------- core ops
def move_one(src, dest_parent, delete_old, progress, status, log, cancel):
    src = os.path.normpath(src)
    dest_parent = os.path.normpath(dest_parent)
    name = os.path.basename(src)
    dst = os.path.join(dest_parent, name)
    old = src + OLD_SUFFIX

    status("Checking…")
    if not os.path.isdir(src):
        raise UserError("Folder does not exist")
    if is_reparse(src):
        raise UserError("Already a link/junction")
    if protected(src):
        raise UserError("System or protected folder — refused")
    if "onedrive" in src.lower():
        raise UserError("OneDrive folder — junctions and sync don't mix")
    if not os.path.isdir(dest_parent):
        raise UserError("Destination folder does not exist")
    if os.path.exists(dst):
        raise UserError(f"Destination already has “{name}”")
    if os.path.exists(old):
        raise UserError(f"Leftover “{os.path.basename(old)}” exists — delete it first")
    if os.path.normcase(dst).startswith(os.path.normcase(src) + "\\"):
        raise UserError("Destination is inside the source folder")
    if drive(src) == drive(dest_parent):
        raise UserError("Source and destination are on the same drive")

    size, files, nested = stats(src)
    if nested:
        raise UserError("Contains nested links/junctions — not supported")
    free = shutil.disk_usage(dest_parent).free
    if free < size + 100 * 1024 * 1024:
        raise UserError(f"Not enough space ({fmt(free)} free, need {fmt(size)})")

    # lock test: if a program holds the folder, rename fails now (cheap) instead of after the copy
    try:
        os.rename(src, old)
        os.rename(old, src)
    except OSError:
        raise UserError("Folder is in use or access denied — close programs using it, or run as administrator")

    status("Copying…")
    log(f"Copying {src} → {dst} ({fmt(size)}, {files} files)")
    try:
        robocopy(src, dst, size, progress, cancel)
        status("Verifying…")
        verify(src, dst)
    except BaseException:
        if os.path.isdir(dst):
            rmtree_safe(dst)
        raise

    status("Linking…")
    try:
        os.rename(src, old)
    except OSError:
        rmtree_safe(dst)
        raise UserError("Folder became busy before the swap — copy removed, nothing changed")
    r = subprocess.run(["cmd", "/c", "mklink", "/J", src, dst], capture_output=True,
                       text=True, creationflags=CNW)
    ok = r.returncode == 0 and is_reparse(src)
    if ok:
        try:
            os.listdir(src)
        except OSError:
            ok = False
    if not ok:
        try:
            if os.path.exists(src):
                os.rmdir(src)
        except OSError:
            pass
        os.rename(old, src)
        rmtree_safe(dst)
        raise RuntimeError("Could not create junction — everything rolled back")

    kept = old
    if delete_old:
        status("Deleting original…")
        rmtree_safe(old)
        kept = None if not os.path.exists(old) else old
    log(f"Done: {name}")
    progress(1.0)
    return {"src": src, "dst": dst, "old": kept}


def restore_one(rec, progress, status, log, cancel):
    src, dst, old = rec["src"], rec["dst"], rec.get("old")
    tmp = src + RESTORE_SUFFIX
    if not os.path.isdir(dst):
        raise UserError("Moved copy is missing — cannot restore")
    if not is_reparse(src):
        raise UserError("Original path is not a junction anymore")
    if os.path.exists(tmp):
        raise UserError(f"Leftover “{os.path.basename(tmp)}” exists — delete it first")
    size, _, nested = stats(dst)
    if nested:
        raise UserError("Contains nested links/junctions — not supported")
    free = shutil.disk_usage(os.path.dirname(src)).free
    if free < size + 100 * 1024 * 1024:
        raise UserError(f"Not enough space on original drive ({fmt(free)} free)")

    status("Copying back…")
    log(f"Restoring {dst} → {src}")
    try:
        robocopy(dst, tmp, size, progress, cancel)
        status("Verifying…")
        verify(dst, tmp)
    except BaseException:
        if os.path.isdir(tmp):
            rmtree_safe(tmp)
        raise
    status("Swapping…")
    try:
        os.rmdir(src)  # removes only the junction itself
        os.rename(tmp, src)
    except OSError as e:
        raise RuntimeError(f"Swap failed: {e}")
    rmtree_safe(dst)
    if old and os.path.isdir(old):
        rmtree_safe(old)
    log(f"Restored: {os.path.basename(src)}")
    progress(1.0)


# ---------------------------------------------------------------- UI
class App:
    def __init__(self):
        self.root = TkinterDnD.Tk() if HAVE_DND else tk.Tk()
        self.root.title(f"Folder Mover  v{VERSION}")
        self.root.geometry("860x600")
        self.root.minsize(720, 480)
        self.root.configure(bg=BG)
        self.q = queue.Queue()
        self.cancel = threading.Event()
        self.busy = False
        self.items = {}  # iid -> dict(src,kind,rec)
        self.hist = load_history()
        self.dest = tk.StringVar()
        self.delete_old = tk.BooleanVar(value=False)
        self.make_style()
        self.build()
        for rec in self.hist:
            self.add_row(rec["src"], "moved", rec)
        self.root.after(100, self.pump)

    def make_style(self):
        s = ttk.Style()
        s.theme_use("clam")
        s.configure(".", background=BG, foreground=FG, fieldbackground=PANEL, bordercolor=PANEL,
                    lightcolor=PANEL, darkcolor=PANEL, troughcolor=PANEL, font=("Segoe UI", 10))
        s.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                    rowheight=28, borderwidth=0)
        s.configure("Treeview.Heading", background=BG, foreground=DIM, borderwidth=0,
                    font=("Segoe UI", 9))
        s.map("Treeview", background=[("selected", "#33302c")], foreground=[("selected", ACCENT)])
        s.configure("TButton", background=PANEL, foreground=FG, padding=(12, 6), borderwidth=0)
        s.map("TButton", background=[("active", "#2a2c31"), ("disabled", BG)],
              foreground=[("disabled", "#55575c")])
        s.configure("Accent.TButton", background=ACCENT, foreground="#1a1a1a")
        s.map("Accent.TButton", background=[("active", "#ff9d5c"), ("disabled", "#4a3322")],
              foreground=[("disabled", "#8a7a6a")])
        s.configure("TEntry", padding=6, insertcolor=FG)
        s.configure("TCheckbutton", background=BG, foreground=FG)
        s.map("TCheckbutton", background=[("active", BG)])
        s.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=PANEL, borderwidth=0)

    def build(self):
        r = self.root
        top = ttk.Frame(r)
        top.pack(fill="both", expand=True, padx=16, pady=(14, 6))
        hint = "Drop folders here" if HAVE_DND else "Add folders"
        ttk.Label(top, text=f"{hint} — then choose a destination and press Move",
                  foreground=DIM).pack(anchor="w", pady=(0, 6))
        box = ttk.Frame(top)
        box.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(box, columns=("size", "status"), selectmode="extended")
        self.tree.heading("#0", text="Folder", anchor="w")
        self.tree.heading("size", text="Size", anchor="w")
        self.tree.heading("status", text="Status", anchor="w")
        self.tree.column("#0", width=380)
        self.tree.column("size", width=90, stretch=False)
        self.tree.column("status", width=300)
        sb = ttk.Scrollbar(box, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        if HAVE_DND:
            self.tree.drop_target_register(DND_FILES)
            self.tree.dnd_bind("<<Drop>>", self.on_drop)

        row = ttk.Frame(top)
        row.pack(fill="x", pady=(8, 0))
        ttk.Button(row, text="Add folder", command=self.add_dialog).pack(side="left")
        ttk.Button(row, text="Remove selected", command=self.remove_sel).pack(side="left", padx=6)
        ttk.Button(row, text="Restore selected", command=self.restore_sel).pack(side="left")
        ttk.Button(row, text="Delete kept originals", command=self.clean_sel).pack(side="left", padx=6)

        dest = ttk.Frame(r)
        dest.pack(fill="x", padx=16, pady=6)
        ttk.Label(dest, text="Move to", foreground=DIM).pack(side="left")
        ttk.Entry(dest, textvariable=self.dest).pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(dest, text="Browse", command=self.pick_dest).pack(side="left")

        opt = ttk.Frame(r)
        opt.pack(fill="x", padx=16)
        ttk.Checkbutton(opt, text="Delete the original right after a verified copy (otherwise it is kept as “.fm_old”)",
                        variable=self.delete_old).pack(side="left")

        act = ttk.Frame(r)
        act.pack(fill="x", padx=16, pady=8)
        self.btn_move = ttk.Button(act, text="Move", style="Accent.TButton", command=self.start_move)
        self.btn_move.pack(side="left")
        self.btn_cancel = ttk.Button(act, text="Cancel", command=self.cancel.set, state="disabled")
        self.btn_cancel.pack(side="left", padx=6)
        self.bar = ttk.Progressbar(act, maximum=1.0)
        self.bar.pack(side="left", fill="x", expand=True, padx=10)

        self.logbox = tk.Text(r, height=6, bg=PANEL, fg=DIM, relief="flat", borderwidth=0,
                              font=("Consolas", 9), state="disabled")
        self.logbox.pack(fill="x", padx=16, pady=(0, 14))

    # -- rows
    def add_row(self, path, kind, rec=None):
        path = os.path.normpath(path)
        for it in self.items.values():
            if os.path.normcase(it["src"]) == os.path.normcase(path):
                return None
        if kind == "moved":
            status = f"Moved → {rec['dst']}" + ("  (original kept)" if rec.get("old") else "")
        else:
            status = "Ready"
        iid = self.tree.insert("", "end", text=path, values=("…" if kind == "pending" else "—", status))
        self.items[iid] = {"src": path, "kind": kind, "rec": rec}
        if kind == "pending":
            threading.Thread(target=self.size_job, args=(iid, path), daemon=True).start()
        return iid

    def size_job(self, iid, path):
        try:
            self.q.put(("size", iid, stats(path)[0]))
        except Exception:
            self.q.put(("size", iid, None))

    def on_drop(self, e):
        for p in self.root.tk.splitlist(e.data):
            if os.path.isdir(p):
                self.add_row(p, "pending")

    def add_dialog(self):
        p = filedialog.askdirectory(title="Choose a folder to move")
        if p:
            self.add_row(os.path.normpath(p), "pending")

    def pick_dest(self):
        p = filedialog.askdirectory(title="Choose the destination folder")
        if p:
            self.dest.set(os.path.normpath(p))

    def remove_sel(self):
        for iid in self.tree.selection():
            if self.items[iid]["kind"] == "pending":
                self.tree.delete(iid)
                del self.items[iid]

    # -- log / state
    def log(self, text):
        self.q.put(("log", text))

    def set_busy(self, b):
        self.busy = b
        self.btn_move.config(state="disabled" if b else "normal")
        self.btn_cancel.config(state="normal" if b else "disabled")
        if b:
            self.cancel.clear()

    # -- actions
    def start_move(self):
        if self.busy:
            return
        todo = [i for i, it in self.items.items() if it["kind"] == "pending"]
        dest = self.dest.get().strip()
        if not todo:
            return messagebox.showinfo("Folder Mover", "Add at least one folder first.")
        if not dest:
            return messagebox.showinfo("Folder Mover", "Choose a destination folder first.")
        if not messagebox.askyesno("Folder Mover",
                f"Move {len(todo)} folder(s) to\n{dest}\n\nA junction will be left in each old location. Continue?"):
            return
        self.set_busy(True)
        d = self.delete_old.get()
        threading.Thread(target=self.move_job, args=(todo, dest, d), daemon=True).start()

    def move_job(self, todo, dest, delete_old):
        try:
            for n, iid in enumerate(todo, 1):
                src = self.items[iid]["src"]
                st = lambda t, i=iid, n=n: self.q.put(("status", i, f"[{n}/{len(todo)}] {t}"))
                pr = lambda f: self.q.put(("progress", f))
                self.q.put(("progress", 0))
                try:
                    rec = move_one(src, dest, delete_old, pr, st, self.log, self.cancel)
                    self.q.put(("moved", iid, rec))
                except Cancelled:
                    self.q.put(("status", iid, "Cancelled — nothing changed"))
                    break
                except UserError as e:
                    self.q.put(("status", iid, f"Skipped: {e}"))
                    self.log(f"{os.path.basename(src)}: {e}")
                except Exception as e:
                    self.q.put(("status", iid, f"Error: {e}"))
                    self.log(f"{os.path.basename(src)}: {e}")
        finally:
            self.q.put(("idle",))

    def restore_sel(self):
        if self.busy:
            return
        sel = [i for i in self.tree.selection() if self.items[i]["kind"] == "moved"]
        if not sel:
            return messagebox.showinfo("Folder Mover", "Select one or more moved folders to restore.")
        if not messagebox.askyesno("Folder Mover",
                f"Restore {len(sel)} folder(s) back to their original place?\nThe moved copy will be deleted after a verified copy back."):
            return
        self.set_busy(True)
        threading.Thread(target=self.restore_job, args=(sel,), daemon=True).start()

    def restore_job(self, sel):
        try:
            for n, iid in enumerate(sel, 1):
                rec = self.items[iid]["rec"]
                st = lambda t, i=iid, n=n: self.q.put(("status", i, f"[{n}/{len(sel)}] {t}"))
                pr = lambda f: self.q.put(("progress", f))
                self.q.put(("progress", 0))
                try:
                    restore_one(rec, pr, st, self.log, self.cancel)
                    self.q.put(("restored", iid))
                except Cancelled:
                    self.q.put(("status", iid, "Cancelled — still a junction"))
                    break
                except UserError as e:
                    self.q.put(("status", iid, f"Skipped: {e}"))
                except Exception as e:
                    self.q.put(("status", iid, f"Error: {e}"))
                    self.log(f"{os.path.basename(rec['src'])}: {e}")
        finally:
            self.q.put(("idle",))

    def clean_sel(self):
        if self.busy:
            return
        sel = [i for i in self.tree.selection()
               if self.items[i]["kind"] == "moved" and self.items[i]["rec"].get("old")
               and os.path.isdir(self.items[i]["rec"]["old"])]
        if not sel:
            return messagebox.showinfo("Folder Mover", "No kept originals in the selection.")
        if not messagebox.askyesno("Folder Mover",
                f"Permanently delete {len(sel)} kept original folder(s)?\nOnly do this once you've checked the moved copies work."):
            return
        self.set_busy(True)

        def job():
            try:
                for iid in sel:
                    rec = self.items[iid]["rec"]
                    self.q.put(("status", iid, "Deleting original…"))
                    rmtree_safe(rec["old"])
                    rec["old"] = None
                    self.q.put(("cleaned", iid))
            finally:
                self.q.put(("idle",))
        threading.Thread(target=job, daemon=True).start()

    # -- queue pump
    def pump(self):
        try:
            while True:
                m = self.q.get_nowait()
                k = m[0]
                if k == "log":
                    self.logbox.config(state="normal")
                    self.logbox.insert("end", m[1] + "\n")
                    self.logbox.see("end")
                    self.logbox.config(state="disabled")
                elif k == "progress":
                    self.bar["value"] = m[1]
                elif k == "size":
                    if m[1] in self.items:
                        self.tree.set(m[1], "size", fmt(m[2]))
                elif k == "status":
                    self.tree.set(m[1], "status", m[2])
                elif k == "moved":
                    rec = m[2]
                    self.hist.append(rec)
                    save_history(self.hist)
                    it = self.items[m[1]]
                    it["kind"], it["rec"] = "moved", rec
                    self.tree.set(m[1], "status", f"Moved → {rec['dst']}" +
                                  ("  (original kept)" if rec.get("old") else ""))
                elif k == "cleaned":
                    rec = self.items[m[1]]["rec"]
                    for h in self.hist:
                        if h["src"] == rec["src"]:
                            h["old"] = None
                    save_history(self.hist)
                    self.tree.set(m[1], "status", f"Moved → {rec['dst']}")
                elif k == "restored":
                    rec = self.items[m[1]]["rec"]
                    self.hist = [h for h in self.hist if h["src"] != rec["src"]]
                    save_history(self.hist)
                    self.tree.delete(m[1])
                    del self.items[m[1]]
                elif k == "idle":
                    self.set_busy(False)
        except queue.Empty:
            pass
        self.root.after(100, self.pump)

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()

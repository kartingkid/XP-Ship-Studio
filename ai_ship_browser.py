#!/usr/bin/env python3
"""AI Ship Browser: find FSX AI ship images and view them as a thumbnail grid.
Requires Pillow:  pip install pillow
"""
import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk, messagebox

from fsx_vessel_resolver import discover_gallery, GalleryItem, IMAGE_DIRECTORIES
from fsx_image_associations import AssociationStore, LinkState
from fsx_thumbnail_catalogue import ThumbnailStore, CatalogueItem, discover_catalogue

from PIL import Image, ImageOps, ImageTk

CONFIG = Path.home() / ".ai_ship_browser.json"
ASSOCIATIONS = Path.home() / ".ai_ship_browser_associations.json"
PAGE = 100
TYPES = {"PNG": (".png",), "JPG": (".jpg", ".jpeg"), "BMP": (".bmp",), "DDS": (".dds",)}


def vessel_name(p: Path) -> str:
    """Use the vessel folder if the file sits in a texture folder."""
    if p.parent.name.lower().startswith("texture"):
        return f"{p.parent.parent.name} / {p.stem}"
    return f"{p.parent.name} / {p.stem}"


def load_image(path: Path, size: int, flip: bool):
    with Image.open(path) as im:
        im.load()
        if flip and path.suffix.lower() in (".dds", ".bmp"):
            im = ImageOps.flip(im)
        if path.suffix.lower() == ".png":
            im = im.convert("RGBA")
            bg = Image.new("RGBA", im.size, (90, 100, 110, 255))
            im = Image.alpha_composite(bg, im)
        im = im.convert("RGB")  # FSX DDS/BMP alpha is shine, not transparency
        im.thumbnail((size, size))
        return im


def open_folder(path: Path):
    if sys.platform.startswith("win"):
        subprocess.Popen(["explorer", "/select,", str(path)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])


def show_modal(window, owner=None, focus=None):
    """Map a fully built window before requesting an input grab.

    On X11 a grab on a newly created, unmapped Toplevel can raise TclError
    ("grab failed: window not viewable"). Never grab during widget creation.
    """
    if owner is not None:
        window.transient(owner)
    window.deiconify()
    window.update_idletasks()
    if not window.winfo_viewable():
        window.wait_visibility()
    if not window.winfo_exists():
        raise tk.TclError("Dialog was closed before it became visible")
    window.grab_set()
    (focus or window).focus_set()


def restore_modal(owner):
    if owner.winfo_exists() and owner.winfo_viewable():
        try:
            owner.grab_set()
        except tk.TclError:
            # The owning dialog may be closing at the same time.
            pass


class App(ttk.Frame):
    """Standalone gallery or a modal selector hosted by XP Ship Studio."""
    def __init__(self, parent=None, thumbnail_generator=None):
        self.integrated = parent is not None
        self.host = tk.Toplevel(parent) if self.integrated else tk.Tk()
        super().__init__(self.host)
        self.pack(fill="both", expand=True)
        self.host.title("Select FSX vessel or fleet" if self.integrated else "AI Ship Browser")
        self.host.geometry("1100x750")
        self.host.protocol("WM_DELETE_WINDOW", self.close)
        self.host.bind("<Escape>", lambda e: self.close())
        if self.integrated:
            self.host.transient(parent)
        self.result = None
        self.poll_job = self.draw_job = None
        self.closed = False
        self.issues = []
        self.vessels = []
        self.associations = AssociationStore(ASSOCIATIONS) if self.integrated else None
        self.thumbnail_store = ThumbnailStore() if self.integrated else None
        self.thumbnail_generator = thumbnail_generator
        self.generation_events = queue.Queue()
        self.generation_stop = threading.Event()
        self.generating = False
        self.scanning = False
        self.link_states = {}
        self.selection_window = None
        self.found, self.shown, self.cells, self.photos = [], [], [], []
        self.page = 0
        self.scan_id = self.draw_id = 0
        self.offer_scan_id = None
        self.results = queue.Queue()
        try:
            self.folders = json.loads(CONFIG.read_text())
            if not isinstance(self.folders, list) or not all(isinstance(p, str) for p in self.folders):
                self.folders = []
        except (OSError, ValueError):
            self.folders = []
        self.build()
        self.poll()
        if self.integrated and self.folders:
            self.scan(offer_missing=True)

    def close(self, result=None):
        if self.generating:
            self.generation_stop.set()
            self.status.set("Stopping after the current thumbnail; please wait.")
            return
        self.result = result
        self.closed = True
        self.scan_id += 1
        self.draw_id += 1
        for job in (self.poll_job, self.draw_job):
            if job is not None:
                self.after_cancel(job)
        self.host.destroy()

    def build(self):
        top = ttk.Frame(self, padding=6)
        top.pack(fill="x")
        for text, cmd in (("Add folder", self.add_folder),
                          ("Clear folders", self.clear_folders),
                          ("Scan", lambda: self.scan(offer_missing=True))):
            ttk.Button(top, text=text, command=cmd).pack(side="left", padx=2)

        self.type_vars = {}
        for name in TYPES:
            v = self.type_vars[name] = tk.BooleanVar(master=self.host, value=name == "PNG")
            ttk.Checkbutton(top, text=name, variable=v,
                            command=self.scan if self.integrated else None).pack(side="left", padx=2)
        self.skip_lm = tk.BooleanVar(master=self.host, value=True)
        ttk.Checkbutton(top, text="Skip night (_LM)", variable=self.skip_lm,
                        command=self.scan if self.integrated else None).pack(side="left", padx=8)
        self.flip = tk.BooleanVar(master=self.host, value=False)
        ttk.Checkbutton(top, text="Flip DDS/BMP", variable=self.flip,
                        command=self.draw).pack(side="left")

        folders_panel = ttk.Frame(self, padding=(6, 0, 6, 6))
        folders_panel.pack(fill="x")
        self.folder_heading = tk.StringVar(master=self.host)
        ttk.Label(folders_panel, textvariable=self.folder_heading).pack(anchor="w")
        paths_frame = ttk.Frame(folders_panel)
        paths_frame.pack(fill="x")
        self.folder_text = tk.Text(paths_frame, height=2, wrap="word", font="TkDefaultFont",
                                   relief="sunken", borderwidth=1, padx=5, pady=3)
        path_scroll = ttk.Scrollbar(paths_frame, command=self.folder_text.yview)
        self.folder_text.configure(yscrollcommand=path_scroll.set)
        path_scroll.pack(side="right", fill="y")
        self.folder_text.pack(side="left", fill="x", expand=True)
        self.refresh_folder_display()

        bar = ttk.Frame(self, padding=(6, 0))
        bar.pack(fill="x")
        ttk.Label(bar, text="Search:").pack(side="left")
        self.search = tk.StringVar(master=self.host)
        self.search.trace_add("write", lambda *_: self.apply_filter())
        ttk.Entry(bar, textvariable=self.search, width=30).pack(side="left", padx=4)
        self.only_previews = tk.BooleanVar(master=self.host, value=False)
        if self.integrated:
            ttk.Checkbutton(bar, text="With thumbnails only", variable=self.only_previews,
                            command=self.apply_filter).pack(side="left", padx=6)
        ttk.Label(bar, text="Size:").pack(side="left", padx=(12, 0))
        self.size = tk.IntVar(master=self.host, value=180)
        box = ttk.Combobox(bar, textvariable=self.size, values=(120, 180, 256, 360),
                           width=5, state="readonly")
        box.pack(side="left", padx=4)
        box.bind("<<ComboboxSelected>>", lambda e: self.draw())
        ttk.Button(bar, text="Next >", command=lambda: self.turn(1)).pack(side="right")
        ttk.Button(bar, text="< Prev", command=lambda: self.turn(-1)).pack(side="right")

        self.status = tk.StringVar(master=self.host, value=f"{len(self.folders)} saved folder(s). Add folders, then Scan.")
        ttk.Label(self, textvariable=self.status, padding=6).pack(side="bottom", fill="x")

        if self.integrated:
            actions = ttk.Frame(self, padding=6)
            actions.pack(side="bottom", fill="x")
            ttk.Button(actions, text="Browse manually...", command=lambda: self.close("manual")).pack(side="left")
            ttk.Button(actions, text="Scan issues...", command=self.show_issues).pack(side="left", padx=6)
            ttk.Button(actions, text="Cancel", command=self.close).pack(side="right")
            if self.thumbnail_generator:
                self.generate_button = ttk.Button(actions, text="Generate missing thumbnails...", command=self.generate_missing)
                self.generate_button.pack(side="left", padx=6)
            ttk.Label(actions, text="Select a model or fleet.").pack(side="left", padx=8)

        mid = ttk.Frame(self)
        mid.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(mid, bg="#222", highlightthickness=0)
        sb = ttk.Scrollbar(mid, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.grid_frame = tk.Frame(self.canvas, bg="#222")
        self.canvas.create_window(0, 0, window=self.grid_frame, anchor="nw")
        self.grid_frame.bind("<Configure>", lambda e: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.layout())
        self.host.bind("<MouseWheel>", self.wheel)
        self.host.bind("<Button-4>", self.wheel)
        self.host.bind("<Button-5>", self.wheel)

    def wheel(self, e):
        if str(e.widget).startswith(str(self.canvas)):
            up = e.num == 4 or e.delta > 0
            if self.grid_frame.winfo_height() > self.canvas.winfo_height():
                self.canvas.yview_scroll(-3 if up else 3, "units")

    def refresh_folder_display(self):
        self.folder_heading.set(f"Scan folders ({len(self.folders)})")
        self.folder_text.configure(state="normal", height=max(2, min(4, len(self.folders)*2)))
        self.folder_text.delete("1.0", "end")
        self.folder_text.insert("1.0", "\n".join(self.folders) if self.folders else
                                "No scan folders selected. Use Add folder.")
        self.folder_text.configure(state="disabled")

    def add_folder(self):
        if self.generating: return
        d = filedialog.askdirectory(parent=self.host, title="Folder to search (e.g. SimObjects\\Boats)")
        if d and d not in self.folders:
            self.folders.append(d)
            self.save()
            self.scan(offer_missing=True)

    def clear_folders(self):
        if self.generating: return
        self.folders, self.found, self.issues, self.vessels = [], [], [], []
        self.link_states = {}
        self.scan_id += 1
        self.save()
        self.scan()

    def save(self):
        try:
            CONFIG.write_text(json.dumps(self.folders))
        except OSError as e:
            self.status.set(f"Could not save folder list: {e}")

    def scan(self, offer_missing=False):
        if self.closed or self.generating: return
        self.refresh_folder_display()
        self.scanning = True
        exts = tuple(x for n, v in self.type_vars.items() if v.get() for x in TYPES[n])
        self.scan_id += 1
        self.offer_scan_id = self.scan_id if offer_missing else None
        self.status.set(f"Scanning {len(self.folders)} folder(s) recursively...")
        threading.Thread(target=self.walk, daemon=True,
                         args=(self.scan_id, list(self.folders), exts, self.skip_lm.get())).start()

    def walk(self, sid, folders, exts, skip_lm):
        if self.integrated:
            try:
                found, vessels, issues = discover_catalogue(folders, exts, skip_lm,
                    self.thumbnail_store, AssociationStore(ASSOCIATIONS),
                    lambda: self.closed or sid != self.scan_id)
            except Exception as exc:
                found, vessels, issues = [], [], [str(exc)]
            self.results.put((sid, found, issues, vessels))
            return
        found = set()
        for folder in folders:
            for root, _, files in os.walk(folder):
                if sid != self.scan_id:
                    return
                for f in files:
                    p = Path(root, f)
                    if p.suffix.lower() in exts and not (skip_lm and p.stem.lower().endswith("_lm")):
                        found.add(p)
        self.results.put((sid, sorted(found, key=lambda p: str(p).lower()), [], []))

    def poll(self):
        if self.closed:
            return
        while not self.results.empty():
            sid, found, issues, vessels = self.results.get()
            if sid == self.scan_id:
                self.scanning = False
                self.found, self.issues, self.vessels = found, issues, vessels
                if self.integrated:
                    self.refresh_links()
                self.apply_filter()
                if self.offer_scan_id == sid:
                    self.offer_scan_id = None
                    self.offer_missing_thumbnails()
                    if self.closed:
                        return
        while not self.generation_events.empty():
            event = self.generation_events.get()
            if event[0] == "progress":
                self.status.set(event[1])
            else:
                _, completed, failed, cancelled = event
                self.generating = False
                self.generate_button.configure(text="Generate missing thumbnails...")
                # This automatic refresh must not immediately ask to retry
                # failed items, or restart a batch the user just stopped.
                self.scan(offer_missing=False)
                detail = f"{completed} thumbnail(s) saved; {len(failed)} failed."
                if cancelled: detail += " Stopped by user."
                if failed:
                    detail += "\n\n" + "\n".join(failed[:8])
                    if len(failed)>8: detail += f"\n... and {len(failed)-8} more."
                messagebox.showinfo("Thumbnail generation", detail, parent=self.host)
        if not self.closed:
            self.poll_job = self.after(100, self.poll)

    def missing_vessels(self, items):
        """Missing model/livery pairs, independently of page or display filters."""
        return [g.vessel for g in items if isinstance(g, CatalogueItem)
                and g.thumbnail is None]

    def offer_missing_thumbnails(self):
        """One post-scan offer; declining leaves the catalogue unchanged."""
        if not self.integrated or not self.thumbnail_generator or self.closed or self.generating:
            return
        missing = self.missing_vessels(self.found)
        if not missing:
            return
        total = len(self.found)
        available = total - len(missing)
        summary = (f"Vessel/livery entries: {total:,}\n"
                   f"Thumbnails available: {available:,}\n"
                   f"Missing thumbnails: {len(missing):,}\n\n"
                   "Counts cover the selected scan folders and use the enabled image formats.")
        if not self.type_vars["PNG"].get():
            if messagebox.askyesno("Scan complete — missing thumbnails",
                summary + "\n\nGenerated thumbnails are PNG. Enable PNG and rescan first?",
                default=messagebox.NO, parent=self.host):
                self.type_vars["PNG"].set(True)
                self.scan(offer_missing=True)
            return
        if messagebox.askyesno("Scan complete — missing thumbnails",
            summary + f"\n\nAutomatically generate all {len(missing):,} missing thumbnails now? "
            "XP Ship Studio will convert and render each vessel in the background. "
            "This may take time; you can stop after the current vessel. "
            "The PNG thumbnails will be saved in the vessel folders; existing model and texture files will not be changed.",
            default=messagebox.NO, parent=self.host):
            self.start_generation(missing)

    def generate_missing(self):
        if self.generating:
            self.generation_stop.set()
            self.status.set("Stopping after the current thumbnail; please wait.")
            return
        if self.scanning:
            messagebox.showinfo("Please wait", "Wait for the scan to finish.", parent=self.host)
            return
        if not self.type_vars["PNG"].get():
            messagebox.showinfo("PNG thumbnails", "Enable PNG to display generated thumbnails, then scan.", parent=self.host)
            return
        # Search defines this optional batch's scope. The thumbnails-only
        # visibility filter must not prevent discovery of the missing items.
        missing = self.missing_vessels(self.search_matches())
        if not missing:
            messagebox.showinfo("No missing thumbnails", "No missing thumbnails match the current search.", parent=self.host)
            return
        if messagebox.askyesno("Generate thumbnails",
            f"Generate {len(missing)} missing thumbnail(s) matching the current search? "
            "Each model will be converted into a temporary folder and rendered. "
            "Thumbnails are saved beside the original vessel files; model and texture files remain unchanged.",
            default=messagebox.NO, parent=self.host):
            self.start_generation(missing)

    def start_generation(self, missing):
        if not missing or self.closed or self.generating or self.scanning:
            return
        missing = tuple(missing)
        self.generating = True
        self.generation_stop.clear()
        self.generate_button.configure(text="Stop generation")
        self.status.set(f"Preparing to generate {len(missing):,} thumbnails...")
        def worker():
            completed, failed = 0, []
            for index, vessel in enumerate(missing, 1):
                if self.generation_stop.is_set():
                    break
                self.generation_events.put(("progress", f"Generating {index}/{len(missing)}: {vessel.label}"))
                try:
                    self.thumbnail_generator(vessel)
                    completed += 1
                except Exception as exc:
                    failed.append(f"{vessel.label}: {exc}")
            self.generation_events.put(("done", completed, failed, self.generation_stop.is_set()))
        threading.Thread(target=worker, daemon=True).start()

    def refresh_links(self):
        if not self.integrated:
            return
        self.associations.reload()
        self.link_states = {g.thumbnail: self.associations.resolve(g.thumbnail, self.vessels)
                            for g in self.found if g.thumbnail is not None and not isinstance(g, CatalogueItem)}
        if self.associations.error and self.associations.error not in self.issues:
            self.issues.append(self.associations.error)

    def search_matches(self):
        words = self.search.get().lower().split()
        def haystack(p):
            if not self.integrated:
                return str(p).lower()
            link = self.link_states.get(p.thumbnail)
            linked = (f" {link.vessel.label} {link.vessel.model} {link.vessel.texture}"
                      if link and link.vessel else "")
            return (p.search_text + linked).lower()
        return [p for p in self.found if all(w in haystack(p) for w in words)]

    def apply_filter(self):
        self.shown = [p for p in self.search_matches()
                      if not self.integrated or not self.only_previews.get() or p.thumbnail is not None]
        self.page = 0
        self.draw()

    def turn(self, step):
        last = max(0, (len(self.shown) - 1) // PAGE)
        new = min(last, max(0, self.page + step))
        if new != self.page:
            self.page = new
            self.draw()

    def draw(self):
        self.draw_id += 1
        if self.draw_job is not None:
            self.after_cancel(self.draw_job)
            self.draw_job = None
        for c in self.cells:
            c.destroy()
        self.cells, self.photos = [], []
        self.canvas.yview_moveto(0)
        pages = max(1, (len(self.shown) - 1) // PAGE + 1)
        if self.integrated and not self.generating and not self.scanning:
            preview_count = sum(p.thumbnail is not None for p in self.found)
            generated = sum(isinstance(p, CatalogueItem) and p.source == "Generated thumbnail" for p in self.found)
            self.status.set(f"{len(self.shown)} shown | {preview_count} thumbnails ({generated} generated) | "
                            f"{len(self.found)-preview_count} missing | {len(self.vessels)} model/livery pairs | page {self.page + 1}/{pages} | {len(self.issues)} scan issues."
                            + (" Untick thumbnails only to see model entries." if not self.shown else ""))
        elif not self.integrated and not self.scanning:
            self.status.set(f"{len(self.shown)} of {len(self.found)} images, page {self.page + 1}/{pages}. "
                            "Click = enlarge, right-click = show in folder.")
        start = self.page * PAGE
        self.load_next(self.draw_id, self.shown[start:start + PAGE], 0)

    def load_next(self, did, paths, i):
        """Load one thumbnail per tick so the window stays responsive."""
        self.draw_job = None
        if did != self.draw_id or i >= len(paths):
            return
        item, size = paths[i], self.size.get()
        path = item.thumbnail if self.integrated else item
        cell = tk.Frame(self.grid_frame, bg="#333", width=size + 10, height=size + 50)
        cell.pack_propagate(False)
        try:
            if path is None:
                raise ValueError("No thumbnail")
            photo = ImageTk.PhotoImage(load_image(path, size, self.flip.get()), master=self.host)
            self.photos.append(photo)
            pic = tk.Label(cell, image=photo, bg="#333")
        except Exception as e:
            pic = tk.Label(cell, text="No preview image" if path is None else f"Cannot read\n{type(e).__name__}", fg="orange", bg="#333")
        pic.pack(expand=True)
        label = item.label if self.integrated else vessel_name(path)
        if isinstance(item, CatalogueItem):
            label += "\n" + item.source
        elif self.integrated and path is not None:
            state = self.link_states.get(path, LinkState("unconfirmed"))
            if state.status == "confirmed":
                label += "\nConfirmed match"
            elif state.status in ("stale", "outside_scan"):
                label += "\nReconfirm saved match"
            elif item.candidates:
                label += "\nSuggested match"
            else:
                label += "\nChoose model"
        name = tk.Label(cell, text=label, fg="white", bg="#333", wraplength=size)
        name.pack(side="bottom")
        for w in (cell, pic, name):
            w.bind("<Button-1>", lambda e, p=item: self.select_gallery_item(p) if self.integrated else self.preview(p))
            if not self.integrated:
                w.bind("<Button-3>", lambda e, p=path: open_folder(p))
                if sys.platform == "darwin":
                    w.bind("<Button-2>", lambda e, p=path: open_folder(p))
        self.cells.append(cell)
        self.place_cell(len(self.cells) - 1)
        self.draw_job = self.after(1, self.load_next, did, paths, i + 1)

    def place_cell(self, i):
        cols = max(1, self.canvas.winfo_width() // (self.size.get() + 18))
        self.cells[i].grid(row=i // cols, column=i % cols, padx=4, pady=4)

    def layout(self):
        for i in range(len(self.cells)):
            self.place_cell(i)

    def preview(self, path):
        try:
            im = load_image(path, min(self.winfo_screenheight() - 200, 1000), self.flip.get())
        except Exception as e:
            self.status.set(f"Cannot open {path.name}: {e}")
            return
        win = tk.Toplevel(self.host)
        win.title(vessel_name(path))
        photo = ImageTk.PhotoImage(im)
        label = tk.Label(win, image=photo)
        label.image = photo
        label.pack()
        entry = ttk.Entry(win)
        entry.insert(0, str(path))
        entry.configure(state="readonly")
        entry.pack(fill="x", padx=6, pady=4)
        ttk.Button(win, text="Show in folder", command=lambda: open_folder(path)).pack(pady=4)
        win.bind("<Escape>", lambda e: win.destroy())


    def _dialog_error(self, win, owner, exc):
        """Do not leave a half-created window holding the application grab."""
        try:
            if win is not None and win.winfo_exists():
                win.destroy()
        except tk.TclError:
            pass
        if self.selection_window is win:
            self.selection_window = None
        restore_modal(owner)
        text = f"{type(exc).__name__}: {exc}"
        self.status.set(f"Dialog could not open: {text}")
        print(f"FSX browser dialog error: {text}", file=sys.stderr)
        messagebox.showerror("FSX browser dialog", text, parent=owner)

    def _run_selection_builder(self, builder, *args):
        previous = self.selection_window
        try:
            builder(*args)
        except Exception as exc:
            # The builder stores the Toplevel immediately, before adding any
            # widgets. If it fails, destroy that window and restore the browser.
            win = self.selection_window
            if win is previous and win is not None:
                win = None
            self._dialog_error(win, self.host, exc)

    def show_issues(self):
        win = tk.Toplevel(self.host)
        win.withdraw()
        try:
            win.title("FSX scan issues")
            win.geometry("800x400")
            view = tk.Text(win, wrap="word")
            scroll = ttk.Scrollbar(win, command=view.yview)
            view.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            view.pack(fill="both", expand=True)
            view.insert("end", "\n".join(self.issues) or "No unresolved packages.")
            view.configure(state="disabled")
            def close():
                win.destroy()
                restore_modal(self.host)
            win.protocol("WM_DELETE_WINDOW", close)
            win.bind("<Escape>", lambda e: close())
            show_modal(win, self.host)
        except Exception as exc:
            self._dialog_error(win, self.host, exc)

    def select_gallery_item(self, item):
        if self.generating or self.scanning:
            return
        if isinstance(item, CatalogueItem):
            self.select_group(item.vessel.family, item.vessel, item.thumbnail, True)
            return
        if not self.vessels:
            messagebox.showinfo("Model library needed",
                                "The screenshots are available, but no FSX model library was found. "
                                "Use Add folder to add the Boats directory containing the MDL files, then Scan.",
                                parent=self.host)
            return
        self.associations.reload()
        link = self.associations.resolve(item.thumbnail, self.vessels)
        if link.status == "confirmed":
            self.select_group(link.vessel.family, link.vessel, item.thumbnail)
            return
        # A stale saved pair remains a suggestion only. Never silently switch
        # to another similarly named model and call it the confirmed match.
        if link.status == "stale" and link.vessel is not None:
            self.select_group(link.vessel.family, link.vessel, item.thumbnail)
            return
        families = {v.family for v in item.candidates}
        if len(families) == 1:
            self.select_group(next(iter(families)), item.preferred, item.thumbnail)
        else:
            self.choose_family(item)

    def choose_family(self, item):
        """Explicitly link an unrecognised or ambiguous screenshot to a family."""
        self._run_selection_builder(self._build_family_dialog, item)

    def _build_family_dialog(self, item):
        if self.selection_window and self.selection_window.winfo_exists():
            self.selection_window.lift()
            return
        suggestions = {v.family for v in item.candidates}
        image_dir = next((p for p in item.thumbnail.parents if p.name.casefold() in IMAGE_DIRECTORIES), None) if item.thumbnail else None
        package = image_dir.parent if image_dir else None
        def same_package(f):
            return package is not None and f.is_relative_to(package)
        families = sorted({v.family for v in self.vessels},
                          key=lambda f: (f not in suggestions, not same_package(f), f.name.casefold(), str(f)))
        win = self.selection_window = tk.Toplevel(self.host)
        win.withdraw()
        win.title("Choose vessel family")
        win.geometry("1050x620")
        panel = ttk.Frame(win, padding=10)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=f"Image: {item.thumbnail}", wraplength=740).pack(anchor="w")
        link = self.associations.resolve(item.thumbnail, self.vessels)
        prompt = (link.reason if link.reason else
                  "Choose the exact vessel family shown in the image. Similar names are only suggestions.")
        ttk.Label(panel, text=prompt, wraplength=740).pack(anchor="w", pady=4)
        search = tk.StringVar(master=win)
        entry = ttk.Entry(panel, textvariable=search)
        entry.pack(fill="x", pady=4)
        bottom = ttk.Frame(panel)
        bottom.pack(side="bottom", fill="x", pady=6)
        content = ttk.Frame(panel)
        content.pack(fill="both", expand=True)
        if item.thumbnail:
            try:
                photo = ImageTk.PhotoImage(load_image(item.thumbnail, 350, self.flip.get()), master=win)
                visual = ttk.Label(content, image=photo)
                visual.image = photo
                visual.pack(side="left", anchor="n", padx=(0, 10))
            except Exception:
                pass
        list_panel = ttk.Frame(content)
        list_panel.pack(side="left", fill="both", expand=True)
        listing = tk.Listbox(list_panel, exportselection=False)
        sb = ttk.Scrollbar(list_panel, command=listing.yview)
        listing.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        listing.pack(fill="both", expand=True)
        visible = []
        family_text = {f: str(f) for f in families}
        for vessel in self.vessels:
            family_text[vessel.family] += f" {vessel.name} {vessel.model.stem} {vessel.texture.name}"
        family_text = {f: text.casefold() for f, text in family_text.items()}
        def update(*_):
            words = search.get().casefold().split()
            visible[:] = [f for f in families if all(w in family_text[f] for w in words)]
            listing.delete(0, "end")
            for f in visible:
                marker = "Suggested: " if f in suggestions else "Same package: " if same_package(f) else ""
                listing.insert("end", f"{marker}{f.name} — {f.parent}")
        def close():
            win.destroy()
            self.selection_window = None
            restore_modal(self.host)
        def accept():
            selected = listing.curselection()
            if not selected:
                return
            family = visible[selected[0]]
            close()
            self.select_group(family, None, item.thumbnail)
        search.trace_add("write", update)
        listing.bind("<Double-Button-1>", lambda e: accept())
        ttk.Button(bottom, text="Cancel", command=close).pack(side="right")
        ttk.Button(bottom, text="Choose family", command=accept).pack(side="right", padx=6)
        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", lambda e: close())
        update()
        show_modal(win, self.host, entry)

    def select_group(self, family, preferred=None, image=None, catalogue=False):
        self._run_selection_builder(self._build_group_dialog, family, preferred, image, catalogue)

    def _build_group_dialog(self, family, preferred=None, image=None, catalogue=False):
        if self.selection_window and self.selection_window.winfo_exists():
            self.selection_window.lift()
            return
        group = [v for v in self.vessels if v.family == family]
        if not group:
            return
        win = self.selection_window = tk.Toplevel(self.host)
        win.withdraw()
        win.title(f"{family.name} — select liveries")
        win.geometry("1120x700" if image is not None else "860x650")
        def close():
            win.destroy()
            self.selection_window = None
            restore_modal(self.host)
        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", lambda e: close())
        panel = ttk.Frame(win, padding=10)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=str(family), wraplength=800).pack(anchor="w")
        if image is not None and preferred is None:
            ttk.Label(panel, text=f"Family image: {image.name} — select the required livery or fleet.",
                      wraplength=800).pack(anchor="w")
        # Only an explicit saved association identifies the exact pictured
        # model and repaint. Filename candidates are suggestions, never proof.
        image_link = image is not None and not catalogue
        link = self.associations.resolve(image if image_link else None, self.vessels)
        if link.status == "confirmed" and link.vessel.family == family:
            preferred = link.vessel
        checks = [tk.BooleanVar(master=win, value=(v.key == preferred.key if preferred else len(group) == 1))
                  for v in group]
        all_var = tk.BooleanVar(master=win, value=all(v.get() for v in checks))
        count = tk.StringVar(master=win)
        link_text = tk.StringVar(master=win)
        linked_controls = ttk.Frame(panel)
        if image_link:
            linked_controls.pack(fill="x", pady=3)
            ttk.Label(linked_controls, textvariable=link_text, wraplength=1050).pack(anchor="w")
        def chosen_vessels():
            return [v for v, var in zip(group, checks) if var.get()]
        def refresh(*_):
            chosen = chosen_vessels()
            n = len(chosen)
            all_var.set(n == len(checks))
            count.set(f"{n} of {len(group)} liveries selected")
            valid = link.status == "confirmed" and link.vessel is not None
            included = valid and any(v.key == link.vessel.key for v in chosen)
            submit.configure(state="normal" if n and (not image_link or included) else "disabled")
            if image_link:
                confirm_button.configure(state="normal" if n == 1 and not included else "disabled")
                forget_button.configure(state="normal" if link.status != "unconfirmed" else "disabled")
                if valid:
                    text = f"Confirmed image match: {link.vessel.label}. Include this vessel when importing the fleet."
                elif link.reason:
                    text = link.reason
                else:
                    text = "Unconfirmed image — select exactly one corresponding model and livery, then confirm the match."
                link_text.set(text)
        def all_checks():
            requested = all_var.get()
            for var in checks:
                var.set(requested)
            refresh()
        def confirm_match():
            nonlocal link
            chosen = chosen_vessels()
            if image is None or len(chosen) != 1:
                return
            vessel = chosen[0]
            prompt = (f"Confirm that this screenshot depicts the EXACT vessel and livery below, "
                      f"not a similar model.\n\nImage: {image}\n\n"
                      f"Model: {vessel.model}\n\nTextures: {vessel.texture}\n\n"
                      "Save this association for future browsing?")
            if not messagebox.askyesno("Confirm exact image match", prompt, parent=win):
                return
            try:
                self.associations.confirm(image, vessel)
                link = self.associations.resolve(image, self.vessels)
                self.refresh_links()
                self.apply_filter()
            except (OSError, ValueError) as exc:
                messagebox.showerror("Cannot save association", str(exc), parent=win)
            refresh()
        def forget_match():
            nonlocal link
            if not messagebox.askyesno("Forget image match", "Remove the saved association for this image only?", parent=win):
                return
            try:
                self.associations.forget(image)
                link = self.associations.resolve(image, self.vessels)
                self.refresh_links()
                self.apply_filter()
            except (OSError, ValueError) as exc:
                messagebox.showerror("Cannot remove association", str(exc), parent=win)
            refresh()
        def change_family():
            candidates = tuple(v for v in self.vessels if v.family == family)
            item = next((g for g in self.found if g.thumbnail == image), GalleryItem(image, candidates))
            close()
            self.choose_family(item)
        if image_link:
            controls = ttk.Frame(linked_controls)
            controls.pack(fill="x", pady=3)
            confirm_button = ttk.Button(controls, text="Confirm exact image match", command=confirm_match)
            confirm_button.pack(side="left")
            forget_button = ttk.Button(controls, text="Forget saved match", command=forget_match)
            forget_button.pack(side="left", padx=6)
            ttk.Button(controls, text="Choose another family...", command=change_family).pack(side="left")
        ttk.Checkbutton(panel, text="Select entire fleet", variable=all_var, command=all_checks).pack(anchor="w", pady=6)
        bottom = ttk.Frame(panel)
        bottom.pack(side="bottom", fill="x", pady=6)
        ttk.Label(bottom, textvariable=count).pack(side="left")
        ttk.Button(bottom, text="Cancel", command=close).pack(side="right")
        def accept():
            nonlocal link
            chosen = chosen_vessels()
            if not chosen:
                return
            if not all(v.model.is_file() and v.texture.is_dir() for v in chosen):
                messagebox.showerror("Missing files", "One or more selected paths no longer exist. Rescan the library.", parent=win)
                return
            if image_link:
                self.associations.reload()
                link = self.associations.resolve(image, self.vessels)
                if link.status != "confirmed" or not any(v.key == link.vessel.key for v in chosen):
                    refresh()
                    messagebox.showerror("Exact match required", "Confirm the exact pictured model and livery before importing.", parent=win)
                    return
                # The exact pictured vessel goes first; any other selected
                # items are explicitly requested additional fleet members.
                chosen.sort(key=lambda v: v.key != link.vessel.key)
            elif preferred is not None:
                chosen.sort(key=lambda v: v.key != preferred.key)
            self.close(chosen)
        submit = ttk.Button(bottom, text="Use selected vessels", command=accept)
        submit.pack(side="right", padx=6)
        content = ttk.Frame(panel)
        content.pack(fill="both", expand=True)
        if image is not None:
            visual = ttk.Frame(content, padding=(0, 5, 10, 5))
            visual.pack(side="left", fill="y")
            try:
                large = ImageTk.PhotoImage(load_image(image, 430, self.flip.get()), master=win)
                preview_label = ttk.Label(visual, image=large)
                preview_label.image = large
                preview_label.pack(anchor="n")
                ttk.Label(visual, text=image.name, wraplength=430).pack(anchor="n", pady=4)
            except Exception:
                ttk.Label(visual, text="Preview unavailable").pack(anchor="n")
        listing_panel = ttk.Frame(content)
        listing_panel.pack(side="left", fill="both", expand=True)
        area = tk.Canvas(listing_panel, highlightthickness=0)
        scrollbar = ttk.Scrollbar(listing_panel, command=area.yview)
        scrollbar.pack(side="right", fill="y")
        area.pack(fill="both", expand=True)
        area.configure(yscrollcommand=scrollbar.set)
        listing = ttk.Frame(area)
        window = area.create_window(0, 0, window=listing, anchor="nw")
        listing.bind("<Configure>", lambda e: area.configure(scrollregion=area.bbox("all")))
        area.bind("<Configure>", lambda e: area.itemconfigure(window, width=e.width))
        def wheel(e):
            area.yview_scroll(-3 if getattr(e, "num", 0) == 4 or getattr(e, "delta", 0) > 0 else 3, "units")
        for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            win.bind(event, wheel)
        photos = []
        for v, var in zip(group, checks):
            row = ttk.Frame(listing, padding=5)
            row.pack(fill="x")
            try:
                if v.thumbnail is None or v.thumbnail == image:
                    raise ValueError("No independent preview")
                photo = ImageTk.PhotoImage(load_image(v.thumbnail, 150, self.flip.get()), master=win)
                photos.append(photo)
                pic = ttk.Label(row, image=photo)
            except Exception:
                pic = ttk.Label(row, text="No separate preview", width=20)
            pic.pack(side="left", padx=(0, 8))
            details = ttk.Frame(row)
            details.pack(side="left", fill="x", expand=True)
            ttk.Checkbutton(details, text=v.name, variable=var, command=refresh).pack(anchor="w")
            ttk.Label(details, text=f"Model: {v.model.relative_to(v.family) if v.model.is_relative_to(v.family) else v.model}\n"
                       f"Textures: {v.texture.relative_to(v.family) if v.texture.is_relative_to(v.family) else v.texture}",
                       wraplength=600, justify="left").pack(anchor="w")
            if v.thumbnail:
                def enlarge(path=v.thumbnail):
                    try:
                        im = load_image(path, min(win.winfo_screenheight()-200, 1000), self.flip.get())
                    except Exception as exc:
                        messagebox.showerror("Preview image", str(exc), parent=win)
                        return
                    dlg = tk.Toplevel(win)
                    dlg.withdraw()
                    try:
                        dlg.title(path.name)
                        ph = ImageTk.PhotoImage(im, master=dlg)
                        image = ttk.Label(dlg, image=ph)
                        image.image = ph
                        image.pack()
                        def done():
                            dlg.destroy()
                            restore_modal(win)
                        ttk.Button(dlg, text="Close", command=done).pack(pady=5)
                        dlg.protocol("WM_DELETE_WINDOW", done)
                        dlg.bind("<Escape>", lambda e: done())
                        show_modal(dlg, win)
                    except Exception as exc:
                        self._dialog_error(dlg, win, exc)
                ttk.Button(details, text="Enlarge image", command=enlarge).pack(anchor="w")
            pic.bind("<Button-1>", lambda e, x=var: (x.set(not x.get()), refresh()))
        win.photos = photos
        refresh()
        show_modal(win, self.host)


def choose_vessels(parent, thumbnail_generator=None):
    """Return a list of Vessel, 'manual', or None (cancel)."""
    app = App(parent, thumbnail_generator)
    try:
        show_modal(app.host, parent)
    except tk.TclError:
        if app.host.winfo_exists():
            app.close()
        raise
    parent.wait_window(app.host)
    return app.result


if __name__ == "__main__":
    App().mainloop()

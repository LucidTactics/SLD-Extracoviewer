"""
SLD Extractoviewer — browse SLD files, preview sprites, export to PNG.
"""

import os
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from pathlib import Path
from PIL import Image, ImageTk

from sld_parser import parse_sld, frame_to_image, export_all_frames, SLDFile


# Default starting directory
DEFAULT_DIR = r"C:\Program Files (x86)\Steam\steamapps\common\AoE2DE\resources\_common\drs"


class SLDConverterApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("SLD Extractoviewer — AoE2:DE")
        self.root.geometry("1100x720")
        self.root.minsize(800, 500)

        self.current_sld: SLDFile | None = None
        self.current_path: Path | None = None
        self.current_frame_idx = 0
        self.current_layer = "main"
        self.tk_image = None  # prevent GC
        self.anim_running = False
        self.anim_job = None
        self._frame_cache: dict[tuple[str, int, int], ImageTk.PhotoImage] = {}
        self._checker_cache: dict[tuple[int, int], Image.Image] = {}

        self._build_ui()
        self._navigate_to(Path(DEFAULT_DIR) if Path(DEFAULT_DIR).is_dir() else Path.home())

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        # Top bar — path + browse
        top = ttk.Frame(self.root, padding=4)
        top.pack(fill=tk.X)

        ttk.Label(top, text="Path:").pack(side=tk.LEFT)
        self.path_var = tk.StringVar()
        self.path_entry = ttk.Entry(top, textvariable=self.path_var)
        self.path_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 4))
        self.path_entry.bind('<Return>', lambda e: self._on_path_enter())

        ttk.Button(top, text="Browse…", command=self._on_browse).pack(side=tk.LEFT)

        # Main paned layout — left file list, right preview
        paned = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)

        # --- Left panel: file browser ---
        left = ttk.Frame(paned, width=300)
        paned.add(left, weight=1)

        # Filter
        filter_frame = ttk.Frame(left)
        filter_frame.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(filter_frame, text="Filter:").pack(side=tk.LEFT)
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add('write', lambda *_: self._apply_filter())
        ttk.Entry(filter_frame, textvariable=self.filter_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 0))

        # File listbox with scrollbar
        list_frame = ttk.Frame(left)
        list_frame.pack(fill=tk.BOTH, expand=True)

        self.file_list = tk.Listbox(list_frame, activestyle='dotbox')
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.file_list.yview)
        self.file_list.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.file_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.file_list.bind('<<ListboxSelect>>', self._on_file_select)
        self.file_list.bind('<Double-Button-1>', self._on_file_double_click)

        # --- Right panel: preview + controls ---
        right = ttk.Frame(paned, width=700)
        paned.add(right, weight=3)

        # Info bar
        self.info_var = tk.StringVar(value="Select an SLD file to preview")
        ttk.Label(right, textvariable=self.info_var, font=('Segoe UI', 9)).pack(
            fill=tk.X, pady=(0, 4))

        # Canvas for sprite preview (dark checkerboard background)
        canvas_frame = ttk.Frame(right, relief=tk.SUNKEN, borderwidth=1)
        canvas_frame.pack(fill=tk.BOTH, expand=True)

        self.canvas = tk.Canvas(canvas_frame, bg='#2b2b2b', highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        # Controls below preview
        controls = ttk.Frame(right, padding=(0, 6, 0, 0))
        controls.pack(fill=tk.X)

        # Layer selector
        layer_frame = ttk.LabelFrame(controls, text="Layer", padding=4)
        layer_frame.pack(side=tk.LEFT, padx=(0, 12))

        self.layer_var = tk.StringVar(value="main")
        for layer in ("main", "shadow", "player", "smudge"):
            ttk.Radiobutton(layer_frame, text=layer.capitalize(),
                            variable=self.layer_var, value=layer,
                            command=self._on_layer_change).pack(side=tk.LEFT, padx=2)

        # Frame navigation
        nav_frame = ttk.LabelFrame(controls, text="Frame", padding=4)
        nav_frame.pack(side=tk.LEFT, padx=(0, 12))

        self.btn_prev = ttk.Button(nav_frame, text="◀ Prev", command=self._prev_frame, width=8)
        self.btn_prev.pack(side=tk.LEFT, padx=2)

        self.frame_label_var = tk.StringVar(value="0 / 0")
        ttk.Label(nav_frame, textvariable=self.frame_label_var, width=10,
                  anchor=tk.CENTER).pack(side=tk.LEFT, padx=4)

        self.btn_next = ttk.Button(nav_frame, text="Next ▶", command=self._next_frame, width=8)
        self.btn_next.pack(side=tk.LEFT, padx=2)

        # Play/stop animation
        self.btn_play = ttk.Button(nav_frame, text="▶ Play", command=self._toggle_anim, width=8)
        self.btn_play.pack(side=tk.LEFT, padx=(8, 2))

        # Speed control
        ttk.Label(nav_frame, text="FPS:").pack(side=tk.LEFT, padx=(8, 2))
        self.fps_var = tk.IntVar(value=10)
        fps_spin = ttk.Spinbox(nav_frame, from_=1, to=60, textvariable=self.fps_var, width=4)
        fps_spin.pack(side=tk.LEFT)

        # Zoom control
        zoom_frame = ttk.LabelFrame(controls, text="Zoom", padding=4)
        zoom_frame.pack(side=tk.LEFT, padx=(0, 12))

        self.zoom_var = tk.IntVar(value=2)
        for z in (1, 2, 3, 4):
            ttk.Radiobutton(zoom_frame, text=f"{z}x", variable=self.zoom_var,
                            value=z, command=self._render_current).pack(side=tk.LEFT, padx=2)

        # Export button
        export_frame = ttk.Frame(controls)
        export_frame.pack(side=tk.RIGHT)

        ttk.Button(export_frame, text="Export Frame",
                   command=self._export_current_frame).pack(side=tk.LEFT, padx=2)
        ttk.Button(export_frame, text="Export All…",
                   command=self._export_all).pack(side=tk.LEFT, padx=2)
        ttk.Button(export_frame, text="Spritesheet…",
                   command=self._export_spritesheet).pack(side=tk.LEFT, padx=2)
        ttk.Button(export_frame, text="GIF…",
                   command=self._export_gif).pack(side=tk.LEFT, padx=2)

    # ------------------------------------------------------------------
    # File navigation
    # ------------------------------------------------------------------

    def _navigate_to(self, path: Path):
        """Populate the file list with entries from `path`."""
        if not path.is_dir():
            return
        self.current_dir = path
        self.path_var.set(str(path))

        self._all_entries = []
        # Parent directory entry
        if path.parent != path:
            self._all_entries.append(("..", True))

        try:
            items = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except PermissionError:
            messagebox.showerror("Access denied", f"Cannot read:\n{path}")
            return

        for item in items:
            if item.is_dir():
                self._all_entries.append((item.name + "/", True))
            elif item.suffix.lower() == '.sld':
                self._all_entries.append((item.name, False))

        self._apply_filter()

    def _apply_filter(self):
        """Filter the file list based on the search box."""
        filt = self.filter_var.get().lower()
        self.file_list.delete(0, tk.END)
        self._filtered_entries = []
        for name, is_dir in self._all_entries:
            if filt and not is_dir and filt not in name.lower():
                continue
            # Always show directories and ".."
            self._filtered_entries.append((name, is_dir))
            prefix = "[DIR] " if is_dir else "      "
            self.file_list.insert(tk.END, f"{prefix}{name}")

    def _on_path_enter(self):
        p = Path(self.path_var.get().strip())
        if p.is_dir():
            self._navigate_to(p)
        elif p.is_file() and p.suffix.lower() == '.sld':
            self._navigate_to(p.parent)
            self._load_sld(p)

    def _on_browse(self):
        d = filedialog.askdirectory(initialdir=str(self.current_dir))
        if d:
            self._navigate_to(Path(d))

    def _on_file_select(self, event):
        sel = self.file_list.curselection()
        if not sel:
            return
        name, is_dir = self._filtered_entries[sel[0]]
        if not is_dir:
            path = self.current_dir / name
            self._load_sld(path)

    def _on_file_double_click(self, event):
        sel = self.file_list.curselection()
        if not sel:
            return
        name, is_dir = self._filtered_entries[sel[0]]
        if is_dir:
            if name == "..":
                self._navigate_to(self.current_dir.parent)
            else:
                self._navigate_to(self.current_dir / name.rstrip('/'))

    # ------------------------------------------------------------------
    # SLD loading + preview
    # ------------------------------------------------------------------

    def _load_sld(self, path: Path):
        """Parse an SLD file and show the first frame."""
        self._stop_anim()
        try:
            self.current_sld = parse_sld(path)
            self.current_path = path
        except Exception as e:
            messagebox.showerror("Parse error", f"Failed to parse SLD:\n{e}")
            self.current_sld = None
            return

        self._frame_cache.clear()
        self._checker_cache.clear()

        n = len(self.current_sld.frames)
        self.current_frame_idx = 0
        self.info_var.set(
            f"{path.name}  —  {n} frames, "
            f"v{self.current_sld.header.version}, "
            f"canvas {self.current_sld.frames[0].width}x{self.current_sld.frames[0].height}"
        )
        self._render_current()

    def _get_checker(self, w, h, size=8):
        """Get or create a cached checkerboard image."""
        key = (w, h)
        if key not in self._checker_cache:
            c1 = (60, 60, 60, 255)
            c2 = (45, 45, 45, 255)
            # Build one 2x2-tile pattern and tile it
            tile_w = size * 2
            tile_h = size * 2
            tile = Image.new('RGBA', (tile_w, tile_h))
            for ty in range(tile_h):
                for tx in range(tile_w):
                    tile.putpixel((tx, ty), c1 if ((tx // size) + (ty // size)) % 2 == 0 else c2)
            # Tile across full size
            checker = Image.new('RGBA', (w, h))
            for y in range(0, h, tile_h):
                for x in range(0, w, tile_w):
                    checker.paste(tile, (x, y))
            self._checker_cache[key] = checker
        return self._checker_cache[key].copy()

    def _get_tk_image(self, frame_idx: int, layer: str, zoom: int) -> ImageTk.PhotoImage | None:
        """Get a cached PhotoImage for the given frame/layer/zoom, or build and cache it."""
        cache_key = (layer, frame_idx, zoom)
        if cache_key in self._frame_cache:
            return self._frame_cache[cache_key]

        frame = self.current_sld.frames[frame_idx]
        img = frame_to_image(frame, layer)
        if img is None:
            return None

        if zoom > 1:
            img = img.resize((img.width * zoom, img.height * zoom), Image.NEAREST)

        checker = self._get_checker(img.width, img.height)
        if img.mode == 'RGBA':
            checker.paste(img, (0, 0), img)
        elif img.mode == 'L':
            rgba = Image.merge('RGBA', (img, img, img, Image.new('L', img.size, 255)))
            checker.paste(rgba, (0, 0), rgba)
        else:
            checker.paste(img, (0, 0))

        tk_img = ImageTk.PhotoImage(checker)
        self._frame_cache[cache_key] = tk_img
        return tk_img

    def _render_current(self):
        """Render the current frame + layer on the canvas."""
        if not self.current_sld or not self.current_sld.frames:
            return

        n = len(self.current_sld.frames)
        self.frame_label_var.set(f"{self.current_frame_idx + 1} / {n}")

        zoom = self.zoom_var.get()
        tk_img = self._get_tk_image(self.current_frame_idx, self.current_layer, zoom)

        if tk_img is None:
            self.canvas.delete('all')
            self.canvas.create_text(
                self.canvas.winfo_width() // 2,
                self.canvas.winfo_height() // 2,
                text=f"No '{self.current_layer}' layer in this frame",
                fill='#888', font=('Segoe UI', 12))
            return

        self.tk_image = tk_img
        self.canvas.delete('all')

        cw = self.canvas.winfo_width()
        ch = self.canvas.winfo_height()
        x = max(cw // 2, tk_img.width() // 2)
        y = max(ch // 2, tk_img.height() // 2)
        self.canvas.create_image(x, y, image=self.tk_image, anchor=tk.CENTER)

    # ------------------------------------------------------------------
    # Frame navigation
    # ------------------------------------------------------------------

    def _prev_frame(self):
        if self.current_sld and self.current_frame_idx > 0:
            self.current_frame_idx -= 1
            self._render_current()

    def _next_frame(self):
        if self.current_sld and self.current_frame_idx < len(self.current_sld.frames) - 1:
            self.current_frame_idx += 1
            self._render_current()

    def _on_layer_change(self):
        self.current_layer = self.layer_var.get()
        self._render_current()

    def _on_zoom_change(self):
        self._render_current()

    def _toggle_anim(self):
        if self.anim_running:
            self._stop_anim()
        else:
            self._start_anim()

    def _start_anim(self):
        if not self.current_sld:
            return
        self.anim_running = True
        self.btn_play.configure(text="■ Stop")
        self._anim_step()

    def _stop_anim(self):
        self.anim_running = False
        self.btn_play.configure(text="▶ Play")
        if self.anim_job:
            self.root.after_cancel(self.anim_job)
            self.anim_job = None

    def _anim_step(self):
        if not self.anim_running or not self.current_sld:
            return
        n = len(self.current_sld.frames)
        self.current_frame_idx = (self.current_frame_idx + 1) % n
        self._render_current()

        # Pre-cache the next few frames in the background
        zoom = self.zoom_var.get()
        for offset in range(1, 4):
            future = (self.current_frame_idx + offset) % n
            self._get_tk_image(future, self.current_layer, zoom)

        fps = self.fps_var.get()
        delay = max(16, 1000 // max(1, fps))
        self.anim_job = self.root.after(delay, self._anim_step)

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------

    def _export_current_frame(self):
        if not self.current_sld:
            messagebox.showinfo("No file", "Load an SLD file first.")
            return

        frame = self.current_sld.frames[self.current_frame_idx]
        img = frame_to_image(frame, self.current_layer)
        if img is None:
            messagebox.showinfo("No layer", f"No '{self.current_layer}' layer in this frame.")
            return

        stem = self.current_path.stem if self.current_path else "frame"
        default_name = f"{stem}_frame{self.current_frame_idx:04d}_{self.current_layer}.png"
        path = filedialog.asksaveasfilename(
            defaultextension=".png",
            filetypes=[("PNG", "*.png"), ("All files", "*.*")],
            initialfile=default_name)
        if path:
            img.save(path)
            messagebox.showinfo("Exported", f"Saved to:\n{path}")

    def _export_all(self):
        if not self.current_sld:
            messagebox.showinfo("No file", "Load an SLD file first.")
            return

        out_dir = filedialog.askdirectory(title="Select export folder")
        if not out_dir:
            return

        stem = self.current_path.stem if self.current_path else "sprite"

        # Ask which layers to export
        layers = []
        for layer in ("main", "shadow", "player", "smudge"):
            # Check if any frame has this layer
            has_layer = any(frame_to_image(f, layer) is not None for f in self.current_sld.frames)
            if has_layer:
                layers.append(layer)

        if not layers:
            messagebox.showinfo("No data", "No exportable layers found.")
            return

        try:
            exported = export_all_frames(self.current_sld, out_dir, stem, layers)
            messagebox.showinfo("Export complete",
                                f"Exported {len(exported)} images to:\n{out_dir}")
        except Exception as e:
            messagebox.showerror("Export error", f"Failed to export:\n{e}")

    def _export_spritesheet(self):
        if not self.current_sld:
            messagebox.showinfo("No file", "Load an SLD file first.")
            return

        layer = self.current_layer
        frames_imgs = []
        for f in self.current_sld.frames:
            img = frame_to_image(f, layer)
            if img is not None:
                frames_imgs.append(img)

        if not frames_imgs:
            messagebox.showinfo("No data", f"No '{layer}' layer frames found.")
            return

        # Calculate grid layout — try to keep it roughly square
        import math
        count = len(frames_imgs)
        fw, fh = frames_imgs[0].size
        cols = math.ceil(math.sqrt(count))
        rows = math.ceil(count / cols)

        # Build the spritesheet
        mode = frames_imgs[0].mode
        sheet = Image.new(mode, (cols * fw, rows * fh), (0,) * len(mode))
        for i, img in enumerate(frames_imgs):
            col = i % cols
            row = i // cols
            sheet.paste(img, (col * fw, row * fh))

        stem = self.current_path.stem if self.current_path else "spritesheet"
        default_name = f"{stem}_{layer}_spritesheet.png"
        path = filedialog.asksaveasfilename(
            defaultextension=".png",
            filetypes=[("PNG", "*.png"), ("All files", "*.*")],
            initialfile=default_name)
        if path:
            sheet.save(path)
            messagebox.showinfo("Exported",
                                f"Spritesheet saved ({cols}x{rows} grid, {count} frames):\n{path}")

    def _export_gif(self):
        if not self.current_sld:
            messagebox.showinfo("No file", "Load an SLD file first.")
            return

        layer = self.current_layer
        frames_imgs = []
        for f in self.current_sld.frames:
            img = frame_to_image(f, layer)
            if img is not None:
                frames_imgs.append(img)

        if not frames_imgs:
            messagebox.showinfo("No data", f"No '{layer}' layer frames found.")
            return

        # Prompt for FPS
        fps_dlg = tk.Toplevel(self.root)
        fps_dlg.title("GIF Export — Framerate")
        fps_dlg.geometry("300x120")
        fps_dlg.resizable(False, False)
        fps_dlg.transient(self.root)
        fps_dlg.grab_set()

        ttk.Label(fps_dlg, text="Frames per second:").pack(pady=(16, 4))
        fps_var = tk.IntVar(value=self.fps_var.get())
        fps_spin = ttk.Spinbox(fps_dlg, from_=1, to=60, textvariable=fps_var, width=6)
        fps_spin.pack()

        result = {'confirmed': False}

        def on_ok():
            result['confirmed'] = True
            fps_dlg.destroy()

        ttk.Button(fps_dlg, text="Export", command=on_ok).pack(pady=(12, 0))
        self.root.wait_window(fps_dlg)

        if not result['confirmed']:
            return

        fps = max(1, fps_var.get())
        duration_ms = max(10, 1000 // fps)  # GIF minimum is ~10ms per frame

        stem = self.current_path.stem if self.current_path else "animation"
        default_name = f"{stem}_{layer}.gif"
        path = filedialog.asksaveasfilename(
            defaultextension=".gif",
            filetypes=[("GIF", "*.gif"), ("All files", "*.*")],
            initialfile=default_name)
        if not path:
            return

        # Convert frames for GIF (needs RGBA -> P with transparency)
        gif_frames = []
        for img in frames_imgs:
            if img.mode == 'RGBA':
                # Composite onto transparent-friendly background for GIF
                gif_frame = Image.new('RGBA', img.size, (0, 0, 0, 0))
                gif_frame.paste(img, (0, 0), img)
                gif_frames.append(gif_frame)
            elif img.mode == 'L':
                gif_frames.append(img.convert('RGBA'))
            else:
                gif_frames.append(img)

        try:
            gif_frames[0].save(
                path,
                save_all=True,
                append_images=gif_frames[1:],
                duration=duration_ms,
                loop=0,
                disposal=2,
                transparency=0,
            )
            messagebox.showinfo("Exported",
                                f"GIF saved ({len(gif_frames)} frames, {fps} FPS):\n{path}")
        except Exception as e:
            messagebox.showerror("Export error", f"Failed to export GIF:\n{e}")


def run():
    root = tk.Tk()
    root.tk.call('tk', 'scaling', 1.25)
    app = SLDConverterApp(root)
    root.mainloop()

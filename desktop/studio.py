"""Studio: the easy editor used by the Simple Edit and AI Clipping tabs.

Left   : movie range, parts (or AI clips) with on/off and per-part silence cut.
Centre : live preview. Drag overlays and text with the mouse; pick a colour from the picture for chroma key.
Right  : Aspect & Crop, Colour, Overlay, Text, Silence, Export.
"""
import os, re, math, copy, uuid, queue, shutil, subprocess, threading, traceback
import dialogue
import auto_short
import colour as CL
import tkinter as tk
import project as PRJ
import customtkinter as ctk
from tkinter import filedialog, messagebox
from PIL import Image, ImageTk
import engine as E
import preview as P
import player as PL
import captions as CAP
import pq
from captions_ui import CaptionsMixin
from widgets import (NEON, NEON_D, NEON_H, BLACK, PANEL, FIELD, GREY, TEXT, EDGE, DANGER, DANGER_H,
                     QUIET, QUIET_H, IMG_VID, NumField, Form, FontPicker, conv, open_path, hex_to_rgb)

ENCODE_KEYS = ("resolution", "fps", "codec", "quality", "rate_mode", "bitrate", "audio_bitrate", "enc_speed")


def play_file(path):
    """Plays a file with sound in a small window (ffplay ships with the FFmpeg full build)."""
    player = shutil.which("ffplay")
    if player:
        subprocess.Popen([player, "-autoexit", "-loglevel", "error",
                          "-window_title", "Chauhan Clipping - Preview", path], creationflags=E.NOWIN)
    else:
        from widgets import open_path
        open_path(path)


def tstr(t):
    t = max(0.0, float(t))
    m, s = divmod(t, 60)
    return f"{int(m):02d}:{s:04.1f}"


def eff_item(it, ov=True, txo=None):
    """The overlay / text item as ONE video gets it: None = not shown on this video; a text may have its own words
    on this video (txo = {text uid: {"show": bool, "text": str}} of the part)."""
    if it.get("kind") == "overlay":
        return it if ov else None
    st = (txo or {}).get(it.get("uid"))
    if not st:
        return it
    if not st.get("show", True):
        return None
    own = str(st.get("text", ""))
    return dict(it, text=own) if own.strip() else it


def items_for(items, ov=True, txo=None):
    return [d for d in (eff_item(it, ov, txo) for it in items) if d is not None]


class Studio(CaptionsMixin, ctk.CTkFrame):
    def __init__(self, parent, app, mode):
        super().__init__(parent, fg_color="transparent")
        self.app = app
        self.mode = mode                      # "simple", "ai" or "viral"
        self.cutting = mode in ("ai", "viral")  # silence cut + dialogue clean-up live in these tabs
        self.movie, self.info, self.dur = "", None, 0.0
        self.cfg = E.sanitize({})             # every setting of this tab (colour, crop, export, AI, ...)
        self.cfg["orig_volume"] = 100
        self.items = []                       # overlays and texts; rel_start/rel_end are relative to the part
        self.sel = None
        self.parts = []                       # {"on", "sil", "start", "end", "label"} in movie seconds
        self.part_idx, self.t_rel = 0, 0.0
        self.sil_list, self.sil_key, self.sil_then = [], None, None
        self.pick_mode, self.drag, self.view, self.last_img = False, None, None, None
        self.q = queue.Queue()
        self.eng = None
        self.ai_eng = None
        self.renderer = P.Renderer(lambda img, tok, err: self.q.put(("frame", (img, tok, err))))
        self.player = PL.LivePlayer()                 # live playback with every edit (play / pause)
        self.playing = False
        self.play_after = None
        self.play_from = 0.0
        self.play_loop = tk.BooleanVar(value=False)
        self.play_mute = tk.BooleanVar(value=False)
        self.play_next = tk.BooleanVar(value=False)
        self.pro_fields = {}
        self.token, self.shown = 0, -1
        self.render_after = None
        self._photo = None
        self.movie_paths = {}
        self.boxes = []
        self.sel_vars = {}
        self.cap_init()
        self.build()
        self.refresh_movies()
        self.redraw_items()
        self.after(60, self.poll)

    # ================================================================ layout
    def build(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(self, corner_radius=10)
        top.grid(row=0, column=0, columnspan=3, sticky="ew", padx=6, pady=(4, 6))
        ctk.CTkLabel(top, text="Movie:", text_color=TEXT).pack(side="left", padx=(10, 4))
        self.movie_menu = ctk.CTkOptionMenu(top, values=["(no movie)"], width=340, command=self.on_movie_choice)
        self.movie_menu.pack(side="left", padx=4, pady=8)
        ctk.CTkButton(top, text="Browse...", width=90, command=self.browse).pack(side="left", padx=4)
        ctk.CTkButton(top, text="YouTube link", width=100, command=self.from_link).pack(side="left", padx=4)
        ctk.CTkButton(top, text="Audio tracks", width=100, command=self.open_tracks).pack(side="left", padx=4)
        ctk.CTkButton(top, text="Refresh", width=80, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=self.refresh_movies).pack(side="left", padx=4)
        self.info_lbl = ctk.CTkLabel(top, text="No movie loaded", text_color=GREY)
        self.info_lbl.pack(side="left", padx=12)
        ctk.CTkButton(top, text="Open output folder", width=150, fg_color=QUIET, hover_color=QUIET_H,
                      text_color=TEXT, command=self.open_output).pack(side="right", padx=10)

        self.left = ctk.CTkFrame(self, width=330, corner_radius=10)
        self.left.grid(row=1, column=0, sticky="nsew", padx=(6, 4), pady=(0, 6))
        self.left.grid_propagate(False)
        self.build_left(self.left)

        centre = ctk.CTkFrame(self, corner_radius=10)
        centre.grid(row=1, column=1, sticky="nsew", padx=4, pady=(0, 6))
        centre.grid_rowconfigure(0, weight=1)
        centre.grid_columnconfigure(0, weight=1)
        self.cv = tk.Canvas(centre, bg="#000000", highlightthickness=0, bd=0)
        self.cv.grid(row=0, column=0, sticky="nsew", padx=8, pady=(8, 4))
        self.cv.bind("<Button-1>", lambda e: (self.cv.focus_set(), self.on_press(e)))
        self.cv.bind("<B1-Motion>", self.on_drag)
        self.cv.bind("<ButtonRelease-1>", self.on_release)
        self.cv.bind("<Configure>", lambda e: self.refresh_view())
        bar = ctk.CTkFrame(centre, fg_color="transparent")
        bar.grid(row=1, column=0, sticky="ew", padx=8, pady=(0, 2))
        bar.grid_columnconfigure(1, weight=1)
        self.pos_lbl = ctk.CTkLabel(bar, text="Position: 00:00.0", text_color=TEXT, width=150, anchor="w")
        self.pos_lbl.grid(row=0, column=0, padx=4)
        self.pos_slider = ctk.CTkSlider(bar, from_=0, to=1, command=self.on_pos_slider)
        self.pos_slider.set(0)
        self.pos_slider.grid(row=0, column=1, sticky="ew", padx=6)
        self.pick_btn = ctk.CTkButton(bar, text="Pick colour from picture", width=190,
                                      fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                                      command=self.toggle_pick)
        self.pick_btn.grid(row=0, column=2, padx=4)
        pb = ctk.CTkFrame(centre, fg_color="transparent")
        pb.grid(row=2, column=0, sticky="ew", padx=8, pady=(0, 2))
        ctk.CTkButton(pb, text="|<", width=40, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self.seek_to(0.0)).pack(side="left", padx=2)
        ctk.CTkButton(pb, text="-5s", width=46, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self.seek_by(-5)).pack(side="left", padx=2)
        self.play_btn = ctk.CTkButton(pb, text="▶  Play", width=110, command=self.toggle_play)
        self.play_btn.pack(side="left", padx=2)
        ctk.CTkButton(pb, text="+5s", width=46, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self.seek_by(5)).pack(side="left", padx=2)
        self.play_time = ctk.CTkLabel(pb, text="00:00.0 / 00:00.0", text_color=TEXT, width=130)
        self.play_time.pack(side="left", padx=6)
        ctk.CTkCheckBox(pb, text="Loop", variable=self.play_loop, width=60, text_color=TEXT).pack(side="left", padx=2)
        ctk.CTkCheckBox(pb, text="Next part", variable=self.play_next, width=80, text_color=TEXT).pack(side="left", padx=2)
        ctk.CTkCheckBox(pb, text="Mute", variable=self.play_mute, width=60, text_color=TEXT).pack(side="left", padx=2)
        ctk.CTkLabel(pb, text="Preview", text_color=GREY).pack(side="left", padx=(8, 2))
        pq.menu(pb, self.pq_changed, width=70).pack(side="left", padx=2)
        self.hint = ctk.CTkLabel(centre, text="Play shows the part with every edit, animation and sound. Space = play / "
                                              "pause, arrows = 1 s back / forward (click the picture first). Drag "
                                              "an overlay or text on the picture to move it.",
                                 text_color=GREY, anchor="w", wraplength=700, justify="left")
        self.hint.grid(row=3, column=0, sticky="ew", padx=10, pady=(0, 6))
        self.cv.bind("<space>", lambda e: (self.toggle_play(), "break")[1])
        self.cv.bind("<Left>", lambda e: self.seek_by(-1))
        self.cv.bind("<Right>", lambda e: self.seek_by(1))

        self.head_on = tk.BooleanVar(value=False)      # cut only the first N seconds of every part
        self.head_sec = tk.StringVar(value="3")
        self.dl_on = tk.BooleanVar(value=False)        # dialogue clean-up ON / OFF (same switch in several tabs)
        self.done_names = set()                        # exported parts ("<folder>/<file>"): an export that was stopped continues
        self.resume_on = tk.BooleanVar(value=True)
        self.cur_out = ""
        self.trim_on = tk.BooleanVar(value=False)      # Simple Edit: cut silent / non-talking START of every video
        self.trim_sec = tk.StringVar(value="3")
        self.trim_voice = tk.BooleanVar(value=True)
        self.tend_on = tk.BooleanVar(value=False)      # Simple Edit: cut the silent / non-talking END of every video
        self.tend_sec = tk.StringVar(value="3")
        self.right = ctk.CTkTabview(self, width=410)
        self.right.grid(row=1, column=2, sticky="nsew", padx=(4, 6), pady=(0, 6))
        # Simple Edit is only editing (crop, colour, overlay, text, export): no silence cut and no dialogue clean-up.
        # Those two live in AI Clipping. (Their settings objects are still created, in a hidden frame, so the rest of the
        # program keeps working; they are never used in Simple Edit.)
        cutting = self.cutting
        for name in (("AI Clips",) if self.mode == "viral" else ()) + ("Aspect & Crop", "Colour", "Overlay", "Text", "Captions") + (("Silence",) if cutting else ()) + (("Clean start / end",) if not cutting else ()) + ("Speed & Effects", "Export",) + (("Dialogue",) if cutting else ()):
            self.right.add(name)
        self.build_aspect(self.right.tab("Aspect & Crop"))
        self.build_colour(self.right.tab("Colour"))
        self.build_overlay(self.right.tab("Overlay"))
        self.build_text(self.right.tab("Text"))
        self.build_captions(self.right.tab("Captions"))
        hidden = ctk.CTkFrame(self)
        self.build_silence(self.right.tab("Silence") if cutting else hidden)
        self.build_trim(self.right.tab("Clean start / end") if not cutting else hidden)
        self.build_fx(self.right.tab("Speed & Effects"))
        self.build_export(self.right.tab("Export"))
        self.build_dialogue(self.right.tab("Dialogue") if cutting else hidden)
        if self.mode == "viral":
            self.build_viral_tab(self.right.tab("AI Clips"))
            self.right.set("AI Clips")

    def scroll(self, parent):
        f = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        f.pack(fill="both", expand=True, padx=2, pady=2)
        return f

    # ---------------- left: range / parts (or AI)
    def build_left(self, p):
        ctk.CTkLabel(p, text={"ai": "1. AI FINDS THE CLIPS", "viral": "1. VIRAL CLIPS (AI)"}.get(self.mode, "1. RANGE AND PARTS"),
                     font=ctk.CTkFont(size=13, weight="bold"), text_color=NEON).pack(anchor="w", padx=10, pady=(10, 2))
        if self.mode == "viral":
            self.build_viral_left(p)
        elif self.mode == "simple":
            self.p_start = tk.StringVar(value="0")
            self.p_end = tk.StringVar(value="")
            self.p_count = tk.StringVar(value="3")
            self.p_len = tk.StringVar(value="0")
            grid = ctk.CTkFrame(p, fg_color="transparent")
            grid.pack(fill="x", padx=8)
            rows = [("Start (sec)", self.p_start, "Movie ka kahan se shuru (0 = start)"),
                    ("End (sec)", self.p_end, "Kahan tak (khali = poora movie)"),
                    ("Number of parts", self.p_count, "Kitne parts (ya niche length)"),
                    ("OR part length (sec)", self.p_len, "0 = use the count above")]
            for r, (lbl, var, tip) in enumerate(rows):
                ctk.CTkLabel(grid, text=lbl, text_color=TEXT, anchor="w", width=150).grid(
                    row=r, column=0, sticky="w", pady=3)
                ctk.CTkEntry(grid, textvariable=var, width=110, placeholder_text=tip).grid(
                    row=r, column=1, sticky="w", pady=3)
            ctk.CTkButton(p, text="Make parts", height=36, command=self.make_parts).pack(fill="x", padx=8, pady=6)
        else:
            self.ai_v = {}
            fm = Form(ctk.CTkFrame(p, fg_color="transparent"), self.ai_v, self.cfg)
            box = fm.p
            box.pack(fill="x", padx=8)
            fm.menu("Focus", "focus", E.FOCUS)
            fm.entry("Min clip (sec)", "min_dur")
            fm.entry("Max clip (sec)", "max_dur")
            fm.entry("Min viral score", "min_score")
            fm.entry("Max clips / 10 min", "max_per_chunk")
            fm.entry("Max total (0 = no limit)", "max_total")
            fm.menu("Language", "language", E.LANGS)
            fm.menu("Speech model", "whisper_model", E.WHISPER)
            fm.note("Small model = fast. Medium = more accurate but slower.")
            row = ctk.CTkFrame(p, fg_color="transparent")
            row.pack(fill="x", padx=8, pady=4)
            self.ai_go = ctk.CTkButton(row, text="Find clips with AI", height=36, command=self.find_clips_ai)
            self.ai_go.pack(side="left", fill="x", expand=True)
            self.ai_stop_btn = ctk.CTkButton(row, text="Stop", width=70, height=36, fg_color=DANGER,
                                             hover_color=DANGER_H, text_color=TEXT, state="disabled",
                                             command=self.stop_ai)
            self.ai_stop_btn.pack(side="left", padx=(6, 0))
            self.ai_bar = ctk.CTkProgressBar(p)
            self.ai_bar.set(0)
            self.ai_bar.pack(fill="x", padx=8, pady=(4, 2))
            self.ai_status = ctk.CTkLabel(p, text="Ready", text_color=GREY, anchor="w")
            self.ai_status.pack(fill="x", padx=10)

        ctk.CTkLabel(p, text="PARTS", font=ctk.CTkFont(size=13, weight="bold"), text_color=NEON).pack(
            anchor="w", padx=10, pady=(10, 2))
        bar = ctk.CTkFrame(p, fg_color="transparent")
        bar.pack(fill="x", padx=8)
        ctk.CTkButton(bar, text="Add part", width=90, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=self.add_part).pack(side="left")
        ctk.CTkButton(bar, text="All on", width=70, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self.set_all_parts(True)).pack(side="left", padx=4)
        ctk.CTkButton(bar, text="All off", width=70, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self.set_all_parts(False)).pack(side="left")
        numrow = ctk.CTkFrame(p, fg_color="transparent")
        numrow.pack(fill="x", padx=8, pady=(4, 0))
        ctk.CTkLabel(numrow, text="First part number", text_color=TEXT, width=150, anchor="w").pack(side="left")
        self.num_start = tk.StringVar(value="1")
        ctk.CTkEntry(numrow, textvariable=self.num_start, width=70).pack(side="left")
        self.parts_box = ctk.CTkScrollableFrame(p, height=220)
        self.parts_box.pack(fill="both", expand=True, padx=6, pady=6)
        self.parts_sum = ctk.CTkLabel(p, text="No parts yet", text_color=GREY, anchor="w")
        self.parts_sum.pack(fill="x", padx=10, pady=(0, 8))

    # ---------------- right: aspect & crop (two separate stages)
    def build_aspect(self, tab):
        f = self.scroll(tab)
        self.cfg_v = {}
        self.build_tv(f)
        inner = ctk.CTkFrame(f, fg_color="transparent")
        inner.pack(fill="x")
        fm = Form(inner, self.cfg_v, self.cfg, self.sync_cfg_and_render)
        fm.header("ROTATE & FLIP")
        fm.menu("Rotate", "rotate", E.ROTATIONS)
        fm.check("Flip left-right (mirror)", "flip_h")
        fm.check("Flip up-down", "flip_v")
        fm.header("FREE CROP (cut the edges)")
        fm.note("Cut any amount from each side of the movie (0 = nothing). Done before the crop ratio below.")
        fc = ctk.CTkFrame(f, fg_color="transparent")
        fc.pack(fill="x")
        for key, label in (("crop_l", "Cut left %"), ("crop_r", "Cut right %"), ("crop_t", "Cut top %"),
                           ("crop_b", "Cut bottom %")):
            nf = NumField(fc, label, 0, 45, 0.5, self.cfg[key], "{:.1f}", lambda v, k=key: self.set_cfg(k, v))
            nf.pack(fill="x", padx=6, pady=2)
            self.pro_fields[key] = nf
        inner = ctk.CTkFrame(f, fg_color="transparent")
        inner.pack(fill="x")
        fm = Form(inner, self.cfg_v, self.cfg, self.sync_cfg_and_render)
        fm.header("1. IMPORTED MOVIE - crop it here")
        fm.menu("Crop ratio of the movie", "src_aspect", E.ASPECTS)
        fm.note("This crops the movie you imported. 1:1 = square picture from a 16:9 movie.")
        self.f_zoom = NumField(f, "Zoom in", 1.0, 3.0, 0.05, self.cfg["zoom"], "{:.2f}",
                               lambda v: self.set_cfg("zoom", v))
        self.f_zoom.pack(fill="x", padx=6, pady=3)
        self.f_cx = NumField(f, "Move left-right %", 0, 100, 1, self.cfg["crop_x"], "{:.0f}",
                             lambda v: self.set_cfg("crop_x", v))
        self.f_cx.pack(fill="x", padx=6, pady=3)
        self.f_cy = NumField(f, "Move up-down %", 0, 100, 1, self.cfg["crop_y"], "{:.0f}",
                             lambda v: self.set_cfg("crop_y", v))
        self.f_cy.pack(fill="x", padx=6, pady=3)
        ff = ctk.CTkFrame(f, fg_color="transparent")
        ff.pack(fill="x")
        fm2 = Form(ff, self.cfg_v, self.cfg, self.sync_cfg_and_render)
        fm2.check("Remove black bars from the movie automatically", "auto_crop")
        fm2.header("2. FINAL OUTPUT - the video you export")
        fm2.menu("Output ratio", "aspect", E.ASPECTS)
        fm2.menu("Background of the frame", "fit_mode", E.FIT_MODES)
        fm2.color("Background colour", "bg_color")
        fm2.note("Blur = blurred copy of the movie behind it, Black bars = black, Solid colour = the colour picked "
                 "above, Crop = fill the frame (cuts the edges). Example: movie cropped to 1:1 + output 9:16 = a tall "
                 "video with the square picture in the middle and the background around it.")
        gg = ctk.CTkFrame(f, fg_color="transparent")
        gg.pack(fill="x")
        self.f_blur = NumField(gg, "Blur strength", 5, 60, 1, self.cfg["blur_amount"], "{:.0f}",
                               lambda v: self.set_cfg("blur_amount", v))
        self.f_blur.pack(fill="x", padx=6, pady=3)
        self.f_fscale = NumField(gg, "Movie size in frame %", 30, 100, 1, self.cfg["fit_scale"], "{:.0f}",
                                 lambda v: self.set_cfg("fit_scale", v))
        self.f_fscale.pack(fill="x", padx=6, pady=3)
        self.f_fy = NumField(gg, "Movie up-down in frame %", 0, 100, 1, self.cfg["fit_y"], "{:.0f}",
                             lambda v: self.set_cfg("fit_y", v))
        self.f_fy.pack(fill="x", padx=6, pady=3)
        ctk.CTkLabel(gg, text="Blur strength is used with Blur background. Movie size and up-down position work with "
                              "Blur, Black bars and Solid colour (100 % = as big as the frame allows).",
                     text_color=GREY, wraplength=330, justify="left", anchor="w").pack(anchor="w", padx=8, pady=(0, 6))

    # ---------------- right: speed, fades, effects
    def build_fx(self, tab):
        f = self.scroll(tab)
        self.build_scenes(f)
        ctk.CTkLabel(f, text="SPEED", font=ctk.CTkFont(size=13, weight="bold"), text_color=NEON).pack(
            anchor="w", padx=10, pady=(10, 0))
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=6)
        nf = NumField(row, "Speed (x)", 0.25, 4.0, 0.05, self.cfg["speed"], "{:.2f}", lambda v: self.set_cfg("speed", v))
        nf.pack(fill="x", pady=2)
        self.pro_fields["speed"] = nf
        qr = ctk.CTkFrame(f, fg_color="transparent")
        qr.pack(fill="x", padx=8, pady=2)
        for v in (0.5, 0.75, 1.0, 1.25, 1.5, 2.0):
            ctk.CTkButton(qr, text=f"{v:g}x", width=50, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                          command=lambda v=v: (self.pro_fields["speed"].set(v), self.set_cfg("speed", v))).pack(
                side="left", padx=2)
        ctk.CTkLabel(f, text="The whole video (picture, sound, text) plays faster or slower; the voice keeps its "
                             "pitch. 1.5x of a 60 s part = 40 s video. Play the part to hear it.",
                     text_color=GREY, wraplength=340, justify="left", anchor="w").pack(anchor="w", padx=10, pady=2)
        ctk.CTkLabel(f, text="FADE (start / end)", font=ctk.CTkFont(size=13, weight="bold"), text_color=NEON).pack(
            anchor="w", padx=10, pady=(12, 0))
        for key, label in (("vfade_in", "Fade in from black (s)"), ("vfade_out", "Fade out to black (s)")):
            nf = NumField(f, label, 0, 5, 0.1, self.cfg[key], "{:.1f}", lambda v, k=key: self.set_cfg(k, v))
            nf.pack(fill="x", padx=6, pady=2)
            self.pro_fields[key] = nf
        ctk.CTkLabel(f, text="0 = off. The sound fades with the picture.", text_color=GREY, anchor="w").pack(
            anchor="w", padx=10)
        ctk.CTkLabel(f, text="EFFECTS", font=ctk.CTkFont(size=13, weight="bold"), text_color=NEON).pack(
            anchor="w", padx=10, pady=(12, 0))
        inner = ctk.CTkFrame(f, fg_color="transparent")
        inner.pack(fill="x")
        fm = Form(inner, self.cfg_v, self.cfg, self.sync_cfg_and_render)
        fm.check("Black & white", "fx_bw")
        fm.check("Sepia (old film)", "fx_sepia")
        fm.check("Clean video noise (grainy / dark movies)", "fx_denoise")
        fm.check("Stabilise shaky video (export is slower)", "fx_stab")
        nf = NumField(f, "Blur the whole video", 0, 20, 0.5, self.cfg["fx_blur"], "{:.1f}",
                      lambda v: self.set_cfg("fx_blur", v))
        nf.pack(fill="x", padx=6, pady=2)
        self.pro_fields["fx_blur"] = nf
        ctk.CTkLabel(f, text="Grain, vignette, sharpness and all colour controls are in the Colour tab. Rotate, flip "
                             "and free crop are in Aspect & Crop. Stabilise and noise clean-up are seen in Play and "
                             "the export (not in the still picture).",
                     text_color=GREY, wraplength=340, justify="left", anchor="w").pack(anchor="w", padx=10, pady=(4, 8))

    # ---------------- scene changes: fade transition + every scene's own left-right position
    def build_scenes(self, f):
        import scenes as SN
        self.sc_busy = False
        self.sc_prog = None
        bold = ctk.CTkFont(size=13, weight="bold")
        ctk.CTkLabel(f, text="SCENE CHANGES", font=bold, text_color=NEON).pack(anchor="w", padx=10, pady=(10, 0))
        ctk.CTkLabel(f, text="A scene change is where the movie cuts to a new shot. Both switches below can be "
                             "turned on and off on their own.", text_color=GREY, wraplength=340, justify="left",
                     anchor="w").pack(anchor="w", padx=10, pady=(0, 2))
        inner = ctk.CTkFrame(f, fg_color="transparent")
        inner.pack(fill="x")
        fm = Form(inner, self.cfg_v, self.cfg, self.sc_settings_changed)
        fm.menu("Scene detection", "scene_sens", list(SN.SENS))
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=2)
        self.sc_find_btn = ctk.CTkButton(row, text="Find scenes", width=110, command=self.sc_find)
        self.sc_find_btn.pack(side="left")
        self.sc_status = ctk.CTkLabel(row, text="", text_color=GREY, anchor="w", wraplength=210, justify="left")
        self.sc_status.pack(side="left", padx=8)
        inner = ctk.CTkFrame(f, fg_color="transparent")
        inner.pack(fill="x")
        fm = Form(inner, self.cfg_v, self.cfg, self.sc_settings_changed)
        fm.header("1. Fade transition")
        fm.check("Fade transition at every scene change", "trans_on")
        fm.menu("Transition", "trans_type", list(SN.TYPES))
        for key, label, lo, hi, step in (("trans_sec", "Transition length (s)", 0.2, 2.0, 0.1),
                                         ("trans_min", "No transition when a scene is shorter than (s)", 0, 10, 0.5)):
            nf = NumField(f, label, lo, hi, step, self.cfg[key], "{:.1f}", lambda v, k=key: self.set_cfg(k, v),
                          label_width=150)
            nf.pack(fill="x", padx=6, pady=2)
            self.pro_fields[key] = nf
        ctk.CTkLabel(f, text="The picture fades out and the next scene fades in. The SOUND is not touched. Quick cuts "
                             "(a scene shorter than the number above, e.g. 2-3 s) get no transition. Seen in Play and "
                             "in the export (Auto Short has its own switch in its panel).", text_color=GREY,
                     wraplength=340, justify="left", anchor="w").pack(anchor="w", padx=10, pady=(0, 4))
        inner = ctk.CTkFrame(f, fg_color="transparent")
        inner.pack(fill="x")
        fm = Form(inner, self.cfg_v, self.cfg, self.sc_settings_changed)
        fm.header("2. Every scene's own position (left / right)")
        fm.check("Move every scene left / right on its own", "scene_on")
        self.sc_lbl = ctk.CTkLabel(f, text="", text_color=TEXT, anchor="w", wraplength=340, justify="left")
        self.sc_lbl.pack(anchor="w", padx=10, pady=(2, 2))
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=2)
        ctk.CTkButton(row, text="◀ Previous scene", width=130, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self.sc_jump(-1)).pack(side="left", padx=2)
        ctk.CTkButton(row, text="Next scene ▶", width=130, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self.sc_jump(1)).pack(side="left", padx=2)
        self.sc_x = NumField(f, "This scene left-right %", 0, 100, 1, self.cfg["crop_x"], "{:.0f}", self.sc_set_x,
                             label_width=150)
        self.sc_x.pack(fill="x", padx=6, pady=3)
        qr = ctk.CTkFrame(f, fg_color="transparent")
        qr.pack(fill="x", padx=8, pady=2)
        for txt, v in (("Left", 0), ("Centre", 50), ("Right", 100)):
            ctk.CTkButton(qr, text=txt, width=64, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                          command=lambda v=v: (self.sc_x.set(v), self.sc_set_x(v))).pack(side="left", padx=2)
        ctk.CTkButton(qr, text="Same as main", width=100, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=self.sc_reset_one).pack(side="left", padx=2)
        ctk.CTkButton(f, text="Reset every scene to the main position", fg_color=QUIET, hover_color=QUIET_H,
                      text_color=TEXT, command=self.sc_reset_all).pack(anchor="w", padx=10, pady=2)
        ctk.CTkLabel(f, text="Go to a scene (position slider, Play or the scene buttons), then move it: every frame "
                             "of that scene uses it, the next scene keeps its own. Scenes you did not move use the main "
                             "'Move left-right' (Aspect & Crop). There must be room to move: crop the movie (Aspect & "
                             "Crop > crop ratio 9:16 / 1:1 or zoom) or use output Background = Crop.",
                     text_color=GREY, wraplength=340, justify="left", anchor="w").pack(anchor="w", padx=10, pady=(0, 8))
        try:
            self.sc_refresh()
        except Exception:
            pass

    def sc_settings_changed(self):
        before = (self.cfg.get("scene_on"), self.cfg.get("trans_on"), self.cfg.get("scene_sens"))
        self.sync_cfg_and_render()
        self.sc_refresh()
        after = (self.cfg.get("scene_on"), self.cfg.get("trans_on"), self.cfg.get("scene_sens"))
        if after != before and (after[0] or after[1]) and self.movie and not self.sc_busy:
            import scenes as SN
            a, b = self.sc_range()
            if not SN.scanned(self.movie, a, b, SN.threshold(self.cfg)):
                self.sc_find()

    def sc_range(self):
        """The part of the movie whose scenes are found: the ticked parts (or the whole movie)."""
        ps = [p for p in (self.parts or []) if p.get("on", True)] or ([self.current_part()] if self.movie else [])
        if not ps:
            return 0.0, float(self.dur or 0)
        return max(0.0, min(float(p["start"]) for p in ps)), min(float(self.dur or 1e9), max(float(p["end"]) for p in ps))

    def sc_find(self):
        import scenes as SN
        if not self.movie:
            messagebox.showwarning("Scenes", "Please choose a movie first.")
            return
        if self.sc_busy:
            return
        a, b = self.sc_range()
        thr = SN.threshold(self.cfg)
        movie = self.movie
        self.sc_busy = True
        self.sc_prog = 0.0
        self.sc_find_btn.configure(state="disabled")
        self.sc_status.configure(text="Finding scenes ... 0 %")

        def work():
            err = ""
            try:
                SN.ensure(movie, a, b, thr, progress=lambda fr: setattr(self, "sc_prog", fr))
            except Exception as e:
                err = str(e)
            self.sc_prog = ("done", err)
        threading.Thread(target=work, daemon=True).start()
        self.after(300, self.sc_poll)

    def sc_poll(self):
        v = self.sc_prog
        if isinstance(v, tuple):
            self.sc_busy = False
            self.sc_prog = None
            self.sc_find_btn.configure(state="normal")
            if v[1]:
                self.sc_status.configure(text="Could not find the scenes: " + v[1][-120:])
            self.sc_refresh()
            self.schedule_render()
            return
        if v is not None:
            self.sc_status.configure(text=f"Finding scenes ... {int(v * 100)} %")
        self.after(300, self.sc_poll)

    def sc_now(self):
        part = self.current_part()
        return min(max(0.0, part["start"] + self.t_rel), max(0.0, self.dur - 0.05))

    def sc_cuts(self):
        import scenes as SN
        return SN.all_cuts(self.movie, SN.threshold(self.cfg)) if self.movie else []

    def sc_refresh(self):
        """The scene at the preview position, and its left-right number."""
        import scenes as SN
        if not hasattr(self, "sc_lbl"):
            return
        if not self.movie:
            self.sc_lbl.configure(text="Choose a movie, then press Find scenes.")
            return
        thr = SN.threshold(self.cfg)
        a, b = self.sc_range()
        cuts = self.sc_cuts()
        n_in = len([c for c in cuts if a < c < b]) + 1
        if not self.sc_busy:
            if SN.scanned(self.movie, a, b, thr):
                self.sc_status.configure(text=f"{n_in} scenes in {tstr(a)} - {tstr(b)}")
            else:
                self.sc_status.configure(text="Not searched yet (export finds them by itself)")
        t = self.sc_now()
        s0, s1, idx = SN.scene_bounds(cuts, t, self.dur)
        moved = SN.positions(self.cfg, self.movie).get(SN.tkey(s0))
        x = SN.x_for(self.cfg, self.movie, cuts, t)
        self.sc_lbl.configure(text=f"Scene {idx + 1} of {len(cuts) + 1}:  {tstr(s0)} - {tstr(s1)}   "
                                   f"({'moved to ' + format(x, '.0f') + ' %' if moved is not None else 'main position'})")
        try:
            if abs(float(self.sc_x.get()) - x) > 0.01:
                self.sc_x.set(x)
        except Exception:
            pass

    def sc_set_x(self, v):
        import scenes as SN
        if not self.movie:
            return
        cuts = self.sc_cuts()
        if not cuts and not SN.scanned(self.movie, *self.sc_range(), SN.threshold(self.cfg)):
            messagebox.showinfo("Scenes", "Press 'Find scenes' first, so the program knows where every scene starts.")
            return
        key = SN.tkey(SN.scene_start(cuts, self.sc_now()))
        sx = dict(self.cfg.get("scene_x") or {})
        mk = SN.movie_key(self.movie)
        d = dict(sx.get(mk) or {})
        d[key] = float(v)
        sx[mk] = d
        self.cfg["scene_x"] = sx
        if not self.cfg.get("scene_on") and "scene_on" in self.cfg_v:
            self.cfg_v["scene_on"].set(True)          # moving a scene switches the feature on
        self.cfg["scene_on"] = True
        self.sc_refresh()
        self.schedule_render()

    def sc_reset_one(self):
        import scenes as SN
        if not self.movie:
            return
        key = SN.tkey(SN.scene_start(self.sc_cuts(), self.sc_now()))
        sx = dict(self.cfg.get("scene_x") or {})
        mk = SN.movie_key(self.movie)
        d = dict(sx.get(mk) or {})
        d.pop(key, None)
        sx[mk] = d
        self.cfg["scene_x"] = sx
        self.sc_refresh()
        self.schedule_render()

    def sc_reset_all(self):
        import scenes as SN
        if not self.movie:
            return
        sx = dict(self.cfg.get("scene_x") or {})
        sx.pop(SN.movie_key(self.movie), None)
        self.cfg["scene_x"] = sx
        self.sc_refresh()
        self.schedule_render()

    def sc_jump(self, step):
        """Goes to the start of the previous / next scene."""
        import scenes as SN
        if not self.movie:
            return
        cuts = self.sc_cuts()
        if not cuts:
            if not self.sc_busy:
                self.sc_find()
            return
        t = self.sc_now()
        s0 = SN.scene_start(cuts, t)
        if step < 0:
            target = SN.scene_start(cuts, s0 - 0.05) if s0 > 0 else 0.0
        else:
            nxt = [c for c in cuts if c > t + 0.01]
            if not nxt:
                return
            target = nxt[0]
        target += 0.05
        p = self.current_part()
        if not (p["start"] <= target < p["end"]):
            for i, q in enumerate(self.parts or []):
                if q["start"] <= target < q["end"]:
                    self.select_part(i)
                    p = q
                    break
            else:
                messagebox.showinfo("Scenes", "That scene is outside the parts.")
                return
        self.seek_to(target - p["start"])
        self.sc_refresh()

    # ---------------- right: colour correction (live)
    def build_colour(self, tab):
        f = self.scroll(tab)
        ctk.CTkLabel(f, text="COLOUR CORRECTION (live preview)", font=ctk.CTkFont(size=13, weight="bold"),
                     text_color=NEON).pack(anchor="w", padx=10, pady=(10, 0))
        ctk.CTkLabel(f, text="Every control goes from -100 to +100 (0 = no change). Drag the slider or type a number. "
                             "Double-click a name to reset that control.", text_color=GREY, wraplength=330,
                     justify="left", anchor="w").pack(anchor="w", padx=10, pady=(0, 4))
        self.colour_fields = {}
        self.build_cc_presets(f)
        for section, items in CL.LAYOUT:
            ctk.CTkLabel(f, text=section, font=ctk.CTkFont(size=12, weight="bold"), text_color=NEON,
                         anchor="w").pack(anchor="w", padx=10, pady=(12, 2))
            for key, label in items:
                nf = NumField(f, label, -100, 100, 1, CL.to_ui(key, self.cfg[key]), "{:.0f}",
                              lambda v, k=key: self.set_cfg(k, CL.to_cfg(k, v)), label_width=110, default=0)
                nf.pack(fill="x", padx=6, pady=2)
                self.colour_fields[key] = nf
        ctk.CTkButton(f, text="Reset all colour", fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=self.reset_colour).pack(anchor="w", padx=10, pady=12)

    def reset_colour(self):
        for key, nf in self.colour_fields.items():
            nf.set(0, notify=True)
        self.cc_last = None

    # ---------------- TV screen setup (the video inside the green screen of a photo)
    def build_tv(self, f):
        import tvscreen as TV
        ctk.CTkLabel(f, text="TV SCREEN SETUP (video inside a TV / monitor)", font=ctk.CTkFont(size=13, weight="bold"),
                     text_color=NEON, anchor="w").pack(anchor="w", padx=8, pady=(10, 2))
        self.tv_on = tk.BooleanVar(value=bool(self.cfg.get("tv_on")))
        ctk.CTkSwitch(f, text="Play the video inside the TV screen", variable=self.tv_on, text_color=TEXT,
                      command=lambda: self.set_cfg("tv_on", bool(self.tv_on.get()))).pack(anchor="w", padx=10, pady=2)
        self.tv_grid = ctk.CTkFrame(f, fg_color="transparent")
        self.tv_grid.pack(fill="x", padx=6, pady=2)
        self.tv_thumbs = {}
        self.tv_fill_grid()
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=6, pady=2)
        ctk.CTkButton(row, text="Use my photo ...", width=130, command=self.tv_my_photo).pack(side="left")
        self.tv_lbl = ctk.CTkLabel(row, text="", text_color=GREY, anchor="w", wraplength=200, justify="left")
        self.tv_lbl.pack(side="left", padx=8)
        r = ctk.CTkFrame(f, fg_color="transparent")
        r.pack(fill="x", padx=6, pady=2)
        ctk.CTkLabel(r, text="Video in the screen", text_color=TEXT, width=150, anchor="w").pack(side="left")
        self.tv_fit_v = tk.StringVar(value=self.cfg.get("tv_fit") or TV.FITS[0])
        ctk.CTkOptionMenu(r, values=list(TV.FITS), variable=self.tv_fit_v,
                          command=lambda v: self.set_cfg("tv_fit", v)).pack(side="left", fill="x", expand=True)
        for key, label, lo, hi, step in (("tv_scale", "Video size %", 40, 200, 1), ("tv_x", "Move left-right", -30, 30, 0.5),
                                         ("tv_y", "Move up-down", -30, 30, 0.5)):
            nf = NumField(f, label, lo, hi, step, float(self.cfg.get(key, 100.0 if key == "tv_scale" else 0.0)),
                          "{:.1f}" if step < 1 else "{:.0f}", lambda v, k=key: self.set_cfg(k, v),
                          default=100.0 if key == "tv_scale" else 0.0)
            nf.pack(fill="x", padx=6, pady=2)
            self.pro_fields[key] = nf
        ctk.CTkLabel(f, text="Pick a setup (or your own photo with a GREEN screen in it). The green part is found by "
                             "itself and the video plays in it; colour, crop, text, captions and effects all still "
                             "work. 'Fill the screen' fills it fully, 'Whole video' shows all of the picture, size and "
                             "move fine-tune it. Use 'Crop ratio of the movie' below to choose which part of the movie "
                             "is shown. Works in Auto Short too (it uses Simple Edit's look).",
                     text_color=GREY, wraplength=330, justify="left", anchor="w").pack(anchor="w", padx=8, pady=(2, 6))
        self.tv_show()

    def tv_fill_grid(self):
        import tvscreen as TV
        from PIL import Image, ImageTk
        for w in self.tv_grid.winfo_children():
            w.destroy()
        items = TV.setups()
        cur = self.cfg.get("tv_bg") or ""
        for i, (name, path) in enumerate(items):
            try:
                if name not in self.tv_thumbs:
                    im = Image.open(path)
                    im.thumbnail((60, 106))
                    self.tv_thumbs[name] = ctk.CTkImage(light_image=im, dark_image=im, size=im.size)
                img = self.tv_thumbs[name]
            except Exception:
                img = None
            sel = cur == "builtin:" + name
            b = ctk.CTkButton(self.tv_grid, text=name, image=img, compound="top", width=76, height=140,
                              font=ctk.CTkFont(size=10), fg_color=NEON if sel else QUIET, hover_color=QUIET_H,
                              text_color="#000000" if sel else TEXT,
                              command=lambda n=name: self.tv_choose("builtin:" + n))
            b.grid(row=i // 4, column=i % 4, padx=2, pady=2, sticky="nsew")
        for c in range(4):
            self.tv_grid.grid_columnconfigure(c, weight=1)

    def tv_choose(self, bg):
        self.cfg["tv_bg"] = bg
        if not self.cfg.get("tv_on"):
            self.tv_on.set(True)
            self.cfg["tv_on"] = True
        self.tv_fill_grid()
        self.tv_show()
        self.schedule_render()

    def tv_my_photo(self):
        p = filedialog.askopenfilename(title="Photo with a green screen",
                                       filetypes=[("Pictures", "*.jpg *.jpeg *.png *.webp *.bmp"), ("All files", "*.*")])
        if not p:
            return
        import tvscreen as TV
        try:
            TV.prepare(p, 360, 640)
        except Exception as e:
            messagebox.showerror("TV screen", f"No green screen was found in this picture.\n\n{e}\n\nThe screen must "
                                              "be clearly green (like a green-screen template).")
            return
        self.tv_choose(p)

    def tv_show(self):
        try:
            bg = self.cfg.get("tv_bg") or ""
            name = bg[8:] if bg.startswith("builtin:") else os.path.basename(bg)
            self.tv_lbl.configure(text=("Setup: " + name) if bg else "")
            self.tv_on.set(bool(self.cfg.get("tv_on")))
            self.tv_fit_v.set(self.cfg.get("tv_fit") or "Fill the screen")
        except Exception:
            pass

    # ---------------- CC presets (HDR CC, teal & orange ...), LUTs, before / after
    def build_cc_presets(self, f):
        ctk.CTkLabel(f, text="CC PRESETS (one click)", font=ctk.CTkFont(size=12, weight="bold"), text_color=NEON,
                     anchor="w").pack(anchor="w", padx=10, pady=(10, 2))
        self.cc_last = None
        self.cc_compare = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(f, text="Before / after (split preview)", variable=self.cc_compare, text_color=TEXT,
                        command=self.schedule_render).pack(anchor="w", padx=10, pady=(0, 4))
        self.cc_strength = NumField(f, "Preset strength %", 0, 150, 5, 100, "{:.0f}",
                                    lambda v: self.cc_last and self.apply_cc_preset(self.cc_last), label_width=130,
                                    default=100)
        self.cc_strength.pack(fill="x", padx=6, pady=2)
        self.cc_grid = ctk.CTkFrame(f, fg_color="transparent")
        self.cc_grid.pack(fill="x", padx=6, pady=2)
        self.cc_fill_grid()
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=6, pady=(4, 2))
        ctk.CTkButton(row, text="Save as my preset", width=140, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=self.save_cc_preset).pack(side="left")
        ctk.CTkButton(row, text="Delete my preset", width=130, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=self.delete_cc_preset).pack(side="left", padx=6)
        ctk.CTkLabel(f, text="LUT (.cube file - the colour presets of Premiere / DaVinci / CapCut / Filmora)",
                     text_color=TEXT, anchor="w", wraplength=330, justify="left").pack(anchor="w", padx=10, pady=(10, 2))
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=6, pady=2)
        ctk.CTkButton(row, text="Load .cube LUT ...", width=140, command=self.load_lut).pack(side="left")
        ctk.CTkButton(row, text="Remove", width=80, fg_color=DANGER, hover_color=DANGER_H, text_color=TEXT,
                      command=lambda: self.set_lut("")).pack(side="left", padx=6)
        self.lut_lbl = ctk.CTkLabel(f, text="", text_color=GREY, anchor="w", wraplength=330, justify="left")
        self.lut_lbl.pack(anchor="w", padx=10)
        self.lut_mix = NumField(f, "LUT strength %", 0, 100, 5, float(self.cfg.get("lut_mix", 1.0)) * 100, "{:.0f}",
                                lambda v: self.set_cfg("lut_mix", v / 100.0), label_width=130, default=100)
        self.lut_mix.pack(fill="x", padx=6, pady=2)
        self.show_lut()
        ctk.CTkLabel(f, text="A preset sets the sliders below - change any of them after. HDR detail = more depth "
                             "and texture (faces, hair, buildings). Shadows teal / Highlights orange = the film look; "
                             "minus = the other way (warm shadows, cool sky).",
                     text_color=GREY, wraplength=330, justify="left", anchor="w").pack(anchor="w", padx=10, pady=(4, 0))

    def cc_user(self):
        try:
            return dict(self.app.prefs.get("cc_presets") or {})
        except Exception:
            return {}

    def cc_fill_grid(self):
        for w in self.cc_grid.winfo_children():
            w.destroy()
        names = list(CL.PRESETS) + [n for n in self.cc_user() if n not in CL.PRESETS]
        user = self.cc_user()
        for i, name in enumerate(names):
            mine = name in user
            b = ctk.CTkButton(self.cc_grid, text=("* " if mine else "") + name, height=28, anchor="w",
                              fg_color=QUIET if not mine else "#3B3F8F", hover_color=QUIET_H, text_color=TEXT,
                              command=lambda n=name: self.apply_cc_preset(n))
            b.grid(row=i // 2, column=i % 2, sticky="ew", padx=2, pady=2)
        self.cc_grid.grid_columnconfigure(0, weight=1)
        self.cc_grid.grid_columnconfigure(1, weight=1)

    def apply_cc_preset(self, name):
        ui = CL.preset_ui(name, float(self.cc_strength.get()), self.cc_user())
        for key, nf in self.colour_fields.items():
            nf.set(ui.get(key, 0.0), notify=True)
        self.cc_last = name

    def save_cc_preset(self):
        d = ctk.CTkInputDialog(text="Name of your preset:", title="Save colour preset")
        name = (d.get_input() or "").strip()
        if not name:
            return
        vals = {k: round(CL.to_ui(k, self.cfg[k]), 1) for k in CL.KEYS if abs(CL.to_ui(k, self.cfg[k])) > 0.05}
        try:
            self.app.prefs.setdefault("cc_presets", {})[name] = vals
            PRJ.write_prefs(self.app.prefs)
        except Exception as e:
            messagebox.showerror("Preset", f"Could not save: {e}")
            return
        self.cc_fill_grid()

    def delete_cc_preset(self):
        user = self.cc_user()
        if not user:
            messagebox.showinfo("Preset", "You have no own presets yet (Save as my preset).")
            return
        d = ctk.CTkInputDialog(text="Name of your preset to delete:\n" + ", ".join(user), title="Delete preset")
        name = (d.get_input() or "").strip()
        if name in user:
            del self.app.prefs["cc_presets"][name]
            PRJ.write_prefs(self.app.prefs)
            self.cc_fill_grid()

    def load_lut(self):
        p = filedialog.askopenfilename(title="Choose a .cube LUT", filetypes=[("3D LUT", "*.cube"), ("All files", "*.*")])
        if not p:
            return
        try:
            CL.read_cube(p)
        except Exception as e:
            messagebox.showerror("LUT", f"This file is not a 3D .cube LUT:\n{e}")
            return
        self.set_lut(p)

    def set_lut(self, p):
        self.cfg["lut_path"] = p
        self.show_lut()
        self.schedule_render()

    def show_lut(self):
        p = self.cfg.get("lut_path") or ""
        try:
            self.lut_lbl.configure(text=("LUT: " + os.path.basename(p)) if p else "No LUT",
                                   text_color=TEXT if p and os.path.isfile(p) else GREY)
            self.lut_mix.set(float(self.cfg.get("lut_mix", 1.0)) * 100)
        except Exception:
            pass

    # ---------------- right: overlays (photo / video / GIF with background removal)
    def build_overlay(self, tab):
        self.ov_tab = tab
        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.pack(fill="x", padx=6, pady=(8, 2))
        ctk.CTkButton(bar, text="+ Add photo / video", command=lambda: self.add_item("overlay")).pack(side="left")
        ctk.CTkButton(bar, text="Remove", width=90, fg_color=DANGER, hover_color=DANGER_H, text_color=TEXT,
                      command=self.remove_selected).pack(side="right")
        sel = ctk.CTkFrame(tab, fg_color="transparent")
        sel.pack(fill="x", padx=6, pady=(2, 0))
        ctk.CTkButton(sel, text="Overlay: all videos", width=140, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self.set_all_overlays(True)).pack(side="left")
        ctk.CTkButton(sel, text="Overlay: no video", width=130, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self.set_all_overlays(False)).pack(side="left", padx=6)
        self.ov_sum = ctk.CTkLabel(tab, text="Make parts first, then choose which videos get overlays.",
                                   text_color=GREY, wraplength=380, justify="left", anchor="w")
        self.ov_sum.pack(fill="x", padx=8, pady=(2, 0))
        self.ov_list = ctk.CTkScrollableFrame(tab, height=110, label_text="Overlays on this part")
        self.ov_list.pack(fill="x", padx=6, pady=4)
        self.ov_editor = ctk.CTkScrollableFrame(tab)
        self.ov_editor.pack(fill="both", expand=True, padx=6, pady=(2, 6))

    def build_text(self, tab):
        self.tx_tab = tab
        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.pack(fill="x", padx=6, pady=(8, 2))
        ctk.CTkButton(bar, text="+ Add text", command=lambda: self.add_item("text")).pack(side="left")
        ctk.CTkButton(bar, text="+ Add part number", command=lambda: self.add_item("number")).pack(
            side="left", padx=6)
        ctk.CTkButton(bar, text="Remove", width=90, fg_color=DANGER, hover_color=DANGER_H, text_color=TEXT,
                      command=self.remove_selected).pack(side="right")
        ctk.CTkLabel(tab, text="Part number: every part gets its own number in order (1, 2, 3 ...), starting from "
                               "'First part number' in the Parts panel. Drag it with the mouse in the preview. It is "
                               "a normal text, so font, colour, size, outline, shadow and box all work. Write "
                               "{n} anywhere in a text (for example Part {n}).",
                     text_color=GREY, wraplength=360, justify="left", anchor="w").pack(anchor="w", padx=8, pady=(0, 2))
        self.tx_list = ctk.CTkScrollableFrame(tab, height=110, label_text="Texts on this part")
        self.tx_list.pack(fill="x", padx=6, pady=4)
        self.tx_editor = ctk.CTkScrollableFrame(tab)
        self.tx_editor.pack(fill="both", expand=True, padx=6, pady=(2, 6))

    # ---------------- right: clean start (Simple Edit)
    def build_trim(self, tab):
        f = self.scroll(tab)
        ctk.CTkSwitch(f, text="Cut the silent / non-talking START of every video", variable=self.trim_on,
                      text_color=TEXT).pack(anchor="w", padx=10, pady=(10, 4))
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=10, pady=4)
        ctk.CTkLabel(row, text="Look only at the first", text_color=TEXT).pack(side="left")
        ctk.CTkEntry(row, width=48, textvariable=self.trim_sec).pack(side="left", padx=6)
        ctk.CTkLabel(row, text="seconds of every video", text_color=TEXT).pack(side="left")
        ctk.CTkCheckBox(f, text="Also cut a start with music / noise but nobody talking (uses voice detection)",
                        variable=self.trim_voice, text_color=TEXT).pack(anchor="w", padx=10, pady=4)
        ctk.CTkLabel(f, text="If a video begins with a silent (or not talking) stretch, the video starts where the "
                             "talking starts. Only the beginning is checked and cut - never the middle or the end. "
                             "At most the seconds above are cut. Applies to every ticked part when you export. "
                             "Switch it OFF and nothing is cut.",
                     text_color=GREY, wraplength=340, justify="left").pack(anchor="w", padx=10, pady=4)
        ctk.CTkSwitch(f, text="Cut the silent / non-talking END of every video", variable=self.tend_on,
                      text_color=TEXT).pack(anchor="w", padx=10, pady=(14, 4))
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=10, pady=4)
        ctk.CTkLabel(row, text="Look only at the last", text_color=TEXT).pack(side="left")
        ctk.CTkEntry(row, width=48, textvariable=self.tend_sec).pack(side="left", padx=6)
        ctk.CTkLabel(row, text="seconds of every video", text_color=TEXT).pack(side="left")
        ctk.CTkLabel(f, text="The video ends right after the last words (a short natural pause stays). Only the end is "
                             "checked - the middle is never cut. The 'music / noise' tick above counts here too.",
                     text_color=GREY, wraplength=340, justify="left").pack(anchor="w", padx=10, pady=4)
        ctk.CTkButton(f, text="Test on the part shown in the preview", height=36, command=self.trim_test).pack(
            fill="x", padx=10, pady=(8, 4))
        self.trim_result = ctk.CTkLabel(f, text="", text_color=GREY, wraplength=340, justify="left", anchor="w")
        self.trim_result.pack(fill="x", padx=10, pady=4)

    def trim_seconds(self, var=None):
        try:
            return max(0.5, float(str((var or self.trim_sec).get()).replace(",", ".")))
        except ValueError:
            return 3.0

    @staticmethod
    def trim_both(movie, a, b, head, tail, voice, log):
        """head / tail: seconds to look at (None = off). Returns (new_start, new_end, [info texts]). Worker thread."""
        work = os.path.join(E.OUTPUT_DIR, "_trim_work")
        info, new_a, new_b = [], a, b
        try:
            if head is not None:
                new_a, why = dialogue.trim_start(movie, a, b, head, voice, -35.0, work, log)
                info.append(f"start: {why}")
            if tail is not None:
                new_b, why = dialogue.trim_end(movie, new_a, b, tail, voice, -35.0, work, log)
                info.append(f"end: {why}")
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return new_a, new_b, info

    @staticmethod
    def trim_one(movie, a, b, seconds, voice, log):
        """No tkinter variables in here: this runs in a worker thread."""
        work = os.path.join(E.OUTPUT_DIR, "_trim_work")
        try:
            return dialogue.trim_start(movie, a, b, seconds, voice, -35.0, work, log)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def trim_test(self):
        if not self.movie:
            messagebox.showwarning("Clean start", "Please choose a movie first.")
            return
        part = dict(self.current_part())
        movie, n = self.movie, self.part_idx + 1
        head, tail = self.trim_seconds(), self.trim_seconds(self.tend_sec)
        voice = bool(self.trim_voice.get())
        self.trim_result.configure(text="Checking the start and the end of the shown part ...")

        def work():
            try:
                a, b, info = self.trim_both(movie, part["start"], part["end"], head, tail, voice, lambda m: None)
                self.q.put(("trim", f"Part {n}: " + "; ".join(info) +
                            f"  ->  {b - a:.1f}s of {part['end'] - part['start']:.1f}s kept"))
            except Exception as e:
                self.q.put(("trim", f"Part {n}: check failed ({str(e)[:160]})"))
        threading.Thread(target=work, daemon=True).start()

    def trim_prepare(self, movie, log, items_snapshot):
        """Simple Edit: for ONE part at a time, moves its start to where the talking starts (only the first seconds
        are looked at). Texts and overlays are re-timed from the new start."""
        if self.mode != "simple" or not (self.trim_on.get() or self.tend_on.get()):
            return None
        # read here: prep runs in a worker thread
        head = self.trim_seconds() if self.trim_on.get() else None
        tail = self.trim_seconds(self.tend_sec) if self.tend_on.get() else None
        voice = bool(self.trim_voice.get())

        def prep(plan):
            a, b = plan["start"], plan["end"]
            new, new_b, info = self.trim_both(movie, a, b, head, tail, voice, log)
            log(f"Clean start / end: {plan['file']} - " + "; ".join(info))
            if new <= a and new_b >= b:
                return plan
            ovs, txs = auto_short.relative_items(items_for(items_snapshot, plan.get("ov", True), plan.get("txo")),
                                                 new_b - new, plan["number"])
            off = lambda L: [dict(d, start=d["start"] + new, end=d["end"] + new) for d in L]
            return dict(plan, start=new, end=new_b, pieces=[(new, new_b - new)], overlays=off(ovs), texts=off(txs))
        return prep

    # ---------------- right: silence
    def build_silence(self, tab):
        f = self.scroll(tab)
        self.sil_on = tk.BooleanVar(value=True)
        ctk.CTkSwitch(f, text="Cut long silent pauses (only in ticked parts)", variable=self.sil_on,
                      text_color=TEXT, command=lambda: self.update_cut_info()).pack(anchor="w", padx=10, pady=(10, 4))
        self.head_row(f)
        ctk.CTkLabel(f, text="SETTINGS", font=ctk.CTkFont(size=13, weight="bold"), text_color=NEON).pack(
            anchor="w", padx=10, pady=(6, 2))
        self.sil_db = NumField(f, "Quiet below (dB)", -60, -20, 1, -35, "{:.0f}", self.sil_changed, label_width=150)
        self.sil_db.pack(fill="x", padx=6, pady=3)
        self.sil_min = NumField(f, "Silence longer than (s)", 0.5, 10, 0.5, 2.0, "{:.1f}", self.sil_changed,
                                label_width=150)
        self.sil_min.pack(fill="x", padx=6, pady=3)
        self.sil_pad = NumField(f, "Keep around speech (s)", 0.0, 1.0, 0.05, 0.25, "{:.2f}", self.sil_changed,
                                label_width=150)
        self.sil_pad.pack(fill="x", padx=6, pady=3)
        ctk.CTkLabel(f, text="Default: silence of 2 seconds or more (quieter than -35 dB) is cut. The amount kept "
                             "around speech stops words from being clipped.",
                     text_color=GREY, wraplength=340, justify="left").pack(anchor="w", padx=10, pady=4)
        ctk.CTkButton(f, text="Scan this movie for silence", height=36, command=self.scan_silence).pack(
            fill="x", padx=10, pady=(8, 4))
        self.sil_summary = ctk.CTkLabel(f, text="Not scanned yet", text_color=GREY, wraplength=340,
                                        justify="left", anchor="w")
        self.sil_summary.pack(fill="x", padx=10, pady=4)
        self.sil_text = ctk.CTkTextbox(f, height=160)
        self.sil_text.pack(fill="x", padx=10, pady=(4, 10))

    # ---------------- right: export
    def build_export(self, tab):
        f = self.scroll(tab)
        self.exp_v = {}
        if self.cutting:
            ctk.CTkLabel(f, text="CUTTING (ON / OFF)", font=ctk.CTkFont(size=13, weight="bold"),
                         text_color=NEON).pack(anchor="w", padx=10, pady=(10, 2))
            ctk.CTkSwitch(f, text="Cut silent pauses", variable=self.sil_on, text_color=TEXT,
                          command=self.update_cut_info).pack(anchor="w", padx=10, pady=4)
            ctk.CTkSwitch(f, text="Dialogue clean-up (keep only talking)", variable=self.dl_on, text_color=TEXT,
                          command=self.update_cut_info).pack(anchor="w", padx=10, pady=4)
            self.head_row(f)
            self.cut_info = ctk.CTkLabel(f, text="", text_color=GREY, wraplength=360, justify="left", anchor="w")
            self.cut_info.pack(fill="x", padx=10, pady=(0, 6))
        self.preset_menu = ctk.CTkOptionMenu(f, values=list(E.EXPORT_PRESETS), command=self.apply_export_preset)
        self.preset_menu.set("Quick preset - choose one ...")
        self.preset_menu.pack(fill="x", padx=10, pady=(10, 0))
        inner = ctk.CTkFrame(f, fg_color="transparent")   # grid rows live here, pack rows below
        inner.pack(fill="x")
        fm = Form(inner, self.exp_v, self.cfg)
        fm.header("Video quality")
        fm.menu("Resolution (short side)", "resolution", E.RES)
        fm.menu("Frame rate", "fps", E.FPS)
        fm.menu("Codec", "codec", E.CODECS)
        fm.menu("Export speed", "enc_speed", E.ENC_SPEEDS)
        fm.menu("Quality (encoder speed / detail)", "quality", list(E.QUALITY))
        fm.menu("Bitrate mode", "rate_mode", E.RATE_MODES)
        fm.combo("Bitrate (kbps)", "bitrate", E.BITRATES)
        fm.menu("Audio bitrate", "audio_bitrate", E.ABR)
        fm.menu("Parts at the same time (faster)", "parallel", ["1", "2", "3", "4"])
        fm.note("Export speed 'Fast' is about 3x faster with the CPU codec (and faster with the GPU) - the bitrate "
                "and quality number stay the same; 'Best detail' is the old slow way. ")
        fm.note("Parts at the same time: 2 = two parts are exported together (much faster with the NVIDIA codec; "
                "use 1 on a weak computer). Exact bitrate: the file gets the bitrate you type (50000 kbps = 50 Mbps) - this is what the file's "
                "Properties > Details shows. The file size is bitrate x length. Quality mode: constant quality, the "
                "number is only an upper limit, so simple scenes can end up far below it. "
                "Resolution 'Original' keeps your movie's own size. NVIDIA codecs use the GTX GPU; if the GPU fails "
                "the CPU codec is used automatically.")
        ctk.CTkLabel(f, text="PREVIEW (see your edit before exporting)", font=ctk.CTkFont(size=13, weight="bold"),
                     text_color=NEON).pack(anchor="w", padx=10, pady=(12, 2))
        ctk.CTkButton(f, text="Play selected part with sound", height=36, fg_color=QUIET, hover_color=QUIET_H,
                      text_color=TEXT, command=lambda: self.play_preview(False)).pack(fill="x", padx=10, pady=3)
        ctk.CTkButton(f, text="Play whole edit (all ticked parts)", height=36, fg_color=QUIET, hover_color=QUIET_H,
                      text_color=TEXT, command=lambda: self.play_preview(True)).pack(fill="x", padx=10, pady=3)
        ctk.CTkCheckBox(f, text="If an export was stopped, continue where it stopped (skip parts already exported)",
                        variable=self.resume_on, text_color=TEXT, command=self.update_resume_label).pack(
            anchor="w", padx=10, pady=(12, 0))
        self.resume_lbl = ctk.CTkLabel(f, text="", text_color=GREY, wraplength=360, justify="left", anchor="w")
        self.resume_lbl.pack(fill="x", padx=10, pady=(0, 0))
        self.exp_go = ctk.CTkButton(f, text="EXPORT SELECTED PARTS", height=44,
                                    font=ctk.CTkFont(size=14, weight="bold"), command=lambda: self.export())
        self.exp_go.pack(fill="x", padx=10, pady=(6, 4))
        self.exp_stop = ctk.CTkButton(f, text="Stop", height=34, fg_color=DANGER, hover_color=DANGER_H,
                                      text_color=TEXT, state="disabled", command=self.stop_export)
        self.exp_stop.pack(fill="x", padx=10, pady=4)
        self.exp_bar = ctk.CTkProgressBar(f)
        self.exp_bar.set(0)
        self.exp_bar.pack(fill="x", padx=10, pady=(8, 2))
        self.exp_status = ctk.CTkLabel(f, text="Ready", text_color=GREY, anchor="w")
        self.exp_status.pack(fill="x", padx=10)
        self.exp_log = ctk.CTkTextbox(f, height=180)
        self.exp_log.pack(fill="x", padx=10, pady=(4, 10))
        self.update_cut_info()

    def head_row(self, parent):
        """'Only the first N seconds of every part' - the same two variables are shown in the Export, Silence and
        Dialogue tabs."""
        hr = ctk.CTkFrame(parent, fg_color="transparent")
        hr.pack(fill="x", padx=10, pady=4)
        ctk.CTkSwitch(hr, text="Apply only to the first", variable=self.head_on, text_color=TEXT,
                      command=self.cut_changed).pack(side="left")
        ctk.CTkEntry(hr, width=48, textvariable=self.head_sec).pack(side="left", padx=6)
        ctk.CTkLabel(hr, text="seconds of every part (rest stays normal)", text_color=TEXT).pack(side="left")
        if not getattr(self, "_head_traced", False):
            self._head_traced = True
            self.head_sec.trace_add("write", lambda *a: self.cut_changed())

    def cut_changed(self):
        try:
            self.update_cut_info()
            self.update_sil_summary()
        except Exception:
            pass

    def head_seconds(self):
        try:
            return max(0.5, float(str(self.head_sec.get()).replace(",", ".")))
        except ValueError:
            return 3.0

    def head_end(self, start, end):
        """End of the part that gets cut (None = the whole part)."""
        if not self.head_on.get():
            return None
        h = start + self.head_seconds()
        return h if h < end - 0.05 else None

    def with_tail(self, pieces, start, end):
        h = self.head_end(start, end)
        return pieces if h is None else list(pieces) + [(h, end - h)]

    def update_cut_info(self):
        """Shows what the export button will do with the two switches."""
        if not self.cutting:
            return
        dl, sl = bool(self.dl_on.get()), bool(self.sil_on.get())
        if dl:
            msg = ("Dialogue clean-up is ON: only the talking is kept in every ticked part (silence and pauses are "
                   "removed).")
        elif sl:
            msg = "Silence cut is ON: long silent pauses are removed from the ticked parts (parts with 'cut silence' ticked)."
        else:
            msg = "Both OFF: the movie is only converted into parts. Nothing is removed - no silence, no dialogue cut."
        if (dl or sl) and self.head_on.get():
            msg += f"  Only the first {self.head_seconds():g} s of every part is cut; the rest of the part stays as it is."
        try:
            self.cut_info.configure(text=msg)
            self.exp_go.configure(text="EXPORT SELECTED PARTS" + (" (DIALOGUE CLEAN-UP)" if dl else " (SILENCE CUT)" if sl else " (PLAIN PARTS)"))
        except Exception:
            pass

    # ---------------- right: dialogue clean-up (only the selected parts)
    def apply_export_preset(self, name):
        for k, v in E.EXPORT_PRESETS.get(name, {}).items():
            if k in self.exp_v:
                self.exp_v[k].set(v)

    def build_dialogue(self, tab):
        f = self.scroll(tab)
        ctk.CTkLabel(f, text="DIALOGUE CLEAN-UP (selected parts only)", font=ctk.CTkFont(size=13, weight="bold"),
                     text_color=NEON).pack(anchor="w", padx=10, pady=(10, 2))
        ctk.CTkLabel(f, text="Works only on the ticked parts' time ranges, so it is fast. Every ticked part gets "
                             "its own clean-up and is exported with it.", text_color=GREY, wraplength=360,
                     justify="left").pack(anchor="w", padx=10, pady=(0, 6))
        ctk.CTkSwitch(f, text="Dialogue clean-up ON (the Export tab's export button uses it)", variable=self.dl_on,
                      text_color=TEXT, command=lambda: self.update_cut_info()).pack(anchor="w", padx=10, pady=(0, 6))
        self.head_row(f)
        self.dl_denoise = tk.BooleanVar(value=True)
        self.dl_vad = tk.BooleanVar(value=True)
        self.dl_whisper = tk.BooleanVar(value=False)
        for var, text in ((self.dl_denoise, "Noise reduction (FFmpeg)"),
                          (self.dl_vad, "Keep only talking (Silero AI, else built-in detector)"),
                          (self.dl_whisper, "Text editing with faster-whisper (word list below)")):
            ctk.CTkCheckBox(f, text=text, variable=var, text_color=TEXT).pack(anchor="w", padx=10, pady=3)
        self.dl_pad = NumField(f, "Speech padding (ms)", 0, 500, 10, 150, "{:.0f}", None, label_width=170)
        self.dl_pad.pack(fill="x", padx=6, pady=3)
        self.dl_minsil = NumField(f, "Minimum silence (ms)", 50, 1000, 10, 300, "{:.0f}", None, label_width=170)
        self.dl_minsil.pack(fill="x", padx=6, pady=3)
        self.dl_minpiece = NumField(f, "Shortest clip (s)", 0, 5, 0.1, dialogue.MIN_PIECE, "{:.1f}", None,
                                    label_width=170)
        self.dl_minpiece.pack(fill="x", padx=6, pady=3)
        ctk.CTkLabel(f, text="Shortest clip: a dialogue piece shorter than this is made longer with the sound and "
                             "picture around it, so no 0.2 second flash cuts are left (1.0 is a good value).",
                     text_color=GREY, wraplength=360, justify="left").pack(anchor="w", padx=10, pady=(0, 4))
        self.dl_scan = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(f, text="Scan the picture: skip fast-cut montage, cut on shot changes (slower)",
                        variable=self.dl_scan, text_color=TEXT).pack(anchor="w", padx=10, pady=3)
        ctk.CTkLabel(f, text="Words to remove (comma separated)", text_color=TEXT, anchor="w").pack(
            anchor="w", padx=10, pady=(8, 0))
        self.dl_remove = tk.StringVar(value="um, uh")
        ctk.CTkEntry(f, textvariable=self.dl_remove).pack(fill="x", padx=10, pady=2)
        ctk.CTkLabel(f, text="Language code (blank = auto, e.g. hi or en)", text_color=TEXT, anchor="w").pack(
            anchor="w", padx=10, pady=(6, 0))
        self.dl_lang = tk.StringVar(value="")
        ctk.CTkEntry(f, textvariable=self.dl_lang, width=120).pack(anchor="w", padx=10, pady=2)
        ctk.CTkLabel(f, text="Wherever nobody is talking, BOTH the picture and the sound are cut, so you get one "
                             "continuous talking video. Picture and sound are cut together in one pass (always in "
                             "sync) and every cut has a 20 ms fade (no clicks). Overlay and text times count from "
                             "the start of the joined clip. Parts exported this way skip the silence cut, because "
                             "the dialogue detection already removes the silence.",
                     text_color=GREY, wraplength=360, justify="left").pack(anchor="w", padx=10, pady=6)
        ctk.CTkButton(f, text="EXPORT TICKED PARTS WITH DIALOGUE CLEAN-UP", height=44,
                      font=ctk.CTkFont(size=13, weight="bold"),
                      command=lambda: self.export(with_dialogue=True)).pack(fill="x", padx=10, pady=(8, 6))

    def dialogue_opts(self):
        try:
            return dict(denoise=bool(self.dl_denoise.get()), vad=bool(self.dl_vad.get()),
                        whisper=bool(self.dl_whisper.get()), remove_words=self.dl_remove.get(),
                        language=self.dl_lang.get().strip(), pad_ms=int(self.dl_pad.get()),
                        min_sil_ms=int(self.dl_minsil.get()), min_piece=float(self.dl_minpiece.get()),
                        scan_picture=bool(self.dl_scan.get()))
        except ValueError:
            raise ValueError("Enter the padding and silence values as numbers.")

    # ================================================================ movie
    def refresh_movies(self):
        names, self.movie_paths = [], {}
        for p in E.list_movies():
            n = os.path.basename(p)
            names.append(n)
            self.movie_paths[n] = p
        if not names:
            names = ["(no movie - put files in input_movies)"]
        self.movie_menu.configure(values=names)
        if self.movie:
            self.movie_menu.set(os.path.basename(self.movie))

    def from_link(self):
        """Download a YouTube (Instagram, Facebook, X ...) video into input_movies and open it."""
        import ytdl

        def done(path):
            self.refresh_movies()
            self.load_movie(path)
        ytdl.ask_and_download(self, done)

    def browse(self):
        p = filedialog.askopenfilename(filetypes=[("Video", "*.mp4 *.mkv *.avi *.mov *.wmv *.webm *.m4v *.ts")])
        if p:
            self.load_movie(p)

    def open_tracks(self):
        """Keep / remove audio languages and subtitle tracks of the movie (saved as a new file)."""
        if not self.movie:
            messagebox.showwarning("Audio tracks", "Choose a movie first.")
            return
        import tracks_ui

        def saved(p):
            self.refresh_movies()
            self.load_movie(p)
        self.tracks_win = tracks_ui.TracksWindow(self, self.movie, saved)

    def on_movie_choice(self, name):
        if name in self.movie_paths:
            self.load_movie(self.movie_paths[name])

    def load_movie(self, path):
        if getattr(self, "playing", False):
            self.stop_play(render=False)
        try:
            info = E.probe_info(path)
        except Exception as e:
            messagebox.showerror("Movie", f"This movie could not be opened:\n{e}")
            return
        self.movie, self.info, self.dur = path, info, float(info["duration"])
        if os.path.basename(path) in self.movie_paths:
            self.movie_menu.set(os.path.basename(path))
        self.info_lbl.configure(text=f"{info['w']}x{info['h']}  |  {self.dur / 60:.1f} min  |  "
                                     f"{'with audio' if info.get('has_audio') else 'NO audio'}")
        self.items, self.sel = [], None
        self.parts, self.part_idx, self.t_rel = [], 0, 0.0
        self.sil_list, self.sil_key = [], None
        self.sil_summary.configure(text="Not scanned yet")
        self.sil_text.delete("1.0", "end")
        if self.mode == "simple":
            self.p_end.set("")
        try:
            self.cap_auto_find()
        except Exception:
            pass
        self.refresh_parts()
        self.redraw_items()
        self.refresh_editors()
        self.select_part(0)

    def open_output(self):
        os.makedirs(E.OUTPUT_DIR, exist_ok=True)
        open_path(E.OUTPUT_DIR)

    # ================================================================ cfg helpers
    def set_cfg(self, key, value):
        self.cfg[key] = value
        self.schedule_render()

    def sync_cfg_and_render(self):
        for k, var in self.cfg_v.items():
            try:
                self.cfg[k] = conv(E.DEFAULTS[k], var.get())
            except (ValueError, Exception):
                pass
        self.schedule_render()

    def sync_export(self):
        for k, var in self.exp_v.items():
            self.cfg[k] = conv(E.DEFAULTS[k], var.get())

    # ================================================================ parts
    def make_parts(self):
        if not self.movie:
            messagebox.showwarning("Parts", "Please choose a movie first (top bar).")
            return
        try:
            a = max(0.0, float(self.p_start.get() or 0))
            b = float(self.p_end.get()) if self.p_end.get().strip() else self.dur
            b = min(b, self.dur)
            count = int(float(self.p_count.get() or 1))
            length = float(self.p_len.get() or 0)
        except ValueError:
            messagebox.showerror("Parts", "Enter Start, End, count and length as numbers.")
            return
        if b <= a + 0.5:
            messagebox.showerror("Parts", "End, Start se kaafi bada hona chahiye.")
            return
        spans = []
        if length > 0:
            if length < 2:
                messagebox.showerror("Parts", "Part length kam se kam 2 second honi chahiye.")
                return
            t = a
            while t < b - 0.5:
                spans.append((t, min(length, b - t)))
                t += length
        else:
            count = max(1, min(count, 500))
            piece = (b - a) / count
            spans = [(a + i * piece, piece) for i in range(count)]
        self.parts = [{"on": True, "sil": True, "ov": True, "start": round(t, 3), "end": round(t + d, 3),
                       "label": ""}
                      for t, d in spans]
        self.refresh_parts()
        self.select_part(0)

    def add_part(self):
        if not self.movie:
            return
        last = self.parts[-1]["end"] if self.parts else 0.0
        st = min(last, max(0.0, self.dur - 1))
        self.parts.append({"on": True, "sil": True, "ov": True, "start": round(st, 3),
                           "end": round(min(self.dur, st + 30), 3), "label": ""})
        self.refresh_parts()

    def set_all_parts(self, on):
        for p in self.parts:
            p["on"] = on
        self.refresh_parts()

    def refresh_parts(self):
        for w in self.parts_box.winfo_children():
            w.destroy()
        for i, p in enumerate(self.parts):
            row = ctk.CTkFrame(self.parts_box, corner_radius=8,
                               fg_color=("#1B2E16" if i == self.part_idx else "#141414"))
            row.pack(fill="x", padx=3, pady=3)
            on = tk.BooleanVar(value=bool(p["on"]))
            on.trace_add("write", lambda *a, p=p, v=on: self._set_flag(p, "on", v))
            ctk.CTkCheckBox(row, text=f"Part {i + 1}", variable=on, width=90).grid(row=0, column=0, padx=6, pady=(6, 0),
                                                                                   sticky="w")
            sil = tk.BooleanVar(value=bool(p["sil"]))
            sil.trace_add("write", lambda *a, p=p, v=sil: self._set_flag(p, "sil", v))
            if self.cutting:
                ctk.CTkCheckBox(row, text="cut silence", variable=sil, width=110).grid(row=0, column=1, padx=4,
                                                                                       pady=(6, 0), sticky="w")
            ctk.CTkButton(row, text="Show", width=60, height=26, fg_color=QUIET, hover_color=QUIET_H,
                          text_color=TEXT, command=lambda i=i: self.select_part(i)).grid(row=0, column=2, padx=4,
                                                                                         pady=(6, 0))
            ctk.CTkButton(row, text="x", width=28, height=26, fg_color=DANGER, hover_color=DANGER_H,
                          text_color=TEXT, command=lambda i=i: self.remove_part(i)).grid(row=0, column=3, padx=(0, 6),
                                                                                         pady=(6, 0))
            ctk.CTkLabel(row, text=f"{tstr(p['start'])}  to  {tstr(p['end'])}   ({p['end'] - p['start']:.1f}s)",
                         text_color=GREY).grid(row=1, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 2))
            ov = tk.BooleanVar(value=bool(p.get("ov", True)))
            ov.trace_add("write", lambda *a, p=p, v=ov: self._set_flag(p, "ov", v))
            ctk.CTkCheckBox(row, text="Overlay on this video", variable=ov, width=150).grid(
                row=2, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 6))
            if p.get("label") and self.mode == "viral":
                ctk.CTkLabel(row, text=str(p["label"])[:70], text_color=NEON, anchor="w", wraplength=280,
                             justify="left").grid(row=3, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 6))
        n_on = sum(1 for p in self.parts if p["on"])
        self.parts_sum.configure(text=f"{n_on} of {len(self.parts)} parts will be exported" if self.parts
                                 else "No parts yet. Make parts above.")
        self.refresh_parts_summary_only()

    def _set_flag(self, p, key, var):
        try:
            p[key] = bool(var.get())
        except Exception:
            return
        self.refresh_parts_summary_only()
        if key == "ov":
            self.schedule_render()
            self.redraw_items()

    def set_all_overlays(self, on):
        for p in self.parts:
            p["ov"] = on
        self.refresh_parts()
        self.schedule_render()
        self.redraw_items()

    def refresh_parts_summary_only(self):
        n_on = sum(1 for p in self.parts if p["on"])
        n_ov = sum(1 for p in self.parts if p.get("ov", True))
        self.parts_sum.configure(text=f"{n_on} of {len(self.parts)} parts will be exported" if self.parts
                                 else "No parts yet. Make parts above.")
        self.update_resume_label()
        if hasattr(self, "ov_sum"):
            self.ov_sum.configure(text=f"Overlays are ON for {n_ov} of {len(self.parts)} videos (tick 'Overlay on this "
                                       f"video' in the Parts list on the left)" if self.parts
                                  else "Make parts first, then choose which videos get overlays.")
        self.update_sil_summary()

    def remove_part(self, i):
        del self.parts[i]
        self.part_idx = min(self.part_idx, max(0, len(self.parts) - 1))
        self.refresh_parts()
        self.select_part(self.part_idx)

    def current_part(self):
        if self.parts:
            return self.parts[min(self.part_idx, len(self.parts) - 1)]
        return {"start": 0.0, "end": self.dur, "on": True, "sil": False, "label": "whole movie"}

    def select_part(self, i):
        if getattr(self, "playing", False):
            self.stop_play(render=False)
        self.part_idx = i if self.parts else 0
        self.t_rel = 0.0
        p = self.current_part()
        length = max(0.1, p["end"] - p["start"])
        self.pos_slider.configure(to=length)
        self.pos_slider.set(0)
        self.pos_lbl.configure(text="Position: 00:00.0")
        self.refresh_parts()
        self.refresh_pv()
        self.schedule_render()

    def on_pos_slider(self, v):
        if self.playing:
            self.stop_play()
        self.t_rel = float(v)
        self.pos_lbl.configure(text=f"Position: {tstr(self.t_rel)}")
        self.schedule_render()

    # ================================================================ live player
    def part_len(self):
        p = self.current_part()
        return max(0.0, p["end"] - p["start"])

    def seek_to(self, t):
        was = self.playing
        if was:
            self.stop_play()
        self.t_rel = max(0.0, min(float(t), max(0.0, self.part_len() - 0.05)))
        self.pos_slider.set(self.t_rel)
        self.pos_lbl.configure(text=f"Position: {tstr(self.t_rel)}")
        self.play_time.configure(text=f"{tstr(self.t_rel)} / {tstr(self.part_len())}")
        if was:
            self.start_play()
        else:
            self.schedule_render()

    def seek_by(self, d):
        self.seek_to(self.t_rel + d)

    def pq_changed(self):
        """Preview quality changed (here or in another tab): show it at once."""
        if self.playing:
            self.stop_play(render=False)
            self.start_play()
        else:
            self.schedule_render()

    def toggle_play(self):
        if self.playing:
            self.stop_play()
        else:
            self.start_play()

    def start_play(self):
        if not self.movie or not self.parts:
            messagebox.showwarning("Play", "Please choose a movie and make parts first.")
            return
        part = self.current_part()
        L = self.part_len()
        if self.t_rel >= L - 0.2:
            self.t_rel = 0.0
        s = self.preview_settings(part, self.part_number(self.part_idx))
        s["_pq"] = pq.factor()                       # preview quality: Full / 1/2 / 1/4 / 1/8 of the export size
        s["_fast"] = True
        try:
            info = self.renderer._info_for(self.movie)
        except Exception as e:
            messagebox.showerror("Play", str(e))
            return
        cw, ch = max(200, self.cv.winfo_width()), max(150, self.cv.winfo_height())
        self.play_from = self.t_rel
        try:
            self.player.start(self.movie, part["start"] + self.t_rel, L - self.t_rel, s, info, (cw, ch),
                              mute=bool(self.play_mute.get()))
        except Exception as e:
            messagebox.showerror("Play", f"Could not start playing:\n{e}")
            return
        self.playing = True
        self.cv.delete("box")
        self.play_btn.configure(text="❚❚  Pause")
        self.pos_lbl.configure(text="Loading ...")
        self._play_tick()

    def stop_play(self, render=True):
        if self.play_after:
            self.after_cancel(self.play_after)
            self.play_after = None
        self.player.stop()
        if not self.playing:
            return
        self.playing = False
        self.play_btn.configure(text="▶  Play")
        self.pos_lbl.configure(text=f"Position: {tstr(self.t_rel)}")
        if render:
            self.schedule_render()                   # the still picture with the drag boxes again

    def _play_tick(self):
        self.play_after = None
        if not self.playing:
            return
        img, t_out, finished = self.player.tick()
        if self.player.error and finished:
            err = self.player.error
            self.stop_play()
            messagebox.showerror("Play", "The player stopped:\n" + err[-300:])
            return
        if img is not None:
            sp = self.player.live.get("speed", 1.0)
            self.t_rel = min(self.part_len(), self.play_from + t_out * sp)
            self.last_img = img
            self.draw_image(img)
            self.pos_slider.set(self.t_rel)
            self.pos_lbl.configure(text=f"Position: {tstr(self.t_rel)}")
            self.play_time.configure(text=f"{tstr(self.t_rel)} / {tstr(self.part_len())}")
            self.frames_shown = getattr(self, "frames_shown", 0) + 1
        if finished:
            self.stop_play(render=False)
            if self.play_next.get() and self.part_idx < len(self.parts) - 1:
                self.select_part(self.part_idx + 1)
                self.t_rel = 0.0
                self.start_play()
            elif self.play_loop.get():
                self.t_rel = 0.0
                self.start_play()
            else:
                self.schedule_render()
            return
        self.play_after = self.after(12, self._play_tick)

    # ================================================================ items (overlay / text)
    def part_number(self, index):
        """Sequence number of a part: first number + its position (1, 2, 3, ...)."""
        try:
            first = int(float(self.num_start.get() or 1))
        except ValueError:
            first = 1
        return first + index

    def localized_item(self, it, part, number=1):
        d = dict(it)
        rs = float(it.get("rel_start", 0.0) or 0.0)
        re_ = float(it.get("rel_end", 0.0) or 0.0)
        d["start"] = part["start"] + rs
        d["end"] = part["start"] + re_ if re_ > 0 else part["end"]
        if it.get("kind") == "text":
            d["text"] = str(it.get("text", "")).replace("{n}", str(number))
        return d

    @staticmethod
    def uid_of(it):
        if not it.get("uid"):
            it["uid"] = uuid.uuid4().hex[:8]
        return it

    def localized(self, part, number=1):
        ovs, txs = [], []
        for it in self.items:
            it = eff_item(self.uid_of(it), part.get("ov", True), part.get("txo"))
            if it is None:
                continue                               # switched OFF for this video
            d = self.localized_item(it, part, number)
            if d["end"] <= d["start"]:
                continue
            (ovs if it["kind"] == "overlay" else txs).append(d)
        return ovs, txs

    def add_item(self, kind):
        if not self.movie:
            messagebox.showwarning("Add", "Please choose a movie first.")
            return
        if kind == "overlay":
            path = filedialog.askopenfilename(filetypes=IMG_VID)
            if not path:
                return
            it = dict(E.OVERLAY_DEFAULT, kind="overlay", path=path, pos="Top-Right", x=70, y=5, scale=25,
                      opacity=100, chroma=False, loop=True, key_color="#00FF00", key_sim=0.30, key_blend=0.10,
                      key_spill=True, rel_start=0.0, rel_end=0.0)
        elif kind == "number":
            it = dict(E.TEXT_DEFAULT, kind="text", text="{n}", auto_number=True, pos="Top-Center", x=45, y=6,
                      size=9.0, color="#FFFFFF", opacity=100, outline=3, outline_color="#000000",
                      shadow=True, box=False, box_color="#000000", box_opacity=60, font=E.TEXT_DEFAULT["font"],
                      rel_start=0.0, rel_end=0.0)
        else:
            it = dict(E.TEXT_DEFAULT, kind="text", text="Your text", pos="Bottom-Center", x=10, y=80,
                      size=5.0, color="#FFFFFF", opacity=100, outline=2, outline_color="#000000",
                      shadow=True, box=False, box_color="#000000", box_opacity=60, font=E.TEXT_DEFAULT["font"],
                      rel_start=0.0, rel_end=0.0)
        it["uid"] = uuid.uuid4().hex[:8]
        self.items.append(it)
        self.select(len(self.items) - 1)

    def remove_selected(self):
        if self.sel is None:
            return
        del self.items[self.sel]
        self.select(None)

    def select(self, idx):
        self.sel = idx
        self.redraw_items()
        self.refresh_editors()
        self.draw_boxes()

    def refresh_editors(self):
        self.refresh_item_list(self.ov_list, "overlay")
        self.refresh_item_list(self.tx_list, "text")
        self.build_editor(self.ov_editor, "overlay")
        self.build_editor(self.tx_editor, "text")

    def refresh_item_list(self, box, kind):
        for w in box.winfo_children():
            w.destroy()
        n = 0
        for idx, it in enumerate(self.items):
            if it["kind"] != kind:
                continue
            n += 1
            label = (os.path.basename(it["path"]) if kind == "overlay" else
                     E.strip_colors(str(it["text"])).strip()[:36] or "(empty)")
            ctk.CTkRadioButton(box, text=f"{n}. {label}", value=idx, variable=self._sel_var(kind),
                               command=lambda i=idx: self.select(i)).pack(anchor="w", padx=6, pady=2)
        if n == 0:
            ctk.CTkLabel(box, text="Nothing added yet", text_color=GREY).pack(anchor="w", padx=6)

    def _sel_var(self, kind):
        if kind not in self.sel_vars:
            self.sel_vars[kind] = tk.IntVar(value=-1)
        var = self.sel_vars[kind]
        var.set(self.sel if (self.sel is not None and self.items[self.sel]["kind"] == kind) else -1)
        return var

    def build_editor(self, box, kind):
        for w in box.winfo_children():
            w.destroy()
        if self.sel is None or self.items[self.sel]["kind"] != kind:
            ctk.CTkLabel(box, text=("Select an overlay in the list, or click '+ Add photo / video'."
                                    if kind == "overlay" else
                                    "Select a text in the list, or click '+ Add text'."),
                         text_color=GREY, wraplength=330, justify="left").pack(anchor="w", padx=8, pady=10)
            return
        self.field_refs = {}
        it = self.items[self.sel]
        if kind == "overlay":
            self._build_overlay_editor(box, it)
        else:
            self._build_text_editor(box, it)

    def _changed(self):
        self.schedule_render()
        self.draw_boxes()

    def _build_overlay_editor(self, box, it):
        ctk.CTkLabel(box, text=os.path.basename(it["path"]), text_color=NEON, anchor="w").pack(
            fill="x", padx=8, pady=(6, 2))
        ctk.CTkButton(box, text="Change file", width=120, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self._change_file(it)).pack(anchor="w", padx=8, pady=2)
        ctk.CTkLabel(box, text="POSITION AND SIZE", font=ctk.CTkFont(size=12, weight="bold"),
                     text_color=NEON).pack(anchor="w", padx=8, pady=(8, 2))
        self._preset_row(box, it)
        self._num(box, "Left-right X %", 0, 100, 0.5, it, "x", "{:.1f}", custom=True)
        self._num(box, "Up-down Y %", 0, 100, 0.5, it, "y", "{:.1f}", custom=True)
        self._num(box, "Size (% of width)", 3, 100, 1, it, "scale", "{:.0f}")
        self._num(box, "Opacity %", 5, 100, 1, it, "opacity", "{:.0f}")
        self._timing(box, it)
        var = tk.BooleanVar(value=bool(it["loop"]))
        ctk.CTkCheckBox(box, text="Loop (video / GIF)", variable=var, text_color=TEXT,
                        command=lambda: self._flag(it, "loop", var)).pack(anchor="w", padx=8, pady=3)
        ctk.CTkLabel(box, text="REMOVE BACKGROUND (green / blue screen)", font=ctk.CTkFont(size=12, weight="bold"),
                     text_color=NEON).pack(anchor="w", padx=8, pady=(10, 2))
        var2 = tk.BooleanVar(value=bool(it["chroma"]))
        ctk.CTkCheckBox(box, text="Remove the colour I pick (background becomes transparent)", variable=var2,
                        text_color=TEXT, command=lambda: self._flag(it, "chroma", var2)).pack(
            anchor="w", padx=8, pady=3)
        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=3)
        sw = ctk.CTkButton(row, text=it["key_color"].upper(), width=110, fg_color=it["key_color"],
                           hover_color=it["key_color"], text_color=self._txt_for(it["key_color"]),
                           command=lambda: self._pick_key_colour(it))
        sw.pack(side="left")
        ctk.CTkButton(row, text="Pick from picture", width=150, fg_color=QUIET, hover_color=QUIET_H,
                      text_color=TEXT, command=self.toggle_pick).pack(side="left", padx=6)
        self._num(box, "Colour match (more = more removed)", 0.01, 0.6, 0.01, it, "key_sim", "{:.2f}")
        self._num(box, "Edge softness", 0.0, 0.5, 0.01, it, "key_blend", "{:.2f}")
        var3 = tk.BooleanVar(value=bool(it["key_spill"]))
        ctk.CTkCheckBox(box, text="Remove colour spill on edges", variable=var3, text_color=TEXT,
                        command=lambda: self._flag(it, "key_spill", var3)).pack(anchor="w", padx=8, pady=3)
        ctk.CTkButton(box, text="Delete this overlay", fg_color=DANGER, hover_color=DANGER_H, text_color=TEXT,
                      command=self.remove_selected).pack(anchor="w", padx=8, pady=(10, 6))

    # ---- per video: show / hide this text and give it other words on one video
    def build_pv(self, box, it):
        self.uid_of(it)
        self.pv_box = ctk.CTkFrame(box, corner_radius=8)
        self.pv_box.pack(fill="x", padx=8, pady=(6, 4))
        self.pv_item = it
        self.refresh_pv()

    def refresh_pv(self):
        """(Re)builds the 'this video' box for the text that is selected and the part that is shown."""
        box = getattr(self, "pv_box", None)
        it = getattr(self, "pv_item", None)
        try:
            if box is None or it is None or not box.winfo_exists():
                return
        except Exception:
            return
        for w in box.winfo_children():
            w.destroy()
        if not self.parts:
            ctk.CTkLabel(box, text="Make parts first - then you can choose which videos get this text and give a "
                                   "video its own words.", text_color=GREY, wraplength=330, justify="left").pack(
                anchor="w", padx=8, pady=8)
            return
        part, uid = self.current_part(), it["uid"]
        n = self.part_idx + 1
        ctk.CTkLabel(box, text=f"THIS VIDEO  (part {n} of {len(self.parts)})", font=ctk.CTkFont(size=12, weight="bold"),
                     text_color=NEON).pack(anchor="w", padx=8, pady=(6, 2))
        st = (part.setdefault("txo", {})).setdefault(uid, {"show": True, "text": ""})
        show = tk.BooleanVar(value=bool(st.get("show", True)))

        def toggled(*_):
            st["show"] = bool(show.get())
            self._pv_changed()
        show.trace_add("write", toggled)
        ctk.CTkCheckBox(box, text="Show this text on this video", variable=show).pack(anchor="w", padx=8, pady=2)
        ctk.CTkLabel(box, text="Other words on this video only (empty = the main text below):", text_color=TEXT,
                     anchor="w").pack(fill="x", padx=8, pady=(4, 0))
        tb = ctk.CTkTextbox(box, height=54)
        tb.pack(fill="x", padx=8, pady=2)
        tb.insert("1.0", str(st.get("text", "")))

        def typed(_=None):
            st["text"] = tb.get("1.0", "end").strip("\n")
            self._pv_changed()
        tb.bind("<KeyRelease>", typed)
        nav = ctk.CTkFrame(box, fg_color="transparent")
        nav.pack(fill="x", padx=8, pady=2)
        ctk.CTkButton(nav, text="< Previous video", width=110, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self.select_part(max(0, self.part_idx - 1))).pack(side="left")
        ctk.CTkButton(nav, text="Next video >", width=110, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self.select_part(min(len(self.parts) - 1, self.part_idx + 1))).pack(
            side="left", padx=6)
        allr = ctk.CTkFrame(box, fg_color="transparent")
        allr.pack(fill="x", padx=8, pady=2)
        for text, fn in (("Show on all videos", lambda: self._pv_all(uid, show=True)),
                         ("Hide on all videos", lambda: self._pv_all(uid, show=False)),
                         ("Remove other words", lambda: self._pv_all(uid, clear=True))):
            ctk.CTkButton(allr, text=text, width=100, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                          command=fn).pack(side="left", padx=(0, 4))
        shown = sum(1 for p in self.parts if (p.get("txo") or {}).get(uid, {}).get("show", True))
        own = sum(1 for p in self.parts if str((p.get("txo") or {}).get(uid, {}).get("text", "")).strip())
        ctk.CTkLabel(box, text=f"Shown on {shown} of {len(self.parts)} videos, {own} with their own words.",
                     text_color=GREY, anchor="w").pack(fill="x", padx=8, pady=(2, 6))

    def _pv_changed(self):
        self.schedule_render()
        self.draw_boxes()

    def _pv_all(self, uid, show=None, clear=False):
        for p in self.parts:
            st = p.setdefault("txo", {}).setdefault(uid, {"show": True, "text": ""})
            if show is not None:
                st["show"] = show
            if clear:
                st["text"] = ""
        self.refresh_pv()
        self._pv_changed()

    TEXT_STYLES = (
        ("Classic", dict(color="#FFFFFF", outline=3, outline_color="#000000", bold=False, glow=False, box=False,
                         shadow=False)),
        ("Yellow bold", dict(color="#FFD400", outline=4, outline_color="#000000", bold=True, glow=False, box=False,
                             shadow=True)),
        ("Black box", dict(color="#FFFFFF", outline=0, box=True, box_color="#000000", box_opacity=75, box_pad=30,
                           bold=True, glow=False, shadow=False)),
        ("White box", dict(color="#000000", outline=0, box=True, box_color="#FFFFFF", box_opacity=100, box_pad=30,
                           bold=True, glow=False, shadow=False)),
        ("Red label", dict(color="#FFFFFF", outline=0, box=True, box_color="#E1251B", box_opacity=100, box_pad=35,
                           bold=True, glow=False, shadow=False)),
        ("Neon blue", dict(color="#FFFFFF", outline=0, glow=True, glow_color="#00E5FF", glow_size=9, box=False,
                           bold=True, shadow=False)),
        ("Neon pink", dict(color="#FFFFFF", outline=0, glow=True, glow_color="#FF2BD6", glow_size=9, box=False,
                           bold=True, shadow=False)),
        ("Gaming green", dict(color="#39FF14", outline=3, outline_color="#000000", glow=True, glow_color="#39FF14",
                              glow_size=6, bold=True, box=False, case="UPPERCASE")),
        ("Subtitle", dict(color="#FFFFFF", outline=0, shadow=True, shadow_dist=3, shadow_opacity=80, box=False,
                          glow=False, bold=False)),
        ("Comic", dict(color="#FFFFFF", outline=6, outline_color="#000000", bold=True, shadow=True, shadow_dist=6,
                       shadow_color="#E1251B", shadow_opacity=100, glow=False, box=False, case="UPPERCASE")),
        ("Gold", dict(color="#FFC83D", outline=2, outline_color="#5A3A00", glow=True, glow_color="#FFB000",
                      glow_size=5, bold=True, box=False, shadow=False)),
        ("Clean black", dict(color="#111111", outline=3, outline_color="#FFFFFF", bold=True, box=False, glow=False,
                             shadow=False)),
    )

    def _choice(self, box, label, values, it, key):
        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=2)
        ctk.CTkLabel(row, text=label, text_color=TEXT, width=118, anchor="w").pack(side="left")
        var = tk.StringVar(value=str(it.get(key, values[0])))
        ctk.CTkOptionMenu(row, values=list(values), variable=var, width=170,
                          command=lambda v: self._set_key(it, key, v)).pack(side="left")
        return var

    def _section(self, box, title):
        ctk.CTkLabel(box, text=title, font=ctk.CTkFont(size=12, weight="bold"), text_color=NEON, anchor="w").pack(
            fill="x", padx=8, pady=(10, 2))

    def _apply_style(self, it, st):
        it.update(copy.deepcopy(st))
        self._changed()
        self._refresh_list_labels()
        if self.sel is not None:
            self.select(self.sel)                    # rebuild the editor with the new values

    STYLE_KEYS = ("font", "size", "color", "opacity", "outline", "outline_color", "shadow", "box", "box_color",
                  "box_opacity", "bold", "italic", "underline", "case", "align", "line_spacing", "shadow_color",
                  "shadow_opacity", "shadow_dist", "shadow_angle", "glow", "glow_color", "glow_size", "box_pad",
                  "anim_in", "anim_in_dur", "anim_out", "anim_out_dur", "anim_loop")

    def _style_to_all(self, it):
        st = {k: copy.deepcopy(it[k]) for k in self.STYLE_KEYS if k in it}
        n = 0
        for other in self.items:
            if other is not it and other.get("kind") == "text":
                other.update(st)
                n += 1
        self._changed()
        messagebox.showinfo("Text style", f"The style (font, colours, effects, animation) is copied to {n} other "
                                          f"text(s). Words and positions are not changed.")

    def _duplicate_text(self, it):
        new = copy.deepcopy(it)
        new["uid"] = uuid.uuid4().hex[:8]
        new["pos"], new["x"], new["y"] = "Custom", min(90.0, float(it.get("x", 50)) + 3), min(95.0, float(it.get("y", 80)) - 6)
        new["hcenter"] = new["vcenter"] = False
        self.items.append(new)
        self.select(len(self.items) - 1)
        self._changed()
        self._refresh_list_labels()

    def _build_text_editor(self, box, it):
        for k, v in E.TEXT_DEFAULT.items():          # texts from older projects get the new options
            it.setdefault(k, v)
        self.build_pv(box, it)
        ctk.CTkLabel(box, text="TEXT", font=ctk.CTkFont(size=12, weight="bold"), text_color=NEON).pack(
            anchor="w", padx=8, pady=(6, 2))
        tb = ctk.CTkTextbox(box, height=70)
        tb.pack(fill="x", padx=8, pady=2)
        tb.insert("1.0", str(it["text"]))

        def typed(_=None):
            it["text"] = tb.get("1.0", "end").strip("\n")
            self._changed()
            self._refresh_list_labels()
        tb.bind("<KeyRelease>", typed)
        self._section(box, "STYLES (one click)")
        grid = ctk.CTkFrame(box, fg_color="transparent")
        grid.pack(fill="x", padx=8, pady=2)
        for i, (name, st) in enumerate(self.TEXT_STYLES):
            fg = st.get("box_color") if st.get("box") else "#2A2A2A"
            ctk.CTkButton(grid, text=name, width=108, height=30, fg_color=fg, hover_color=QUIET_H,
                          text_color=st.get("color", "#FFFFFF"), border_width=2,
                          border_color=st.get("glow_color") if st.get("glow") else st.get("outline_color", "#000000"),
                          font=ctk.CTkFont(size=12, weight="bold" if st.get("bold") else "normal"),
                          command=lambda st=st: self._apply_style(it, st)).grid(row=i // 3, column=i % 3, padx=2, pady=2)
        brow = ctk.CTkFrame(box, fg_color="transparent")
        brow.pack(fill="x", padx=8, pady=(4, 0))
        ctk.CTkButton(brow, text="Duplicate text", width=120, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda: self._duplicate_text(it)).pack(side="left")
        ctk.CTkButton(brow, text="Copy this style to all texts", width=190, fg_color=QUIET, hover_color=QUIET_H,
                      text_color=TEXT, command=lambda: self._style_to_all(it)).pack(side="left", padx=6)

        def make_number():
            inner = getattr(tb, "_textbox", tb)
            try:
                rng = inner.tag_ranges("sel")
            except Exception:
                rng = ()
            if rng:
                a, b = str(rng[0]), str(rng[1])
            else:                                    # nothing selected: use the first number in the text
                m = re.search(r"\d+", inner.get("1.0", "end"))
                if not m:
                    messagebox.showinfo("Part number", "First select the number inside the text (for example the 1 "
                                                       "in 'Part 1 ...'), then press this button.")
                    return
                a, b = f"1.0+{m.start()}c", f"1.0+{m.end()}c"
            inner.delete(a, b)
            inner.insert(a, "{n}")
            typed()
        ctk.CTkButton(box, text="Make selected number = part number", command=make_number).pack(
            anchor="w", padx=8, pady=(4, 0))

        def colour_words():
            inner = getattr(tb, "_textbox", tb)
            try:
                rng = inner.tag_ranges("sel")
            except Exception:
                rng = ()
            if not rng:
                messagebox.showinfo("Word colour", "First select the word(s) inside the text with the mouse, then "
                                                   "press this button and choose the colour.")
                return
            a, b = str(rng[0]), str(rng[1])
            word = inner.get(a, b)
            if not word.strip():
                return
            from tkinter import colorchooser
            res = colorchooser.askcolor(color="#FFD400", title="Colour of the selected word(s)")
            if not res or not res[1]:
                return
            word = engine_strip(word)                      # re-colouring a coloured word replaces its colour
            inner.delete(a, b)
            inner.insert(a, "{c=%s}%s{/c}" % (str(res[1]).upper(), word))
            typed()

        def clear_colours():
            txt = tb.get("1.0", "end").strip("\n")
            tb.delete("1.0", "end")
            tb.insert("1.0", engine_strip(txt))
            typed()
        engine_strip = E.strip_colors
        crow = ctk.CTkFrame(box, fg_color="transparent")
        crow.pack(fill="x", padx=8, pady=(6, 0))
        ctk.CTkButton(crow, text="Colour selected word(s)", command=colour_words).pack(side="left")
        ctk.CTkButton(crow, text="Remove word colours", fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=clear_colours).pack(side="left", padx=6)
        ctk.CTkLabel(box, text="Select one or more words with the mouse and press 'Colour selected word(s)': only those "
                               "words get the new colour, the rest of the line keeps the text colour. In the box it "
                               "looks like {c=#FF0000}word{/c} - that is the colour mark, the video shows only the word.",
                     text_color=GREY, wraplength=340, justify="left", anchor="w").pack(anchor="w", padx=8, pady=(2, 4))
        ctk.CTkLabel(box, text="Select only the number in your text (the 1 in 'Part 1 finding best movie') and press "
                               "the button. It becomes {n}: 1 in the first part, 2 in the second, 3 ... The rest of "
                               "the text stays the same in every video. You can also type {n} yourself.",
                     text_color=GREY, wraplength=340, justify="left", anchor="w").pack(anchor="w", padx=8, pady=(2, 4))
        ctk.CTkLabel(box, text="Font (Hindi: Nirmala UI, Mangal)", text_color=TEXT, anchor="w").pack(
            fill="x", padx=8, pady=(6, 0))
        fvar = tk.StringVar(value=str(it["font"]))
        fvar.trace_add("write", lambda *a: self._set_key(it, "font", fvar.get()))
        FontPicker(box, fvar).pack(fill="x", padx=8, pady=2)
        biu = ctk.CTkFrame(box, fg_color="transparent")
        biu.pack(fill="x", padx=8, pady=2)
        for key, label in (("bold", "Bold"), ("italic", "Italic"), ("underline", "Underline")):
            v = tk.BooleanVar(value=bool(it[key]))
            ctk.CTkCheckBox(biu, text=label, variable=v, width=90, text_color=TEXT,
                            command=lambda k=key, v=v: self._flag(it, k, v)).pack(side="left")
        self._choice(box, "Letters", E.TEXT_CASES, it, "case")
        self._choice(box, "Line alignment", E.TEXT_ALIGNS, it, "align")
        ctk.CTkLabel(box, text="Bold / Italic use the font's own Bold / Italic file when the computer has it (Arial, "
                               "Nirmala UI ...); otherwise Bold is drawn thicker and Italic stays straight.",
                     text_color=GREY, wraplength=340, justify="left", anchor="w").pack(anchor="w", padx=8, pady=(0, 2))
        self._preset_row(box, it)
        crow = ctk.CTkFrame(box, fg_color="transparent")
        crow.pack(fill="x", padx=8, pady=(2, 0))
        state = ctk.CTkLabel(box, text="", text_color=GREY, anchor="w")

        def show_state():
            h, v = it.get("hcenter"), it.get("vcenter")
            state.configure(text=("Centred: " + ("left-right  " if h else "") + ("up-down" if v else ""))
                            if (h or v) else "Free position (drag it with the mouse or use the sliders)")

        def center(h=None, v=None):
            if h is not None:
                it["hcenter"] = h
            if v is not None:
                it["vcenter"] = v
            show_state()
            self._changed()
        self._center_state = show_state
        for i, (label, args) in enumerate((("Center left-right", dict(h=True)), ("Center up-down", dict(v=True)),
                                           ("Center on screen", dict(h=True, v=True)),
                                           ("Unlock (move freely)", dict(h=False, v=False)))):
            ctk.CTkButton(crow, text=label, width=150, fg_color=(NEON_D if i == 2 else QUIET),
                          hover_color=QUIET_H, text_color=TEXT,
                          command=lambda a=args: center(**a)).grid(row=i // 2, column=i % 2, padx=2, pady=2)
        state.pack(anchor="w", padx=10, pady=(0, 2))
        show_state()
        self._num(box, "Left-right X %", 0, 100, 0.5, it, "x", "{:.1f}", custom=True)
        self._num(box, "Up-down Y %", 0, 100, 0.5, it, "y", "{:.1f}", custom=True)
        self._num(box, "Size (% of height)", 1, 20, 0.5, it, "size", "{:.1f}")
        self._num(box, "Opacity %", 5, 100, 1, it, "opacity", "{:.0f}")
        self._num(box, "Line spacing %", -30, 150, 5, it, "line_spacing", "{:.0f}")
        self._timing(box, it)
        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=3)
        self._colour_btn(row, "Text colour", it, "color")

        self._section(box, "OUTLINE (STROKE)")
        self._num(box, "Outline thickness", 0, 15, 1, it, "outline", "{:.0f}")
        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=3)
        self._colour_btn(row, "Outline colour", it, "outline_color")

        self._section(box, "SHADOW")
        var = tk.BooleanVar(value=bool(it["shadow"]))
        ctk.CTkCheckBox(box, text="Shadow", variable=var, text_color=TEXT,
                        command=lambda: self._flag(it, "shadow", var)).pack(anchor="w", padx=8, pady=3)
        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=3)
        self._colour_btn(row, "Shadow colour", it, "shadow_color")
        self._num(box, "Shadow opacity %", 0, 100, 1, it, "shadow_opacity", "{:.0f}")
        self._num(box, "Shadow distance", 0, 30, 1, it, "shadow_dist", "{:.0f}")
        self._num(box, "Shadow angle (deg)", 0, 360, 5, it, "shadow_angle", "{:.0f}")

        self._section(box, "GLOW")
        vg = tk.BooleanVar(value=bool(it["glow"]))
        ctk.CTkCheckBox(box, text="Glow around the letters", variable=vg, text_color=TEXT,
                        command=lambda: self._flag(it, "glow", vg)).pack(anchor="w", padx=8, pady=3)
        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=3)
        self._colour_btn(row, "Glow colour", it, "glow_color")
        self._num(box, "Glow size", 1, 30, 1, it, "glow_size", "{:.0f}")

        self._section(box, "BACKGROUND")
        var2 = tk.BooleanVar(value=bool(it["box"]))
        ctk.CTkCheckBox(box, text="Background box behind text", variable=var2, text_color=TEXT,
                        command=lambda: self._flag(it, "box", var2)).pack(anchor="w", padx=8, pady=3)
        self._colour_btn(box, "Box colour", it, "box_color")
        self._num(box, "Box opacity %", 0, 100, 1, it, "box_opacity", "{:.0f}")
        self._num(box, "Box padding %", 0, 100, 5, it, "box_pad", "{:.0f}")

        self._section(box, "ANIMATION")
        self._choice(box, "In", E.ANIM_IN, it, "anim_in")
        self._num(box, "In duration (s)", 0.1, 3, 0.1, it, "anim_in_dur", "{:.1f}")
        self._choice(box, "Out", E.ANIM_OUT, it, "anim_out")
        self._num(box, "Out duration (s)", 0.1, 3, 0.1, it, "anim_out_dur", "{:.1f}")
        self._choice(box, "Loop", E.ANIM_LOOP, it, "anim_loop")
        ctk.CTkLabel(box, text="In: how the text comes in; Out: how it goes; Loop: moves the whole time it is on "
                               "screen. Typewriter shows the words one by one. Move the preview to the start of the "
                               "text to see the animation. (Coloured words / underline: Pop and Pulse are not used, "
                               "the size stays the same.)",
                     text_color=GREY, wraplength=340, justify="left", anchor="w").pack(anchor="w", padx=8, pady=(2, 4))
        ctk.CTkButton(box, text="Delete this text", fg_color=DANGER, hover_color=DANGER_H, text_color=TEXT,
                      command=self.remove_selected).pack(anchor="w", padx=8, pady=(10, 6))

    def _preset_row(self, box, it):
        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=3)
        ctk.CTkLabel(row, text="Position", text_color=TEXT, width=118, anchor="w").pack(side="left")
        var = tk.StringVar(value=str(it["pos"]))

        def chosen(v):
            it["pos"] = v
            it["hcenter"] = it["vcenter"] = False
            try:
                self._center_state()
            except Exception:
                pass
            self._changed()
        ctk.CTkOptionMenu(row, values=E.POSITIONS, variable=var, command=chosen, width=170).pack(side="left")

    def _timing(self, box, it):
        ctk.CTkLabel(box, text="WHEN IT APPEARS (seconds from the start of this part)", text_color=GREY,
                     anchor="w", wraplength=330, justify="left").pack(anchor="w", padx=8, pady=(8, 0))
        self._num(box, "Appears at (s)", 0, 3600, 0.5, it, "rel_start", "{:.1f}")
        self._num(box, "Until (s, 0 = part end)", 0, 3600, 0.5, it, "rel_end", "{:.1f}")

    def _num(self, box, label, lo, hi, step, it, key, fmt, custom=False):
        def changed(v, it=it, key=key, custom=custom):
            it[key] = round(float(v), 3)
            if custom:
                it["pos"] = "Custom"
                if key == "x":
                    it["hcenter"] = False
                if key == "y":
                    it["vcenter"] = False
                try:
                    self._center_state()
                except Exception:
                    pass
            self._changed()
        nf = NumField(box, label, lo, hi, step, it[key], fmt, changed, label_width=150)
        nf.pack(fill="x", padx=6, pady=2)
        self.field_refs[key] = nf
        return nf

    def _flag(self, it, key, var):
        it[key] = bool(var.get())
        self._changed()

    def _set_key(self, it, key, value):
        it[key] = value
        self._changed()

    def _txt_for(self, colour):
        r, g, b = hex_to_rgb(colour)
        return BLACK if (r * 0.3 + g * 0.59 + b * 0.11) > 140 else "#FFFFFF"

    def _colour_btn(self, parent, label, it, key):
        from tkinter import colorchooser
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", pady=2)
        ctk.CTkLabel(row, text=label, text_color=TEXT, width=118, anchor="w").pack(side="left")
        btn = ctk.CTkButton(row, text=str(it[key]).upper(), width=110, fg_color=it[key], hover_color=it[key],
                            text_color=self._txt_for(it[key]))

        def pick():
            res = colorchooser.askcolor(color=it[key], title=label)
            if res and res[1]:
                it[key] = res[1]
                btn.configure(text=res[1].upper(), fg_color=res[1], hover_color=res[1],
                              text_color=self._txt_for(res[1]))
                self._changed()
        btn.configure(command=pick)
        btn.pack(side="left")

    def _pick_key_colour(self, it):
        from tkinter import colorchooser
        res = colorchooser.askcolor(color=it["key_color"], title="Background colour to remove")
        if res and res[1]:
            it["key_color"] = res[1]
            self._changed()
            self.build_editor(self.ov_editor, "overlay")

    def _change_file(self, it):
        p = filedialog.askopenfilename(filetypes=IMG_VID)
        if p:
            it["path"] = p
            self._changed()
            self.refresh_editors()

    def _refresh_list_labels(self):
        self.refresh_item_list(self.tx_list, "text")

    # ---------------- drawing on the preview
    def redraw_items(self):
        if hasattr(self, "ov_list"):
            self.refresh_item_list(self.ov_list, "overlay")
            self.refresh_item_list(self.tx_list, "text")

    def refresh_view(self):
        if self.last_img is not None:
            self.draw_image(self.last_img)
        else:
            self.draw_placeholder()

    def draw_placeholder(self, msg="Choose a movie above to start"):
        self.cv.delete("all")
        w, h = max(100, self.cv.winfo_width()), max(100, self.cv.winfo_height())
        self.cv.create_text(w // 2, h // 2, text=msg, fill=GREY, font=("Segoe UI", 12))
        self.view = None

    def draw_image(self, img):
        cw, ch = max(200, self.cv.winfo_width()), max(150, self.cv.winfo_height())
        W, H = img.size
        k = min(cw / W, ch / H)
        dw, dh = max(1, int(W * k)), max(1, int(H * k))
        ox, oy = (cw - dw) // 2, (ch - dh) // 2
        self.view = (ox, oy, dw, dh, W, H)
        self._photo = ImageTk.PhotoImage(img.resize((dw, dh), Image.BILINEAR))
        self.cv.delete("all")
        self.cv.create_image(ox, oy, anchor="nw", image=self._photo, tags=("frame",))
        self.draw_boxes()

    def item_visible(self, d, t):
        return d["start"] <= t < d["end"]

    def draw_boxes(self):
        self.cv.delete("box")
        self.boxes = []
        if not self.view or self.last_img is None or self.playing:
            return
        ox, oy, dw, dh, W, H = self.view
        part = self.current_part()
        t_abs = part["start"] + self.t_rel
        for idx, it0 in enumerate(self.items):
            it = eff_item(self.uid_of(it0), part.get("ov", True), part.get("txo"))
            if it is None:
                continue
            it = it0 if it["kind"] == "overlay" else it
            d = self.localized_item(it, part, self.part_number(self.part_idx))
            if not self.item_visible(d, t_abs):
                continue
            if it["kind"] == "overlay":
                x, y, w, h = P.overlay_box(d, W, H)
            else:
                x, y, w, h = P.text_box(d, W, H)
            x0, y0 = ox + x * dw / W, oy + y * dh / H
            x1, y1 = ox + (x + w) * dw / W, oy + (y + h) * dh / H
            selected = idx == self.sel
            self.cv.create_rectangle(x0, y0, x1, y1, outline=("#FFFFFF" if selected else NEON),
                                     width=2 if selected else 1, tags=("box",))
            self.cv.create_text(x0 + 3, y0 - 9, text=("Overlay" if it["kind"] == "overlay" else "Text"),
                                anchor="sw", fill=NEON, font=("Segoe UI", 8), tags=("box",))
            self.boxes.append((idx, x0, y0, x1, y1))

    def hit(self, x, y):
        for idx, x0, y0, x1, y1 in reversed(getattr(self, "boxes", [])):
            if x0 <= x <= x1 and y0 <= y <= y1:
                return idx, x0, y0, x1 - x0, y1 - y0
        return None

    def on_press(self, e):
        if self.pick_mode:
            self.pick_colour(e.x, e.y)
            return
        if not self.view:
            return
        h = self.hit(e.x, e.y)
        if h is None:
            self.select(None)
            return
        idx, x0, y0, bw, bh = h
        if idx != self.sel:
            self.select(idx)
        self.drag = {"idx": idx, "gx": e.x - x0, "gy": e.y - y0, "bw": bw, "bh": bh}

    def on_drag(self, e):
        if not self.drag or not self.view:
            return
        ox, oy, dw, dh, W, H = self.view
        it = self.items[self.drag["idx"]]
        left = e.x - self.drag["gx"]
        top = e.y - self.drag["gy"]
        # magnetic guides like CapCut: the centre of the frame and its edges pull the box (hold Alt = no pull)
        guides = []
        if not (e.state & 0x20000):
            bw, bh = self.drag.get("bw", 0), self.drag.get("bh", 0)
            snap = 8
            fx0, fx1, fy0, fy1 = ox, ox + dw, oy, oy + dh
            cxf, cyf = ox + dw / 2, oy + dh / 2
            for target, newleft, kind in ((cxf, cxf - bw / 2, "vc"), (fx0, fx0, "vl"), (fx1, fx1 - bw, "vr")):
                probe = left + bw / 2 if kind == "vc" else (left if kind == "vl" else left + bw)
                if abs(probe - target) <= snap:
                    left = newleft
                    guides.append(("v", target, kind == "vc"))
                    break
            for target, newtop, kind in ((cyf, cyf - bh / 2, "hc"), (fy0, fy0, "ht"), (fy1, fy1 - bh, "hb")):
                probe = top + bh / 2 if kind == "hc" else (top if kind == "ht" else top + bh)
                if abs(probe - target) <= snap:
                    top = newtop
                    guides.append(("h", target, kind == "hc"))
                    break
        if not it.get("hcenter"):                       # a centred axis stays centred while dragging
            it["x"] = round(min(100.0, max(0.0, (left - ox) / dw * 100)), 2)
        if not it.get("vcenter"):
            it["y"] = round(min(100.0, max(0.0, (top - oy) / dh * 100)), 2)
        it["pos"] = "Custom"
        fx, fy = self.field_refs.get("x"), self.field_refs.get("y")
        if fx:
            fx.set(it["x"])
        if fy:
            fy.set(it["y"])
        self.draw_boxes()
        for axis, pos, centre in guides:
            col = "#FF2BD6" if centre else "#00E5FF"
            if axis == "v":
                self.cv.create_line(pos, oy, pos, oy + dh, fill=col, width=2, dash=(6, 4), tags=("box",))
            else:
                self.cv.create_line(ox, pos, ox + dw, pos, fill=col, width=2, dash=(6, 4), tags=("box",))
        self.schedule_render()

    def on_release(self, e):
        if self.drag:
            self.drag = None
            self.refresh_editors()
            self.schedule_render()

    def toggle_pick(self):
        self.pick_mode = not self.pick_mode
        self.pick_btn.configure(text=("Click on the picture..." if self.pick_mode else "Pick colour from picture"),
                                fg_color=(NEON_D if self.pick_mode else QUIET))
        self.cv.configure(cursor="crosshair" if self.pick_mode else "")
        if self.pick_mode and (self.sel is None or self.items[self.sel]["kind"] != "overlay"):
            self.hint.configure(text="Select an overlay first, then click the colour to remove on the picture.")

    def pick_colour(self, x, y):
        self.pick_mode = False
        self.pick_btn.configure(text="Pick colour from picture", fg_color=QUIET)
        self.cv.configure(cursor="")
        if not self.view or self.last_img is None:
            return
        if self.sel is None or self.items[self.sel]["kind"] != "overlay":
            self.hint.configure(text="Select an overlay in the Overlay tab first, then pick again.")
            return
        ox, oy, dw, dh, W, H = self.view
        ix = min(W - 1, max(0, int((x - ox) / dw * W)))
        iy = min(H - 1, max(0, int((y - oy) / dh * H)))
        r, g, b = self.last_img.getpixel((ix, iy))[:3]
        it = self.items[self.sel]
        it["key_color"] = "#%02X%02X%02X" % (r, g, b)
        it["chroma"] = True
        self.hint.configure(text=f"Colour picked: {it['key_color']}. Background of this overlay is now removed.")
        self.refresh_editors()
        self.schedule_render()

    # ================================================================ live preview
    def schedule_render(self):
        if self.render_after:
            self.after_cancel(self.render_after)
        self.render_after = self.after(70, self.render_now)

    def preview_settings(self, part, number=1):
        s = dict(self.cfg)
        ovs, txs = self.localized(part, number)
        s["overlays"], s["texts"] = ovs, txs
        cap = self.cap_extra(part["start"], part["end"])
        if cap:
            s["_captions"] = cap
        return E.sanitize(s)

    def still_settings(self, s, part):
        """The settings for the still picture: captions become a normal text layer at this moment."""
        s["_pq"] = pq.factor()
        try:
            if self.cc_compare.get():
                s["_compare"] = True
        except Exception:
            pass
        cap = s.pop("_captions", None)
        if cap:
            it = CAP.still_item(cap, part["start"], part["end"], self.t_rel)
            if it:
                s["texts"] = list(s.get("texts") or []) + [it]
        return s

    def render_now(self):
        self.render_after = None
        if not self.movie:
            return
        part = self.current_part()
        t_abs = min(max(0.0, part["start"] + self.t_rel), max(0.0, self.dur - 0.05))
        self.pos_lbl.configure(text=f"Position: {tstr(self.t_rel)}")
        self.token += 1
        try:
            self.sc_refresh()
        except Exception:
            pass
        self.renderer.submit(self.movie, t_abs,
                             self.still_settings(self.preview_settings(part, self.part_number(self.part_idx)), part),
                             self.token)

    def show_frame(self, img, tok, err):
        if tok < self.shown or self.playing:
            return
        self.shown = tok
        if err:
            self.draw_placeholder("Preview error:\n" + err[-160:])
            return
        self.last_img = img
        self.draw_image(img)

    # ================================================================ silence
    def scan_key(self):
        base = (self.movie, round(float(self.sil_db.get()), 1), round(float(self.sil_min.get()), 2))
        if not self.head_on.get():
            return base
        return base + (round(self.head_seconds(), 2), repr(self.head_windows()))

    def head_windows(self):
        """'First N seconds only': just these stretches of the movie (start of every ticked part + a little margin)
        need the silence scan - so the whole movie is never read."""
        h = self.head_seconds() + 1.0
        w = sorted((round(p["start"], 3), round(min(p["end"], p["start"] + h), 3)) for p in self.parts if p["on"] and p["sil"])
        merged = []
        for a, b in w:
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        return merged

    def sil_changed(self, _=None):
        self.sil_key = None
        self.sil_summary.configure(text="Settings changed. Scan again to update.")
        self.update_sil_summary()

    def scan_silence(self, then=None):
        if not self.movie:
            messagebox.showwarning("Silence", "Please choose a movie first.")
            return
        if self.info and not self.info.get("has_audio"):
            messagebox.showerror("Silence", "This movie has no audio track.")
            return
        key = self.scan_key()
        self.sil_then = then
        self.sil_summary.configure(text="Scanning audio of the first seconds of each part ..." if self.head_on.get() else "Scanning audio (fast mode)...")
        movie, dur = self.movie, self.dur
        noise, mn = float(self.sil_db.get()), float(self.sil_min.get())
        windows = self.head_windows() if self.head_on.get() else None

        def work():
            try:
                self.q.put(("scan", (key, E.detect_silence(movie, noise, mn, dur, windows), None)))
            except Exception as e:
                self.q.put(("scan", (key, None, str(e))))
        threading.Thread(target=work, daemon=True).start()

    def update_sil_summary(self):
        if not self.movie:
            return
        if self.sil_key is None:
            if not self.sil_list:
                self.sil_summary.configure(text="Not scanned yet")
            else:
                self.sil_summary.configure(text="Settings changed. Scan again to update.")
            return
        removed = self.removed_seconds()
        n = len(self.sil_list)
        scope = f" (only the first {self.head_seconds():g} s of every part)" if self.head_on.get() else ""
        self.sil_summary.configure(text=f"Found {n} silent pauses in the movie. Selected parts will lose about "
                                        f"{removed:.1f} s of silence{scope}.")
        self.sil_text.delete("1.0", "end")
        for a, b in self.sil_list[:400]:
            self.sil_text.insert("end", f"{tstr(a)}  to  {tstr(b)}   ({b - a:.1f}s)\n")

    def removed_seconds(self):
        if not self.sil_on.get() or not self.sil_list:
            return 0.0
        total = 0.0
        for p in self.parts:
            if not (p["on"] and p["sil"]):
                continue
            he = self.head_end(p["start"], p["end"])
            keep = self.with_tail(E.silence_keep_ranges(self.sil_list, p["start"], he or p["end"], float(self.sil_pad.get()), 0.3), p["start"], p["end"])
            total += (p["end"] - p["start"]) - sum(d for _, d in keep)
        return total

    # ================================================================ export
    def export(self, with_dialogue=None):
        if with_dialogue is None:
            with_dialogue = bool(self.dl_on.get())
        if not self.cutting:
            with_dialogue = False                    # Simple Edit: editing only, nothing is cut out
        if not self.movie:
            messagebox.showwarning("Export", "Please choose a movie first.")
            return
        if self.eng:
            return
        chosen = [p for p in self.parts if p["on"]]
        if not chosen:
            messagebox.showwarning("Export", "No part is selected. Tick at least one part.")
            return
        for i, p in enumerate(self.parts, 1):
            if p["on"] and (p["end"] <= p["start"] + 0.5 or p["start"] < 0 or p["end"] > self.dur + 0.05):
                messagebox.showerror("Export", f"Part {i} has invalid times. Check its Start and End.")
                return
        try:
            dl_opts = self.dialogue_opts() if with_dialogue else None
        except ValueError as e:
            messagebox.showerror("Dialogue", str(e))
            return
        # silence is NOT scanned for the whole movie any more: every part is scanned only when its turn comes
        # (scan this part -> export it -> next part), see silence_prepare
        try:
            self.sync_export()
            s = E.sanitize(dict(self.cfg))
        except ValueError as e:
            messagebox.showerror("Export", str(e))
            return
        errs = E.validate(s, "simple")
        if errs:
            messagebox.showerror("Export", "\n".join(errs))
            return
        if with_dialogue:
            s["fade_sec"] = dialogue.FADE          # 20 ms fades at every cut
            s["_joint_fade"] = dialogue.FADE
            s["_denoise"] = bool(dl_opts["denoise"])
        items_snapshot = copy.deepcopy(self.items)
        for k in ENCODE_KEYS:
            self.app.s[k] = s[k]
        E.save_settings(self.app.sync_vars())
        plans = self.build_plans([(i, p) for i, p in enumerate(self.parts) if p["on"]])
        out_dir = self.out_dir_for(with_dialogue)
        self.exp_log.delete("1.0", "end")
        # an export that was stopped continues where it stopped: parts that are already finished are skipped
        done_idx, _ = self.pending_parts(out_dir)
        done_files = {pl["file"] for pl in plans
                      if self.done_key(out_dir, pl["file"]) in self.done_names
                      and os.path.isfile(os.path.join(out_dir, pl["file"]))}
        if done_files and self.resume_on.get():
            if len(done_files) == len(plans):
                if not messagebox.askyesno("Export", "All ticked parts are already exported.\n\nExport all of them "
                                                     "again from the beginning?"):
                    return
                for f in done_files:
                    self.done_names.discard(self.done_key(out_dir, f))
            else:
                plans = [pl for pl in plans if pl["file"] not in done_files]
                self.exp_log.insert("end", f"Continuing where the last export stopped: {len(done_files)} part(s) are "
                                           f"already exported and skipped, {len(plans)} left.\n")
        else:
            for pl in plans:                                       # starting over: nothing counts as done any more
                self.done_names.discard(self.done_key(out_dir, pl["file"]))
        self.cur_out = out_dir
        self.exp_go.configure(state="disabled")
        self.exp_stop.configure(state="normal")
        self.eng = E.StudioEngine(s, lambda m: self.q.put(("elog", m)),
                                  lambda fr, t: self.q.put(("eprog", (fr, t))),
                                  lambda c: self.q.put(("eclip", c)))
        movie, eng = self.movie, self.eng

        def log(m):
            self.q.put(("elog", m))
        sil_prep = None if with_dialogue else (self.silence_prepare(movie, log)
                                               or self.trim_prepare(movie, log, items_snapshot))

        def work():
            work_dir = os.path.join(out_dir, "_dialogue_work")
            try:
                prepare = sil_prep
                if dl_opts:
                    def prepare(plan):
                        log(f"Dialogue: finding the talking in {plan['file']} "
                            f"({plan['start']:.1f}s - {plan['end']:.1f}s)")
                        he = self.head_end(plan["start"], plan["end"])
                        pieces, _ = dialogue.analyze(movie, plan["start"], he or plan["end"], dl_opts, work_dir, log)
                        if he is not None:
                            if not pieces:      # nothing to keep in the first seconds: leave the part as it is
                                pieces = [(plan["start"], he - plan["start"])]
                            pieces = self.with_tail(pieces, plan["start"], plan["end"])
                        if not pieces:
                            return None
                        total = sum(d for _, d in pieces)
                        ovs, txs = auto_short.relative_items(
                            items_for(items_snapshot, plan.get("ov", True), plan.get("txo")), total, plan["number"])
                        log(f"  {len(pieces)} dialogue pieces, {total:.1f}s of talking "
                            f"(from {plan['end'] - plan['start']:.1f}s) - shortest piece "
                            f"{min(d for _, d in pieces):.1f}s, average {total / len(pieces):.1f}s")
                        return dict(plan, pieces=pieces, single_pass=True, overlays=ovs, texts=txs)
                eng.process(movie, plans, out_dir, prepare=prepare)
                shutil.rmtree(work_dir, ignore_errors=True)
            except Exception:
                log("ERROR:\n" + traceback.format_exc())
            self.q.put(("edone", out_dir))
        threading.Thread(target=work, daemon=True).start()

    def out_dir_for(self, with_dialogue=False):
        return os.path.join(E.OUTPUT_DIR, f"{self.file_base()}_{ {'simple': 'simple', 'viral': 'viral'}.get(self.mode, 'ai')}"
                                          + ("_dialogue" if with_dialogue else ""))

    def done_key(self, out_dir, file):
        return f"{os.path.basename(out_dir)}/{file}"

    def pending_parts(self, out_dir):
        """(already exported, still to do) among the ticked parts: (list of part numbers, list of part numbers)."""
        done, todo = [], []
        for i, p in enumerate(self.parts):
            if not p["on"]:
                continue
            f = self.plan_file(i, p)
            ok = self.done_key(out_dir, f) in self.done_names and os.path.isfile(os.path.join(out_dir, f))
            (done if ok else todo).append(i + 1)
        return done, todo

    def update_resume_label(self):
        try:
            if not self.movie or not self.parts:
                self.resume_lbl.configure(text="")
                return
            done, todo = self.pending_parts(self.out_dir_for(bool(self.dl_on.get()) and self.cutting))
            if done and todo and self.resume_on.get():
                self.resume_lbl.configure(text=f"{len(done)} part(s) already exported. Export continues with part "
                                               f"{todo[0]} ({len(todo)} left).")
            elif done and not todo:
                self.resume_lbl.configure(text="All ticked parts are already exported.")
            else:
                self.resume_lbl.configure(text="")
        except Exception:
            pass

    def file_base(self):
        base = os.path.splitext(os.path.basename(self.movie))[0]
        return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in base)[:40]

    def build_plans(self, chosen):
        """chosen: [(index, part)]. Returns one output plan per part (silence cut and numbering applied)."""
        pad = float(self.sil_pad.get())
        plans = []
        for idx, p in chosen:
            number = self.part_number(idx)
            ovs, txs = self.localized(p, number)
            pieces = [(p["start"], p["end"] - p["start"])]       # silence_prepare cuts the silence of this part only, when its turn comes
            sil_flag = bool(self.cutting and self.sil_on.get() and p["sil"])
            cap = self.cap_extra(p["start"], p["end"])
            plans.append(dict(file=self.plan_file(idx, p), start=p["start"],
                              end=p["end"], label=p.get("label", ""), pieces=pieces, overlays=ovs, texts=txs,
                              number=number, sil=sil_flag, ov=bool(p.get("ov", True)),
                              txo=copy.deepcopy(p.get("txo") or {}), extra={"_captions": cap} if cap else {}))
        return plans

    def plan_file(self, idx, p):
        mm, ss = divmod(int(p["start"]), 60)
        return f"{self.file_base()}_part{self.part_number(idx):02d}_{mm:02d}m{ss:02d}s.mp4"

    def silence_prepare(self, movie, log):
        """Returns a function that, for ONE part at a time, scans only that part's sound for silence and builds its
        pieces - so the movie is never scanned as a whole: scan part 1 -> export part 1 -> scan part 2 -> ..."""
        if not self.cutting or not self.sil_on.get():
            return None
        noise, mn, pad = float(self.sil_db.get()), float(self.sil_min.get()), float(self.sil_pad.get())
        head = self.head_seconds() if self.head_on.get() else None

        def prep(plan):
            if not plan.get("sil"):
                return plan
            a, b = plan["start"], plan["end"]
            he = a + head if head is not None and a + head < b - 0.05 else None
            scan_end = he or b
            log(f"Silence: scanning only this part ({a:.1f}s - {scan_end:.1f}s) ...")
            sil = E.detect_silence(movie, noise, mn, None, [(a, scan_end)])
            keep = E.silence_keep_ranges(sil, a, scan_end, pad, 0.3)
            pieces = keep + ([(he, b - he)] if he else [])
            log(f"  {len(sil)} silent stretch(es) found, {(b - a) - sum(d for _, d in pieces):.1f}s removed")
            return dict(plan, pieces=pieces)
        return prep

    def exp_status_set(self, text):
        self.exp_status.configure(text=text)

    def play_preview(self, whole):
        """Renders a fast, low-quality preview with the same edits, then plays it with audio."""
        if not self.movie:
            messagebox.showwarning("Preview", "Please choose a movie first.")
            return
        if self.eng:
            messagebox.showinfo("Preview", "Wait until the current export or preview has finished.")
            return
        chosen = ([(i, p) for i, p in enumerate(self.parts) if p["on"]] if whole
                  else [(self.part_idx, self.current_part())])
        if not chosen:
            messagebox.showwarning("Preview", "No part is selected.")
            return
        s = E.sanitize(dict(self.cfg))
        s["_fast"] = True
        plans = self.build_plans(chosen)
        out_dir = os.path.join(E.OUTPUT_DIR, "_preview")
        shutil.rmtree(out_dir, ignore_errors=True)
        self.exp_log.delete("1.0", "end")
        self.exp_go.configure(state="disabled")
        self.exp_stop.configure(state="normal")
        self.eng = E.StudioEngine(s, lambda m: self.q.put(("elog", m)),
                                  lambda fr, t: self.q.put(("eprog", (fr, t))), lambda c: None)
        movie, eng = self.movie, self.eng

        prev_prep = self.silence_prepare(movie, lambda m: self.q.put(("elog", m)))

        def work():
            try:
                eng.process(movie, plans, out_dir, prepare=prev_prep)
                files = [os.path.join(out_dir, p["file"]) for p in plans]
                files = [f for f in files if os.path.isfile(f)]
                if not files:
                    raise RuntimeError("No preview could be rendered (see the log).")
                if len(files) == 1:
                    target = files[0]
                else:
                    target = os.path.join(out_dir, "preview_full.mp4")
                    ok, err = E.concat_files(files, target)
                    if not ok:
                        raise RuntimeError("Joining the preview failed: " + err)
                self.q.put(("pdone", target))
            except Exception:
                self.q.put(("elog", "ERROR:\n" + traceback.format_exc()))
                self.q.put(("pdone", None))
        threading.Thread(target=work, daemon=True).start()

    def stop_export(self):
        if self.eng:
            self.eng.stop()
            self.exp_status.configure(text="Stopping...")

    # ================================================================ AI
    def find_clips_ai(self):
        if not self.movie:
            messagebox.showwarning("AI", "Please choose a movie first.")
            return
        if self.ai_eng:
            return
        try:
            s = E.sanitize(dict(self.cfg))
            for k, var in self.ai_v.items():
                s[k] = conv(E.DEFAULTS[k], var.get())
            s = E.sanitize(s)
        except ValueError as e:
            messagebox.showerror("AI", str(e))
            return
        errs = E.validate(s, "ai")
        if errs:
            messagebox.showerror("AI", "\n".join(errs))
            return
        self.ai_go.configure(state="disabled")
        self.ai_stop_btn.configure(state="normal")
        self.ai_status.configure(text="Starting AI...")
        self.ai_found = []
        self.ai_eng = E.AIEngine(s, lambda m: self.q.put(("alog", m)),
                                 lambda fr, t: self.q.put(("aprog", (fr, t))),
                                 lambda c: self.q.put(("aclip", c)))
        self.ai_eng.detect_only = True
        movie, eng = self.movie, self.ai_eng

        def work():
            try:
                eng.process(movie)
            except Exception:
                self.q.put(("alog", "ERROR:\n" + traceback.format_exc()))
            self.q.put(("adone", None))
        threading.Thread(target=work, daemon=True).start()

    def stop_ai(self):
        if self.ai_eng:
            self.ai_eng.stop()
            self.ai_status.configure(text="Stopping...")

    # ================================================================ message loop
    def poll(self):
        frame = None
        try:
            while True:
                try:
                    kind, v = self.q.get_nowait()
                except queue.Empty:
                    break
                if kind == "frame":
                    frame = v
                elif kind == "scan":
                    self.on_scan(*v)
                elif kind == "trim":
                    self.trim_result.configure(text=v)
                elif kind in ("elog", "eprog", "eclip", "edone", "pdone"):
                    self.on_export_msg(kind, v)
                elif kind in ("alog", "aprog", "aclip", "adone"):
                    self.on_ai_msg(kind, v)
                else:
                    self.on_other_msg(kind, v)
            if frame:
                self.show_frame(*frame)
        except Exception as e:
            self.exp_status.configure(text=f"UI error: {e}")
        self.after(60, self.poll)

    def on_scan(self, key, segs, err):
        if err or segs is None:
            self.sil_summary.configure(text=f"Scan failed: {err}")
            self.sil_then = None
            return
        self.sil_list, self.sil_key = segs, key
        self.update_sil_summary()
        then, self.sil_then = self.sil_then, None
        if then:
            then()

    def on_export_msg(self, kind, v):
        if kind == "elog":
            self.exp_log.insert("end", v + "\n")
            self.exp_log.see("end")
        elif kind == "eprog":
            self.exp_bar.set(v[0])
            self.exp_status.configure(text=v[1])
        elif kind == "eclip":
            self.exp_log.insert("end", f"Saved: {v['path']}\n")
            self.exp_log.see("end")
            if self.cur_out:
                self.done_names.add(self.done_key(self.cur_out, os.path.basename(v["path"])))
                self.update_resume_label()
        elif kind == "pdone":
            self.eng = None
            self.exp_go.configure(state="normal")
            self.exp_stop.configure(state="disabled")
            if v:
                self.exp_status.configure(text="Playing preview...")
                play_file(v)
            else:
                self.exp_status.configure(text="Preview failed - see the log.")
        elif kind == "edone":
            stopped = bool(getattr(self.eng, "stop_flag", False))
            self.eng = None
            self.exp_go.configure(state="normal")
            self.exp_stop.configure(state="disabled")
            self.update_resume_label()
            if stopped:
                self.exp_status.configure(text="Stopped. The next export continues from where it stopped.")
                return
            self.exp_status.configure(text="Finished. Output folder opened.")
            try:
                open_path(v)
            except Exception:
                pass

    def on_other_msg(self, kind, v):
        """Messages of a sub-class (Viral Clips)."""

    def on_ai_msg(self, kind, v):
        if kind == "alog":
            self.ai_status.configure(text=str(v)[:90])
        elif kind == "aprog":
            self.ai_bar.set(v[0])
            self.ai_status.configure(text=v[1])
        elif kind == "aclip":
            self.ai_found.append({"on": True, "sil": True, "start": round(float(v["start"]), 3),
                                  "end": round(float(v["end"]), 3),
                                  "label": f"{v.get('category', '')} (score {int(v.get('score') or 0)})"})
        elif kind == "adone":
            self.ai_eng = None
            self.ai_go.configure(state="normal")
            self.ai_stop_btn.configure(state="disabled")
            found = sorted(self.ai_found, key=lambda p: p["start"])
            self.parts = found
            self.part_idx = 0
            self.refresh_parts()
            self.select_part(0)
            self.ai_status.configure(text=f"Found {len(found)} clips. Untick any you don't want, then export.")

    # ================================================================ project (save / open)
    def _var_groups(self):
        return [self.cfg_v, self.exp_v] + ([self.ai_v] if self.mode == "ai" else [])

    def get_state(self):
        """Everything of this tab that a project file must remember. Read-only: it does not touch the preview."""
        cfg = dict(self.cfg)
        for group in self._var_groups():
            for k, var in group.items():
                try:
                    cfg[k] = conv(E.DEFAULTS[k], var.get())
                except Exception:
                    pass
        st = dict(
            movie=self.movie, cfg=cfg, items=copy.deepcopy(self.items), parts=copy.deepcopy(self.parts),
            part_idx=self.part_idx, t_rel=round(float(self.t_rel), 3), sel=self.sel,
            num_start=self.num_start.get(),
            silence=dict(on=bool(self.sil_on.get()), db=float(self.sil_db.get()), min=float(self.sil_min.get()),
                         pad=float(self.sil_pad.get()), key=list(self.sil_key) if self.sil_key else None,
                         list=[list(x) for x in self.sil_list]),
            dialogue=dict(head_on=bool(self.head_on.get()), head_sec=self.head_seconds(), on=bool(self.dl_on.get()), denoise=bool(self.dl_denoise.get()), vad=bool(self.dl_vad.get()),
                          whisper=bool(self.dl_whisper.get()), pad=float(self.dl_pad.get()),
                          minsil=float(self.dl_minsil.get()), remove=self.dl_remove.get(), lang=self.dl_lang.get(),
                          minpiece=float(self.dl_minpiece.get()), scan=bool(self.dl_scan.get())),
            trim=dict(on=bool(self.trim_on.get()), sec=self.trim_seconds(), voice=bool(self.trim_voice.get()),
                      end_on=bool(self.tend_on.get()), end_sec=self.trim_seconds(self.tend_sec)),
            exported=sorted(self.done_names), resume=bool(self.resume_on.get()),
            right_tab=self.right.get(), captions=self.cap_state())
        if self.mode == "simple":
            st["range"] = dict(start=self.p_start.get(), end=self.p_end.get(), count=self.p_count.get(),
                               length=self.p_len.get())
        return st

    def clear_movie(self):
        """Back to 'no movie loaded' (used by New project)."""
        if getattr(self, "playing", False):
            self.stop_play(render=False)
        self.movie, self.info, self.dur = "", None, 0.0
        self.movie_menu.set("(no movie - put files in input_movies)")
        self.info_lbl.configure(text="No movie loaded")
        self.items, self.sel = [], None
        self.parts, self.part_idx, self.t_rel = [], 0, 0.0
        self.done_names = set()
        self.sil_list, self.sil_key = [], None
        self.last_img = None
        self.sil_summary.configure(text="Not scanned yet")
        self.sil_text.delete("1.0", "end")
        self.pos_slider.configure(to=1)
        self.pos_slider.set(0)
        self.pos_lbl.configure(text="Position: 00:00.0")
        self.refresh_parts()
        self.redraw_items()
        self.refresh_editors()
        self.draw_placeholder()

    def _try(self, label, fn, *a, **k):
        """Runs one restore step; if it fails the other steps still run and the problem is reported."""
        try:
            return fn(*a, **k)
        except Exception as e:
            self.restore_errors.append(f"{self.mode} tab, {label}: {e}")
            return None

    def set_state(self, st, movie_path=""):
        """Puts a saved state back: movie, settings, texts, parts and the exact place where the work stopped.
        movie_path "" = no movie (the settings, texts and parts are still restored).
        Returns a list of problems (empty = everything was restored)."""
        st = st or {}
        self.restore_errors = []
        self._try("movie", self.load_movie, movie_path) if movie_path else self._try("clear", self.clear_movie)
        self._try("colour and settings", self._restore_settings, st)
        self._try("texts and parts", self._restore_items, st)
        self._try("silence", self._restore_silence, st)
        self._try("dialogue", self._restore_dialogue, st)
        self._try("clean start", self._restore_trim, st)
        self._try("captions", self.cap_restore, st.get("captions"))
        self._try("position", self._restore_view, st)
        return self.restore_errors

    def _restore_settings(self, st):
        def put(var, value):
            try:
                var.set(value)
            except Exception:
                pass
        cfg = E.sanitize(dict(st.get("cfg") or {}))
        for group in self._var_groups():
            for k, var in group.items():
                if k in cfg:
                    put(var, cfg[k])
        for key, nf in (("zoom", self.f_zoom), ("crop_x", self.f_cx), ("crop_y", self.f_cy),
                        ("blur_amount", self.f_blur), ("fit_scale", self.f_fscale), ("fit_y", self.f_fy)):
            nf.set(cfg[key])
        for key, nf in self.colour_fields.items():
            nf.set(CL.to_ui(key, cfg[key]))
        for key, nf in self.pro_fields.items():
            nf.set(cfg[key])
        self.cfg.clear()                       # after the variables: their callbacks also write into self.cfg
        self.cfg.update(cfg)
        self.show_lut()
        try:
            self.tv_fill_grid()
            self.tv_show()
        except Exception:
            pass

    def _restore_items(self, st):
        self.items = copy.deepcopy(st.get("items") or [])
        base = {"on": True, "sil": True, "ov": True, "start": 0.0, "end": 0.0, "label": ""}
        self.parts = []
        for p in (st.get("parts") or []):
            q = dict(base, **p)
            if self.dur > 0:
                q["start"] = min(float(q["start"]), self.dur)
                q["end"] = min(float(q["end"]), self.dur)
            self.parts.append(q)
        self.num_start.set(str(st.get("num_start", "1")))
        if self.mode == "simple":
            r = st.get("range") or {}
            self.p_start.set(str(r.get("start", "0")))
            self.p_end.set(str(r.get("end", "")))
            self.p_count.set(str(r.get("count", "3")))
            self.p_len.set(str(r.get("length", "0")))

    def _restore_silence(self, st):
        sl = st.get("silence") or {}
        self.sil_on.set(bool(sl.get("on", True)))
        self.sil_db.set(float(sl.get("db", -35)))
        self.sil_min.set(float(sl.get("min", 2.0)))
        self.sil_pad.set(float(sl.get("pad", 0.25)))
        self.sil_list, self.sil_key = [], None
        if self.movie and sl.get("key") and sl.get("list") is not None:
            key = tuple(sl["key"])
            if key == self.scan_key():          # the scan still matches this movie and settings
                self.sil_list, self.sil_key = [tuple(x) for x in sl["list"]], key
        self.update_sil_summary()

    def _restore_dialogue(self, st):
        dl = st.get("dialogue") or {}
        self.dl_on.set(bool(dl.get("on", False)))
        self.head_on.set(bool(dl.get("head_on", False)))
        self.head_sec.set(f"{float(dl.get('head_sec', 3)):g}")
        self.dl_denoise.set(bool(dl.get("denoise", True)))
        self.dl_vad.set(bool(dl.get("vad", True)))
        self.dl_whisper.set(bool(dl.get("whisper", False)))
        self.dl_pad.set(float(dl.get("pad", 150)))
        self.dl_minsil.set(float(dl.get("minsil", 300)))
        self.dl_minpiece.set(float(dl.get("minpiece", dialogue.MIN_PIECE)))
        self.dl_scan.set(bool(dl.get("scan", False)))
        self.dl_remove.set(str(dl.get("remove", "um, uh")))
        self.dl_lang.set(str(dl.get("lang", "")))
        self.update_cut_info()

    def _restore_trim(self, st):
        self.done_names = set(st.get("exported") or [])
        self.resume_on.set(bool(st.get("resume", True)))
        tr = st.get("trim") or {}
        self.trim_on.set(bool(tr.get("on", False)))
        self.trim_sec.set(f"{float(tr.get('sec', 3)):g}")
        self.trim_voice.set(bool(tr.get("voice", True)))
        self.tend_on.set(bool(tr.get("end_on", False)))
        self.tend_sec.set(f"{float(tr.get('end_sec', 3)):g}")

    def _restore_view(self, st):
        self.sel = None
        self.refresh_parts()
        self.redraw_items()
        self.refresh_editors()
        idx = int(st.get("part_idx", 0) or 0)
        self.select_part(min(max(0, idx), max(0, len(self.parts) - 1)))
        length = max(0.1, self.current_part()["end"] - self.current_part()["start"])
        t = min(max(0.0, float(st.get("t_rel", 0.0) or 0.0)), length)
        self.pos_slider.set(t)                 # exactly where the work stopped
        self.on_pos_slider(t)
        sel = st.get("sel")
        if isinstance(sel, int) and 0 <= sel < len(self.items):
            self.select(sel)
        try:
            if st.get("right_tab"):
                self.right.set(st["right_tab"])
        except Exception:
            pass

    def on_close_cleanup(self):
        for eng in (self.eng, self.ai_eng):
            if eng:
                eng.stop()

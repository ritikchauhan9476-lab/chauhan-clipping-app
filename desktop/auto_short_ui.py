"""Auto Short tab: pick a movie (Simple Edit tab), press one button, get continuous-dialogue shorts one by one.

Silence is cut from the picture AND the sound. Shorts appear in the list on the right as soon as each one is
finished, while the scan of the rest of the movie goes on. Colour, Aspect & Crop, Overlay, Text and Export
settings come from the Simple Edit tab, so the look is the same as in manual editing.
"""
import copy
import json
import os
import queue
import threading
import traceback

import customtkinter as ctk
from tkinter import messagebox

import auto_short
import dialogue
import engine as E
from studio import play_file
from widgets import (NEON, GREY, TEXT, QUIET, QUIET_H, DANGER, DANGER_H, NumField, open_path)


class AutoShortFrame(ctk.CTkFrame):
    def __init__(self, parent, app, simple):
        super().__init__(parent, corner_radius=10)
        self.app = app
        self.simple = simple
        self.q = queue.Queue()
        self.running = False
        self.job = None
        self.resume = None                  # where a stopped run carries on (also saved in the project)
        self.out_dir = ""
        self.shown_movie = None
        self.plans = []                      # reviewed shorts: planned, edited, exported
        self.exporter = None                 # an AutoShortJob that only exports (settings of the run)
        self.exporting = False
        self.export_queue = []
        self.editor = None
        self.grid_columnconfigure(0, weight=0, minsize=400)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # ---------------- top bar
        top = ctk.CTkFrame(self, corner_radius=10)
        top.grid(row=0, column=0, columnspan=2, sticky="ew", padx=8, pady=8)
        self.movie_lbl = ctk.CTkLabel(top, text="Movie: (choose a movie in the Simple Edit tab)", anchor="w")
        self.movie_lbl.pack(side="left", padx=10, pady=8)
        self.go_btn = ctk.CTkButton(top, text="CREATE AUTO SHORTS", width=210, height=38,
                                    font=ctk.CTkFont(size=14, weight="bold"), command=self.start)
        self.go_btn.pack(side="right", padx=(6, 10))
        self.stop_btn = ctk.CTkButton(top, text="Stop", width=80, height=38, fg_color=DANGER, hover_color=DANGER_H,
                                      text_color=TEXT, state="disabled", command=self.stop)
        self.stop_btn.pack(side="right", padx=6)
        self.cont_btn = ctk.CTkButton(top, text="Continue", width=110, height=38, state="disabled",
                                      command=self.continue_run)
        self.cont_btn.pack(side="right", padx=6)
        self.resume_lbl = ctk.CTkLabel(top, text="", text_color=GREY, anchor="w")
        self.resume_lbl.pack(side="left", padx=10)
        ctk.CTkButton(top, text="Open folder", width=110, height=38, fg_color=QUIET, hover_color=QUIET_H,
                      text_color=TEXT, command=self.open_folder).pack(side="right", padx=6)
        self.exp_all_btn = ctk.CTkButton(top, text="EXPORT ALL", width=120, height=38, state="disabled",
                                         command=self.export_all)
        self.exp_all_btn.pack(side="right", padx=6)

        # ---------------- left: settings
        left = ctk.CTkScrollableFrame(self, fg_color="transparent", width=380)
        left.grid(row=1, column=0, sticky="nsew", padx=(8, 4), pady=(0, 8))
        self.build_settings(left)

        # ---------------- right: progress, finished shorts, log
        right = ctk.CTkFrame(self, fg_color="transparent")
        right.grid(row=1, column=1, sticky="nsew", padx=(4, 8), pady=(0, 8))
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(2, weight=1)
        right.grid_rowconfigure(4, weight=1)
        self.bar = ctk.CTkProgressBar(right)
        self.bar.set(0)
        self.bar.grid(row=0, column=0, sticky="ew", padx=4, pady=(2, 2))
        self.status = ctk.CTkLabel(right, text="Ready", text_color=GREY, anchor="w")
        self.status.grid(row=1, column=0, sticky="ew", padx=6)
        self.list_box = ctk.CTkScrollableFrame(right, label_text="SHORTS READY (they appear one by one)",
                                               label_text_color=NEON)
        self.list_box.grid(row=2, column=0, sticky="nsew", padx=4, pady=(6, 4))
        self.empty_lbl = ctk.CTkLabel(self.list_box, text="No short yet.", text_color=GREY)
        self.empty_lbl.pack(anchor="w", padx=8, pady=6)
        ctk.CTkLabel(right, text="LOG", text_color=NEON, anchor="w",
                     font=ctk.CTkFont(size=12, weight="bold")).grid(row=3, column=0, sticky="w", padx=6)
        self.log_box = ctk.CTkTextbox(right, wrap="word", height=150)
        self.log_box.grid(row=4, column=0, sticky="nsew", padx=4, pady=(0, 2))

        self.after(200, self.poll)
        self.after(800, self.tick)

    # ================================================================ settings panel
    def build_settings(self, f):
        def head(text):
            ctk.CTkLabel(f, text=text, font=ctk.CTkFont(size=13, weight="bold"), text_color=NEON,
                         anchor="w").pack(anchor="w", padx=8, pady=(12, 3))

        def note(text):
            ctk.CTkLabel(f, text=text, text_color=GREY, wraplength=340, justify="left",
                         anchor="w").pack(anchor="w", padx=8, pady=(0, 4))

        head("CHECK BEFORE EXPORT")
        self.review = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(f, text="Show every short first - check it, play it and edit it on a timeline, then export",
                        variable=self.review, text_color=TEXT).pack(anchor="w", padx=8, pady=3)
        note("The shorts appear in the list without being exported. 'Check / edit' opens the timeline: play it, "
             "split, delete, drag an edge to bring back a cut part, move pieces. Then export one, or EXPORT ALL. "
             "Untick this to export every short at once, like before.")

        head("WHICH PART OF THE MOVIE")
        self.use_parts = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(f, text="Only the parts ticked in the Simple Edit tab", variable=self.use_parts,
                        text_color=TEXT).pack(anchor="w", padx=8, pady=3)
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=2)
        ctk.CTkLabel(row, text="Start (sec)", text_color=TEXT, width=80, anchor="w").pack(side="left")
        self.r_start = ctk.CTkEntry(row, width=80)
        self.r_start.insert(0, "0")
        self.r_start.pack(side="left", padx=(0, 12))
        ctk.CTkLabel(row, text="End (sec)", text_color=TEXT, width=70, anchor="w").pack(side="left")
        self.r_end = ctk.CTkEntry(row, width=80, placeholder_text="movie end")
        self.r_end.pack(side="left")
        note("Leave End empty to scan to the end of the movie. With 'ticked parts', every ticked part is "
             "scanned on its own, one after the other.")

        head("SHORT LENGTH")
        self.min_len = NumField(f, "Minimum (sec)", 5, 120, 1, auto_short.MIN_LEN, "{:.0f}", None, label_width=130)
        self.min_len.pack(fill="x", padx=2, pady=2)
        self.max_len = NumField(f, "Maximum (sec)", 10, 180, 1, auto_short.MAX_LEN, "{:.0f}", None, label_width=130)
        self.max_len.pack(fill="x", padx=2, pady=2)
        self.keep_last = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(f, text="Keep the last short even if it is shorter than the minimum", variable=self.keep_last,
                        text_color=TEXT).pack(anchor="w", padx=8, pady=4)

        head("TALKING DETECTION (AI)")
        self.pad = NumField(f, "Speech padding (ms)", 0, 500, 10, dialogue.PAD_MS, "{:.0f}", None, label_width=150)
        self.pad.pack(fill="x", padx=2, pady=2)
        self.minsil = NumField(f, "Minimum silence (ms)", 50, 1000, 10, dialogue.MIN_SIL_MS, "{:.0f}", None,
                               label_width=150)
        self.minsil.pack(fill="x", padx=2, pady=2)
        self.tail = NumField(f, "End-of-sentence padding (ms)", 0, 1000, 10, 350, "{:.0f}", None, label_width=150)
        self.tail.pack(fill="x", padx=2, pady=2)
        self.mincut = NumField(f, "Shortest pause that is cut (ms)", 0, 2000, 50, 500, "{:.0f}", None, label_width=150)
        self.mincut.pack(fill="x", padx=2, pady=2)
        self.minpiece = NumField(f, "Shortest clip (s)", 0, 5, 0.1, 1.5, "{:.1f}", None,
                                 label_width=150)
        self.minpiece.pack(fill="x", padx=2, pady=2)
        self.vthr = NumField(f, "Talking sensitivity", 0.2, 0.8, 0.05, 0.45, "{:.2f}",
                             None, label_width=150)
        self.vthr.pack(fill="x", padx=2, pady=2)
        note("Fewer flash cuts: pauses shorter than 'Shortest pause that is cut' stay in (a tiny cut only makes the "
             "picture jump), and no clip is shorter than 'Shortest clip'. End-of-sentence padding keeps the last "
             "syllables of every sentence. Lower talking sensitivity keeps soft / quiet talking. A short ends at the biggest pause, so it does not stop in the middle of "
             "talking.")
        self.denoise = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(f, text="Noise reduction on the sound", variable=self.denoise,
                        text_color=TEXT).pack(anchor="w", padx=8, pady=4)
        self.scan_pic = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(f, text="Scan the picture: skip fast-cut montage, cut on shot changes",
                        variable=self.scan_pic, text_color=TEXT).pack(anchor="w", padx=8, pady=4)
        note("Everything where nobody is talking is cut from the picture AND the sound. Smaller padding = tighter, "
             "faster talking. Shortest clip: no piece is shorter than this, so there are no 0.2 s flashes. Scan the "
             "picture: parts with very fast picture cuts (action montage, music) are skipped and every cut is moved "
             "onto a real shot change (a little slower). The detector is the Silero AI model (run install_ai.bat once); without it a simpler "
             "built-in detector is used.")

        self.build_ai_edit(f, head, note)

        head("KEEP VIEWERS WATCHING (retention boost)")
        self.bo = {}
        for key, text, default in (
                ("zoom", "Punch-in zoom on the cuts (the picture switches wide / close, so jump cuts look planned)", True),
                ("bar", "Progress bar along the top (people stay to see it fill)", True),
                ("loud", "Even, loud speech (quiet parts are lifted - nobody swipes away because of low volume)", True),
                ("crisp", "Crisp and vivid picture (a little sharper, a little more colour)", True),
                ("part_label", "'PART n' label for the first 3 seconds (makes people look for the next part)", True)):
            self.bo[key] = ctk.BooleanVar(value=default)
            ctk.CTkCheckBox(f, text=text, variable=self.bo[key], text_color=TEXT).pack(anchor="w", padx=8, pady=3)
        self.bo_pct = NumField(f, "Zoom strength (%)", 2, 20, 1, 8, "{:.0f}", None, label_width=150)
        self.bo_pct.pack(fill="x", padx=2, pady=2)
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=2)
        ctk.CTkLabel(row, text="Opening text", text_color=TEXT, width=100, anchor="w").pack(side="left")
        self.bo_hook = ctk.CTkEntry(row, width=300, placeholder_text="optional, shown for the first 3 s, e.g. Wait for it ...")
        self.bo_hook.pack(side="left")
        note("All of this is done in the same single export pass with light filters, so exporting is only a little "
             "slower. Switch everything off and the shorts are exactly as before. Opening text can use {n} for the "
             "short number.")

        head("SCENE CHANGES")
        self.sc_trans = ctk.BooleanVar(value=False)
        self.sc_pos = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(f, text="Fade transition at scene changes (not on quick 2-3 s cuts, the sound is not touched)",
                        variable=self.sc_trans, text_color=TEXT,
                        command=lambda: setattr(self, "exporter", None)).pack(anchor="w", padx=8, pady=3)
        ctk.CTkCheckBox(f, text="Every scene's own left-right position (set in Simple Edit > Speed & Effects)",
                        variable=self.sc_pos, text_color=TEXT,
                        command=lambda: setattr(self, "exporter", None)).pack(anchor="w", padx=8, pady=3)
        note("Fade type, length and the shortest scene that gets a transition are set in Simple Edit > Speed & "
             "Effects > SCENE CHANGES. A join of two pieces from different scenes counts as a scene change too.")

        head("LOOK OF THE SHORTS")
        note("Colour, Aspect & Crop, Overlay, Text and Export (quality, codec) settings come from the Simple Edit "
             "tab. Overlay and text times count from the start of each short. Use {n} with Auto-number in a text to "
             "get Part 1, Part 2, ... Text editing with Whisper (words to remove) uses the Simple Edit > Dialogue tab.")

    # ================================================================ project (save / open)
    def get_state(self):
        return dict(resume=copy.deepcopy(self.resume), review=bool(self.review.get()),
                    plans=copy.deepcopy([{k: v for k, v in d.items() if k not in ("row", "lbl", "busy")} for d in self.plans]),
                    use_parts=bool(self.use_parts.get()), start=self.r_start.get(), end=self.r_end.get(),
                    min_len=float(self.min_len.get()), max_len=float(self.max_len.get()),
                    keep_last=bool(self.keep_last.get()), pad=float(self.pad.get()),
                    minsil=float(self.minsil.get()), denoise=bool(self.denoise.get()),
                    min_piece=float(self.minpiece.get()), scan_picture=bool(self.scan_pic.get()),
                    tail=float(self.tail.get()), mincut=float(self.mincut.get()), vthr=float(self.vthr.get()),
                    boost=self.boost_opts(True), smart_edit=self.smart_opts(),
                    scene_trans=bool(self.sc_trans.get()), scene_pos=bool(self.sc_pos.get()))

    # ---------------- AI smart edit (silence cut by meaning + AI captions), each part on / off
    def build_ai_edit(self, f, head, note):
        import viral as V
        import captions as CAP
        import smartcut
        head("AI SMART EDIT (Hindi / English)")
        self.ai_v = {}
        v = self.ai_v

        def check(key, text, val):
            v[key] = ctk.BooleanVar(value=val)
            ctk.CTkCheckBox(f, text=text, variable=v[key], text_color=TEXT).pack(anchor="w", padx=8, pady=2)

        def row(label, make):
            r = ctk.CTkFrame(f, fg_color="transparent")
            r.pack(fill="x", padx=8, pady=2)
            ctk.CTkLabel(r, text=label, text_color=TEXT, width=120, anchor="w").pack(side="left")
            w = make(r)
            w.pack(side="left", fill="x", expand=True)
            return w

        def menu(key, label, values, val):
            v[key] = ctk.StringVar(value=val if val in values else values[0])
            row(label, lambda r: ctk.CTkOptionMenu(r, values=list(values), variable=v[key], dynamic_resizing=False))

        check("smart", "AI smart cut: cut silence like a human editor (never inside a word, breaths kept)", False)
        check("ai_cut", "Let the AI cut stammering, false starts and repeats", True)
        check("fillers", "Remove filler sounds (umm, aa, uh)", True)
        check("captions", "AI captions on every short (from the heard words)", False)
        menu("cap_style", "Caption style", list(CAP.STYLES), next(iter(CAP.STYLES)))
        menu("cap_pos", "Caption place", list(CAP.POSITIONS), "Lower third")
        menu("script", "Caption letters", smartcut.SCRIPTS, smartcut.SCRIPTS[0])
        ai = dict((self.app.prefs or {}).get("viral_ai") or {})
        labels = [x["label"] for x in V.PROVIDERS.values()]
        cur = V.PROVIDERS.get(ai.get("provider") or "offline", V.PROVIDERS["offline"])["label"]
        menu("provider", "AI service", labels, cur)
        v["key"] = ctk.StringVar(value=ai.get("key", ""))
        row("Key", lambda r: ctk.CTkEntry(r, textvariable=v["key"], show="*", placeholder_text="paste your key"))
        v["model"] = ctk.StringVar(value=ai.get("model", ""))
        row("Model", lambda r: ctk.CTkEntry(r, textvariable=v["model"], placeholder_text="empty = default"))
        menu("speech", "Words from", list(V.SPEECH.values())[:1] + [V.SPEECH["cloud"], V.SPEECH["gemini"]],
             V.SPEECH["local"])
        menu("whisper", "Whisper model", E.WHISPER, "small")
        v["lang"] = ctk.StringVar(value="hi")
        row("Speech language", lambda r: ctk.CTkEntry(r, textvariable=v["lang"], placeholder_text="hi, en or auto"))
        r = ctk.CTkFrame(f, fg_color="transparent")
        r.pack(fill="x", padx=8, pady=2)
        ctk.CTkButton(r, text="Test the key", width=110, command=self.test_ai_key).pack(side="left")
        self.ai_test_lbl = ctk.CTkLabel(r, text="", text_color=GREY, anchor="w", wraplength=220, justify="left")
        self.ai_test_lbl.pack(side="left", padx=6)
        for k in ("provider", "key", "model"):
            v[k].trace_add("write", lambda *a: self.save_ai_prefs())
        note("Smart cut hears every word (Whisper on this PC understands Hindi + English, no internet needed) and "
             "cuts only real pauses: a breath inside a sentence stays, a pause after a sentence is cut with a little "
             "natural gap - so it feels edited by hand. With an AI service (free: Google Gemini from "
             "aistudio.google.com, or Groq; or Ollama / LM Studio on this PC without internet) the AI also reads the "
             "lines, cuts stammering / repeats and can write the captions in Devanagari, Roman Hinglish or English. "
             "The same key is used in Viral Clips. Everything off = the normal talking detection, as before.")

    def ai_settings(self):
        import viral as V
        v = self.ai_v
        prov = V.PROVIDER_BY_LABEL.get(v["provider"].get(), "offline")
        old = dict((self.app.prefs or {}).get("viral_ai") or {})
        return dict(old, provider=prov, key=v["key"].get().strip(), model=v["model"].get().strip())

    def save_ai_prefs(self):
        try:
            self.app.prefs["viral_ai"] = self.ai_settings()
            import project as PRJ
            PRJ.write_prefs(self.app.prefs)
        except Exception:
            pass

    def smart_opts(self):
        import viral as V
        v = self.ai_v
        return dict(smart=bool(v["smart"].get()), ai_cut=bool(v["ai_cut"].get()), fillers=bool(v["fillers"].get()),
                    captions=bool(v["captions"].get()), cap_style=v["cap_style"].get(), cap_pos=v["cap_pos"].get(),
                    script=v["script"].get(), speech=V.SPEECH_BY_LABEL.get(v["speech"].get(), "local"),
                    whisper_model=v["whisper"].get(), lang=v["lang"].get().strip())

    def test_ai_key(self):
        import viral as V
        ai = self.ai_settings()
        if ai["provider"] == "offline":
            self.ai_test_lbl.configure(text="Built-in: no AI service, no key needed.")
            return
        self.ai_test_lbl.configure(text="Testing ...")

        def work():
            try:
                msg = "The key works." if V.test_key(ai) else "The AI answered, but not as expected."
            except Exception as e:
                msg = str(e)[:200]
            self.q.put(("aitest", msg))
        threading.Thread(target=work, daemon=True).start()

    def boost_opts(self, always=False):
        """Retention boost settings. Empty dict = everything off (unless always: for saving the project)."""
        d = {k: bool(v.get()) for k, v in self.bo.items()}
        d.update(zoom_pct=float(self.bo_pct.get()), hook=self.bo_hook.get().strip())
        if not always and not (any(d[k] for k in self.bo) or d["hook"]):
            return {}
        return d

    def set_state(self, st):
        st = st or {}
        self.set_resume(st.get("resume"))
        self.review.set(bool(st.get("review", True)))
        self.clear_list()
        for d in st.get("plans") or []:
            if d.get("pieces"):
                self.add_plan_row(dict(d))
        self.use_parts.set(bool(st.get("use_parts", False)))
        for entry, key, default in ((self.r_start, "start", "0"), (self.r_end, "end", "")):
            entry.delete(0, "end")
            entry.insert(0, str(st.get(key, default)))
        self.min_len.set(float(st.get("min_len", auto_short.MIN_LEN)))
        self.max_len.set(float(st.get("max_len", auto_short.MAX_LEN)))
        self.keep_last.set(bool(st.get("keep_last", False)))
        self.pad.set(float(st.get("pad", dialogue.PAD_MS)))
        self.minsil.set(float(st.get("minsil", dialogue.MIN_SIL_MS)))
        self.denoise.set(bool(st.get("denoise", True)))
        self.minpiece.set(float(st.get("min_piece", 1.5)))
        self.tail.set(float(st.get("tail", 350)))
        self.mincut.set(float(st.get("mincut", 500)))
        self.vthr.set(float(st.get("vthr", 0.45)))
        self.scan_pic.set(bool(st.get("scan_picture", True)))
        self.sc_trans.set(bool(st.get("scene_trans", False)))
        self.sc_pos.set(bool(st.get("scene_pos", False)))
        self.exporter = None
        so = st.get("smart_edit") or {}
        import viral as V
        for k in ("smart", "ai_cut", "fillers", "captions"):
            if k in so:
                self.ai_v[k].set(bool(so[k]))
        for k in ("cap_style", "cap_pos", "script", "lang"):
            if so.get(k):
                self.ai_v[k].set(str(so[k]))
        if so.get("whisper_model"):
            self.ai_v["whisper"].set(so["whisper_model"])
        if so.get("speech") in V.SPEECH:
            self.ai_v["speech"].set(V.SPEECH[so["speech"]])
        bo = st.get("boost") or {}
        for k, v in self.bo.items():
            v.set(bool(bo.get(k, True)))
        self.bo_pct.set(float(bo.get("zoom_pct", 8)))
        self.bo_hook.delete(0, "end")
        self.bo_hook.insert(0, str(bo.get("hook", "")))

    # ================================================================ helpers
    def refresh_movie(self):
        name = os.path.basename(self.simple.movie) if self.simple.movie else None
        if name != self.shown_movie:
            self.shown_movie = name
            self.movie_lbl.configure(text=f"Movie: {name}" if name else
                                     "Movie: (choose a movie in the Simple Edit tab)")
            if not self.running:                      # another movie: show its own Continue point, if any
                try:
                    self.set_resume(self.find_resume())
                except Exception:
                    self.set_resume(None)

    def tick(self):
        self.refresh_movie()
        self.after(800, self.tick)

    def open_folder(self):
        folder = self.out_dir if self.out_dir and os.path.isdir(self.out_dir) else E.OUTPUT_DIR
        os.makedirs(folder, exist_ok=True)
        open_path(folder)

    def log(self, msg):
        self.q.put(("log", str(msg)))

    def add_short_row(self, d):
        if self.empty_lbl is not None:
            self.empty_lbl.destroy()
            self.empty_lbl = None
        row = ctk.CTkFrame(self.list_box, fg_color="transparent")
        row.pack(fill="x", padx=2, pady=2)
        ctk.CTkLabel(row, text=f"Short {d['number']}  -  {d['length']:.0f} s  -  {d['name']}", text_color=TEXT,
                     anchor="w").pack(side="left", padx=4)
        ctk.CTkButton(row, text="Folder", width=64, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda p=os.path.dirname(d["path"]): open_path(p)).pack(side="right", padx=2)
        ctk.CTkButton(row, text="Play", width=64, command=lambda p=d["path"]: play_file(p)).pack(side="right", padx=2)

    # ---------------- reviewed shorts (check / edit before export)
    def add_plan_row(self, d):
        if self.empty_lbl is not None:
            self.empty_lbl.destroy()
            self.empty_lbl = None
        row = ctk.CTkFrame(self.list_box, fg_color="transparent")
        row.pack(fill="x", padx=2, pady=2)
        d["row"] = row
        lbl = ctk.CTkLabel(row, text="", text_color=TEXT, anchor="w")
        lbl.pack(side="left", padx=4)
        d["lbl"] = lbl
        ctk.CTkButton(row, text="Export", width=70, command=lambda d=d: self.export_one(d)).pack(side="right", padx=2)
        ctk.CTkButton(row, text="Play", width=56, fg_color=QUIET, hover_color=QUIET_H, text_color=TEXT,
                      command=lambda d=d: play_file(d["path"]) if d.get("exported") and os.path.isfile(d["path"])
                      else self.open_editor(d)).pack(side="right", padx=2)
        ctk.CTkButton(row, text="Check / edit", width=100, command=lambda d=d: self.open_editor(d)).pack(side="right", padx=2)
        self.plans.append(d)
        self.update_plan_row(d)
        self.update_export_all()

    def update_plan_row(self, d):
        length = sum(x[1] for x in d["pieces"])
        state = "EXPORTED" if d.get("exported") else ("exporting ..." if d.get("busy") else
                                                      ("edited" if d.get("edited") else "not exported yet"))
        try:
            d["lbl"].configure(text=f"Short {d['number']}  -  {length:.0f} s  -  {len(d['pieces'])} piece(s)  -  {state}",
                               text_color=NEON if d.get("exported") else TEXT)
        except Exception:
            pass

    def update_export_all(self):
        todo = [d for d in self.plans if not d.get("exported") and not d.get("busy")]
        self.exp_all_btn.configure(state="normal" if todo and not self.exporting else "disabled")

    def scene_flags(self):
        """Auto Short's own on / off of the scene transition and the per-scene position."""
        return dict(trans_on=bool(self.sc_trans.get()), scene_on=bool(self.sc_pos.get()))

    def make_exporter(self):
        """The settings of the shorts (Simple Edit look + Auto Short boost), to check and export planned shorts."""
        sm = self.simple
        if self.exporter is not None and self.exporter.movie == sm.movie:
            return self.exporter
        sm.sync_export()
        s = E.sanitize(dict(sm.cfg))
        s.update(self.scene_flags())
        cap = sm.cap_full()
        if cap:
            s["_captions"] = cap
        opts = dict(denoise=bool(self.denoise.get()), boost=self.boost_opts(), smart_edit=self.smart_opts(),
                    ai=self.ai_settings())
        self.out_dir = self.out_dir or os.path.join(E.OUTPUT_DIR, f"{sm.file_base()}_auto_short")
        self.exporter = auto_short.AutoShortJob(sm.movie, [], opts, s, copy.deepcopy(sm.items), self.out_dir,
                                                self.log, lambda *a: None, lambda d: None,
                                                min_len=float(self.min_len.get()), max_len=float(self.max_len.get()))
        return self.exporter

    def open_editor(self, d):
        if not self.simple.movie:
            messagebox.showwarning("Auto Short", "Choose the movie in the Simple Edit tab first.")
            return
        if d.get("busy"):
            return
        import short_editor
        try:
            if self.editor is not None and self.editor.winfo_exists():
                self.editor.close()
        except Exception:
            pass

        def saved(pieces, export_now, d=d):
            if [list(p) for p in pieces] != [list(p) for p in d["pieces"]]:
                d["pieces"] = [list(p) for p in pieces]
                d["edited"] = True
                if d.get("exported"):
                    d["exported"] = False             # changed after export: export it again
            self.update_plan_row(d)
            self.update_export_all()
            if export_now:
                self.export_one(d)
        self.editor = short_editor.ShortEditor(self, self.simple.movie, d, self.make_exporter(), saved,
                                               float(self.min_len.get()), float(self.max_len.get()))

    def export_one(self, d):
        if d.get("busy"):
            return
        d["busy"] = True
        self.export_queue.append(d)
        self.update_plan_row(d)
        self.update_export_all()
        self.run_exports()

    def export_all(self):
        for d in self.plans:
            if not d.get("exported") and not d.get("busy"):
                d["busy"] = True
                self.export_queue.append(d)
                self.update_plan_row(d)
        self.update_export_all()
        self.run_exports()

    def run_exports(self):
        if self.exporting or not self.export_queue:
            return
        try:
            exp = self.make_exporter()
        except Exception as e:
            messagebox.showerror("Export", str(e))
            for d in self.export_queue:
                d["busy"] = False
                self.update_plan_row(d)
            self.export_queue = []
            return
        exp.stopped = False
        exp.runner.stop_flag = False
        self.exporting = True
        self.stop_btn.configure(state="normal")
        self.update_export_all()

        def work():
            while self.export_queue and not exp.stopped:
                d = self.export_queue.pop(0)
                try:
                    path = exp.export_planned([tuple(p) for p in d["pieces"]], d["number"], words=d.get("words"))
                except Exception:
                    self.log("ERROR:\n" + traceback.format_exc())
                    path = None
                self.q.put(("exported", (d, path)))
            self.q.put(("exports_done", None))
        threading.Thread(target=work, daemon=True).start()

    def clear_list(self):
        self.plans = []
        for w in self.list_box.winfo_children():
            w.destroy()
        self.empty_lbl = ctk.CTkLabel(self.list_box, text="No short yet.", text_color=GREY)
        self.empty_lbl.pack(anchor="w", padx=8, pady=6)

    # ================================================================ run
    # ================================================================ continue after Stop
    def set_resume(self, r):
        """r: dict from AutoShortJob.mark(), or None. Shows the Continue button when there is work left."""
        if r and not r.get("finished") and r.get("ranges"):
            self.resume = dict(r)
            self.cont_btn.configure(state="normal" if not self.running else "disabled")
            m, sec = divmod(int(float(r.get("pos", 0))), 60)
            h, m = divmod(m, 60)
            at = f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"
            self.resume_lbl.configure(text=f"Stopped at {at} - press Continue (next short: "
                                           f"{int(r.get('next_number', 1))})")
        else:
            self.resume = None
            self.cont_btn.configure(state="disabled")
            self.resume_lbl.configure(text="")

    def find_resume(self):
        """The Continue point for the movie now chosen: from this session/project, else from _resume.json."""
        mv = self.simple.movie
        r = self.resume
        if r and os.path.normcase(os.path.abspath(r.get("movie", ""))) == os.path.normcase(os.path.abspath(mv or "")):
            return r
        if mv:
            f = os.path.join(E.OUTPUT_DIR, f"{self.simple.file_base()}_auto_short", "_resume.json")
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    d = json.load(fh)
                if not d.get("finished") and os.path.normcase(os.path.abspath(d.get("movie", ""))) == \
                        os.path.normcase(os.path.abspath(mv)):
                    return d
            except (OSError, ValueError):
                pass
        return None

    def continue_run(self):
        r = self.find_resume()
        if not r:
            messagebox.showinfo("Auto Short", "There is nothing to continue for this movie.")
            self.set_resume(None)
            return
        self.start(resume=r)

    def start(self, resume=None):
        if self.running:
            return
        sm = self.simple
        self.refresh_movie()
        if not sm.movie:
            messagebox.showwarning("Auto Short", "Choose a movie in the Simple Edit tab first.")
            return
        try:
            min_len, max_len = float(self.min_len.get()), float(self.max_len.get())
            if max_len - min_len < 3:
                raise ValueError("Maximum length must be at least 3 seconds longer than the minimum.")
            if resume:
                all_ranges = [tuple(map(float, x)) for x in resume["ranges"]]
                ri = min(max(0, int(resume.get("range_index", 0))), len(all_ranges) - 1)
                pos = float(resume.get("pos", all_ranges[ri][0]))
                a, b = all_ranges[ri]
                ranges = [(max(a, min(pos, b)), b)] + all_ranges[ri + 1:]
                ranges = [(x, y) for x, y in ranges if y - x > 0.5]
                if not ranges:
                    self.set_resume(None)
                    raise ValueError("This run was already finished - nothing is left to continue.")
            elif self.use_parts.get():
                ranges = [(float(p["start"]), float(p["end"])) for p in sm.parts if p["on"]]
                if not ranges:
                    raise ValueError("No part is ticked in the Simple Edit tab.")
            else:
                a = max(0.0, float(self.r_start.get().strip() or 0))
                b = float(self.r_end.get().strip()) if self.r_end.get().strip() else sm.dur
                b = min(b, sm.dur)
                if b - a < min_len:
                    raise ValueError("The range is shorter than the minimum short length.")
                ranges = [(a, b)]
            opts = dict(sm.dialogue_opts())
            opts.update(pad_ms=int(self.pad.get()), min_sil_ms=int(self.minsil.get()),
                        denoise=bool(self.denoise.get()), vad=True, min_piece=float(self.minpiece.get()),
                        scan_picture=bool(self.scan_pic.get()), boost=self.boost_opts(),
                        tail_ms=int(self.tail.get()), min_cut_ms=int(self.mincut.get()),
                        vad_threshold=float(self.vthr.get()), smart_edit=self.smart_opts(), ai=self.ai_settings())
            so, ai = opts["smart_edit"], opts["ai"]
            if so["smart"] or so["captions"]:
                if so["speech"] == "gemini" and ai["provider"] != "gemini":
                    raise ValueError("'Gemini listens' needs the AI service Google Gemini and its key.")
                if so["speech"] == "cloud" and ai["provider"] not in ("groq", "openai", "custom", "gemini"):
                    raise ValueError("Cloud speech-to-text needs the service Groq, OpenAI or Gemini (with its key).")
                if ai["provider"] not in ("offline", "ollama", "lmstudio", "custom") and not ai["key"] and \
                        (so["ai_cut"] or so["speech"] != "local" or so["script"] != "As spoken"):
                    raise ValueError("Paste the key of the AI service (AI SMART EDIT), or choose "
                                     "'Built-in (offline, no key)'.")
        except ValueError as e:
            messagebox.showerror("Auto Short", str(e) if str(e) and "could not convert" not in str(e)
                                 else "Please enter the Start / End values as numbers.")
            return
        try:
            sm.sync_export()
            s = E.sanitize(dict(sm.cfg))
            s.update(self.scene_flags())
        except ValueError as e:
            messagebox.showerror("Export", str(e))
            return
        errs = E.validate(s, "simple")
        if errs:
            messagebox.showerror("Export", "\n".join(errs))
            return
        cap = sm.cap_full()                          # captions of Simple Edit (Captions tab) go on every short
        if cap:
            s["_captions"] = cap
        self.out_dir = os.path.join(E.OUTPUT_DIR, f"{sm.file_base()}_auto_short")
        self.log_box.delete("1.0", "end")
        self.clear_list()
        self.bar.set(0)
        self.running = True
        self.go_btn.configure(state="disabled")
        self.cont_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        if resume:
            first = int(resume.get("next_number", sm.part_number(0)))
            prior = [d for d in resume.get("made", []) if os.path.isfile(d.get("path", "")) or d.get("planned")]
            for d in prior:
                if d.get("planned"):
                    self.add_plan_row(dict(d))
                else:
                    self.add_short_row(d)
            all_ranges, base = resume["ranges"], ri
            self.status.configure(text="Continuing ...")
            self.log(f"Continuing from {ranges[0][0]:.0f}s - {len(prior)} short(s) were already made, "
                     f"the next one is number {first}.")
        else:
            first, prior, all_ranges, base = sm.part_number(0), [], [list(x) for x in ranges], 0
            self.status.configure(text="Starting ...")
        job = auto_short.AutoShortJob(
            sm.movie, ranges, opts, s, copy.deepcopy(sm.items), self.out_dir, self.log,
            lambda fr, t: self.q.put(("prog", (fr, t))), lambda d: self.q.put(("short", d)),
            min_len=min_len, max_len=max_len, first_number=first, keep_last=bool(self.keep_last.get()),
            all_ranges=all_ranges, index_base=base, prior_made=prior,
            on_resume=lambda info: self.q.put(("resume", info)), review=bool(self.review.get()))
        self.exporter = None
        self.job = job
        threading.Thread(target=self.work, args=(job,), daemon=True).start()

    def work(self, job):
        try:
            job.run()
        except Exception:
            self.log("ERROR:\n" + traceback.format_exc())
        self.q.put(("done", None))

    def stop(self):
        if self.job:
            self.status.configure(text="Stopping ...")
            self.job.stop()
        if self.exporting and self.exporter:
            self.status.configure(text="Stopping ...")
            self.exporter.stop()

    def poll(self):
        try:
            while True:
                kind, v = self.q.get_nowait()
                if kind == "log":
                    self.log_box.insert("end", v + "\n")
                    self.log_box.see("end")
                elif kind == "prog":
                    self.bar.set(max(0.0, min(1.0, v[0])))
                    self.status.configure(text=v[1])
                elif kind == "short":
                    if v.get("planned"):
                        self.add_plan_row(dict(v))
                    else:
                        self.add_short_row(v)
                elif kind == "aitest":
                    self.ai_test_lbl.configure(text=v)
                elif kind == "exported":
                    d, path = v
                    d["busy"] = False
                    if path:
                        d["exported"] = True
                        d["path"] = path
                    self.update_plan_row(d)
                elif kind == "exports_done":
                    self.exporting = False
                    for d in self.export_queue:
                        d["busy"] = False
                        self.update_plan_row(d)
                    self.export_queue = []
                    if not self.running:
                        self.stop_btn.configure(state="disabled")
                    self.update_export_all()
                    self.status.configure(text=f"{sum(1 for d in self.plans if d.get('exported'))} of "
                                               f"{len(self.plans)} short(s) exported.")
                elif kind == "resume":
                    self.resume = v
                elif kind == "done":
                    self.running = False
                    self.job = None
                    self.go_btn.configure(state="normal")
                    if not self.exporting:
                        self.stop_btn.configure(state="disabled")
                    self.set_resume(self.resume)
                    self.update_export_all()
        except queue.Empty:
            pass
        except Exception as e:
            self.status.configure(text=f"UI error: {e}")
        self.after(200, self.poll)

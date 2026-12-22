# -*- coding: utf-8 -*-
"""Konwerter filmów – konwersja z profilami jakości i automatyczne rozmywanie twarzy."""
import os, re, sys, json, math, time, shutil, subprocess, threading, zlib
import numpy as np
try:
    import cv2
except Exception:
    cv2 = None

NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def res_path(name):
    """Plik dołączony do programu (ffmpeg.exe, model twarzy) – obok programu albo w _internal."""
    for base in (getattr(sys, "_MEIPASS", None), os.path.dirname(os.path.abspath(sys.argv[0])),
                 os.path.dirname(os.path.abspath(__file__))):
        if base:
            p = os.path.join(base, name)
            if os.path.exists(p):
                return p
    return None


def tool(name):
    exe = name + (".exe" if os.name == "nt" else "")
    return res_path(exe) or shutil.which(name) or exe


def run_quiet(args, **kw):
    return subprocess.run(args, capture_output=True, creationflags=NO_WINDOW, **kw)


# ---------------------------------------------------------------- informacje o pliku
def _fps(s):
    try:
        a, b = s.split("/")
        a, b = float(a), float(b)
        return a / b if b else 0.0
    except Exception:
        return 0.0


def probe(path):
    r = run_quiet([tool("ffprobe"), "-v", "error", "-print_format", "json", "-show_format",
                   "-show_streams", path])
    data = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"
              and not s.get("disposition", {}).get("attached_pic")), None)
    a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not v:
        raise RuntimeError("W pliku nie ma obrazu wideo.")
    w, h = int(v.get("width", 0)), int(v.get("height", 0))
    rot = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = int(sd["rotation"])
    if not rot:
        try:
            rot = int(v.get("tags", {}).get("rotate", 0))
        except Exception:
            rot = 0
    if abs(rot) % 180 == 90:
        w, h = h, w
    fps = _fps(v.get("avg_frame_rate", "0/0")) or _fps(v.get("r_frame_rate", "0/0")) or 25.0
    rfps = _fps(v.get("r_frame_rate", "0/0"))
    if rfps and abs(rfps - fps) / fps < 0.02:
        fps = rfps
    dur = float(data.get("format", {}).get("duration") or v.get("duration") or 0)
    pix = v.get("pix_fmt", "")
    depth = 10 if ("10" in pix or "12" in pix) else 8
    return {
        "path": path, "width": w, "height": h, "fps": round(fps, 3), "duration": dur,
        "frames": int(round(dur * fps)), "vcodec": v.get("codec_name", "?"), "pix_fmt": pix,
        "depth": depth, "bitrate": int(data.get("format", {}).get("bit_rate") or 0),
        "acodec": a.get("codec_name") if a else None,
        "abitrate": int(a.get("bit_rate") or 0) if a else 0,
        "color": {k: v.get(k) for k in ("color_primaries", "color_transfer", "color_space", "color_range")
                  if v.get(k) and v.get(k) != "unknown"},
        "vfr": bool(rfps and abs(rfps - fps) / max(fps, 1) > 0.02),
        "size": os.path.getsize(path),
    }


def describe(info):
    d = info["duration"]
    t = f"{int(d // 3600)}:{int(d % 3600 // 60):02d}:{int(d % 60):02d}" if d >= 3600 else f"{int(d // 60)}:{int(d % 60):02d}"
    fps = info["fps"]
    fps_s = f"{fps:.2f}".rstrip("0").rstrip(".")
    return (f"{info['width']}×{info['height']}  {fps_s} kl/s  {info['vcodec'].upper()} "
            f"{info['depth']} bit  {t}  {info['size'] / 1e9:.2f} GB")


# ---------------------------------------------------------------- profile
CODECS = {"h264": "H.264 (wszędzie się odtworzy)", "h265": "H.265 / HEVC (mniejszy plik)",
          "av1": "AV1 (najmniejszy plik, wolny, nowsze urządzenia)",
          "copy": "Bez kodowania (tylko zmiana pojemnika/dźwięku)"}
ENCODERS = {"cpu": "Procesor (najlepsza jakość)", "gpu": "Karta graficzna (dużo szybciej)"}
RESOLUTIONS = {"orig": "Jak w oryginale", "3840": "4K (3840)", "2560": "2,5K (2560)",
               "1920": "Full HD (1920)", "1280": "HD (1280)", "854": "Mały (854)"}
FPS_OPTS = {"orig": "Jak w oryginale", "24": "24", "25": "25", "30": "30", "50": "50", "60": "60"}
DEPTHS = {"orig": "Jak w oryginale", "8": "8 bit (najlepsza zgodność)", "10": "10 bit (płynne przejścia kolorów)"}
CROPS = {"orig": "Bez przycinania", "16:9": "Przytnij do 16:9", "9:16": "Przytnij do 9:16 (pion)",
         "1:1": "Przytnij do kwadratu"}
AUDIO = {"orig": "Jak w oryginale", "aac320": "AAC 320 kb/s", "aac192": "AAC 192 kb/s",
         "aac128": "AAC 128 kb/s", "none": "Bez dźwięku"}
CONTAINERS = {"mp4": "MP4", "mov": "MOV", "mkv": "MKV"}
SPEEDS = {"veryfast": "Bardzo szybko", "fast": "Szybko (polecane)", "medium": "Średnio",
          "slow": "Wolno – najmniejszy plik"}

PROFILE_KEYS = ("codec", "encoder", "quality", "speed", "resolution", "fps", "depth", "crop",
                "audio", "container")

BUILTIN_PROFILES = {
    "Jak oryginał – najwyższa jakość": dict(codec="h265", encoder="cpu", quality=16, speed="fast",
                                             resolution="orig", fps="orig", depth="orig", crop="orig",
                                             audio="orig", container="mov"),
    "4K H.265 – archiwum": dict(codec="h265", encoder="cpu", quality=20, speed="fast", resolution="3840",
                                fps="orig", depth="10", crop="orig", audio="aac320", container="mp4"),
    "4K H.264 – YouTube": dict(codec="h264", encoder="cpu", quality=18, speed="fast", resolution="3840",
                               fps="orig", depth="8", crop="16:9", audio="aac320", container="mp4"),
    "Full HD – Facebook": dict(codec="h264", encoder="cpu", quality=20, speed="fast", resolution="1920",
                               fps="orig", depth="8", crop="orig", audio="aac192", container="mp4"),
    "Mały plik – telefon / WhatsApp": dict(codec="h264", encoder="cpu", quality=26, speed="fast",
                                           resolution="1280", fps="30", depth="8", crop="orig",
                                           audio="aac128", container="mp4"),
    "Najmniejszy plik – H.265 (wolno)": dict(codec="h265", encoder="cpu", quality=24, speed="slow",
                                              resolution="orig", fps="orig", depth="10", crop="orig",
                                              audio="aac128", container="mp4"),
    "Najmniejszy plik – AV1 (bardzo wolno)": dict(codec="av1", encoder="cpu", quality=24, speed="medium",
                                                  resolution="orig", fps="orig", depth="10", crop="orig",
                                                  audio="aac128", container="mp4"),
    "Archiwum – mały plik, bardzo wysoka jakość": dict(codec="h265", encoder="cpu", quality=20, speed="slow",
                                                       resolution="orig", fps="orig", depth="10", crop="orig",
                                                       audio="aac192", container="mp4"),
    "Szybko – karta graficzna (H.265)": dict(codec="h265", encoder="gpu", quality=22, speed="fast",
                                       resolution="orig", fps="orig", depth="10", crop="orig",
                                       audio="aac320", container="mp4"),
}

BG_STRENGTHS = ["Lekkie (jak tryb portretowy)", "Średnie", "Mocne – tła nie da się rozpoznać"]
BG_L = (420, 200, 90)
BLUR_DEFAULTS = dict(enabled=False, background=False, bg_strength=1, effect="blur", strength=2, accuracy=1, sensitivity=50, margin=35)
EFFECTS = {"blur": "Rozmycie", "mosaic": "Mozaika (piksele)", "black": "Czarna plama"}
STRENGTHS = ["Słabe", "Średnie", "Mocne", "Bardzo mocne"]
ACCURACY = ["Szybkie", "Dokładne (polecane)", "Maksymalne – małe, dalekie twarze"]


def profile_from_file(info):
    """Profil zgodny z oryginałem: ta sama rozdzielczość, kl/s, głębia, kodek i podobna jakość."""
    codec = "h264" if info["vcodec"] == "h264" else "h265"
    q = 16
    if info["bitrate"] and info["width"]:
        bpp = info["bitrate"] / max(1, info["width"] * info["height"] * info["fps"])
        q = 14 if bpp > 0.25 else 16 if bpp > 0.12 else 18 if bpp > 0.06 else 21
    return dict(codec=codec, encoder="cpu", quality=q, speed="fast", resolution="orig", fps="orig",
                depth="orig", crop="orig", audio="orig",
                container="mov" if info["acodec"] and info["acodec"].startswith("pcm") else "mp4")


def quality_label(q):
    q = int(q)
    if q <= 14:
        t = "prawie bez strat, duży plik"
    elif q <= 18:
        t = "bardzo wysoka"
    elif q <= 22:
        t = "wysoka"
    elif q <= 26:
        t = "dobra, mały plik"
    elif q <= 30:
        t = "średnia"
    else:
        t = "niska, bardzo mały plik"
    return f"{q} – {t}"


# ---------------------------------------------------------------- geometria wyjścia
def _even(x):
    return max(2, int(round(x / 2.0)) * 2)


def plan_geometry(info, prof):
    """Zwraca (filtr przycięcia lub '', szer., wys.) po przycięciu i skalowaniu."""
    w, h = info["width"], info["height"]
    crop = ""
    cr = prof.get("crop", "orig")
    if cr != "orig":
        a, b = {"16:9": (16, 9), "9:16": (9, 16), "1:1": (1, 1)}[cr]
        if w * b > h * a:      # za szeroki -> tniemy boki
            cw, ch = _even(h * a / b), h
        else:
            cw, ch = w, _even(w * b / a)
        if (cw, ch) != (w, h):
            crop = f"crop={cw}:{ch}"
            w, h = cw, ch
    r = prof.get("resolution", "orig")
    if r != "orig":
        long_side = int(r)
        if max(w, h) > long_side:
            s = long_side / max(w, h)
            w, h = _even(w * s), _even(h * s)
    return crop, _even(w), _even(h)


def out_fps(info, prof):
    f = prof.get("fps", "orig")
    return info["fps"] if f == "orig" else float(f)


def out_depth(info, prof):
    if prof.get("codec") == "h264":
        return 8
    d = prof.get("depth", "orig")
    return info["depth"] if d == "orig" else int(d)


# ---------------------------------------------------------------- wykrywanie twarzy (SCRFD)
class FaceDetector:
    """SCRFD-10G (InsightFace) – bardzo dokładny wykrywacz twarzy, także małych i z profilu."""

    def __init__(self, model_path=None, use_gpu=True):
        import onnxruntime as ort
        self.ort = ort
        self.path = model_path or res_path("twarze.onnx") or res_path("det_10g.onnx")
        if not self.path:
            raise RuntimeError("Brak pliku modelu twarzy (twarze.onnx).")
        avail = ort.get_available_providers()
        self.gpu = [p for p in ("DmlExecutionProvider", "CUDAExecutionProvider") if use_gpu and p in avail]
        self.sessions = {}
        self.strides = (8, 16, 32)
        self._centers = {}
        self.note = ""
        self.device = "karta graficzna" if self.gpu else "procesor"

    def _static_model(self, H, W):
        """Model z wymiarami ustawionymi na sztywno pod dany rozmiar obrazu.
        Oryginalny plik ma zapisane wymiary 640×640, przez co karta graficzna (DirectML) się myli."""
        import onnx
        from onnx import helper, numpy_helper
        m = onnx.load(self.path)
        g = m.graph
        d = g.input[0].type.tensor_type.shape.dim
        for i, v in ((0, 1), (2, H), (3, W)):
            d[i].ClearField("dim_param")
            d[i].dim_value = v
        for o in g.output:
            o.type.tensor_type.ClearField("shape")
        del g.value_info[:]
        inits = {i.name for i in g.initializer}
        need = list(dict.fromkeys(n.input[1] for n in g.node if n.op_type == "Reshape" and n.input[1] not in inits))
        if need:
            probe = onnx.ModelProto()
            probe.CopyFrom(m)
            for name in need:
                probe.graph.output.append(helper.make_tensor_value_info(name, onnx.TensorProto.INT64, None))
            so = self.ort.SessionOptions()
            so.log_severity_level = 3
            ps = self.ort.InferenceSession(probe.SerializeToString(), so, providers=["CPUExecutionProvider"])
            vals = ps.run(need, {g.input[0].name: np.zeros((1, 3, H, W), np.float32)})
            for name, v in zip(need, vals):
                g.initializer.append(numpy_helper.from_array(np.asarray(v, np.int64), name + "_staly"))
                for n in g.node:
                    if n.op_type == "Reshape" and n.input[1] == name:
                        n.input[1] = name + "_staly"
            while True:                       # usuń niepotrzebne już węzły liczące kształty
                used = {o.name for o in g.output}
                for n in g.node:
                    used.update(n.input)
                dead = [n for n in g.node if not any(o in used for o in n.output)]
                if not dead:
                    break
                for n in dead:
                    g.node.remove(n)
        return m.SerializeToString()

    def _session(self, H, W):
        key = (H, W)
        if key not in self.sessions:
            so = self.ort.SessionOptions()
            so.log_severity_level = 3
            sess = None
            if self.gpu:
                try:
                    model = self._static_model(H, W)
                    prov = [(p, {"performance_preference": "high_performance", "device_filter": "gpu"})
                            if p == "DmlExecutionProvider" else p for p in self.gpu] + ["CPUExecutionProvider"]
                    try:
                        sess = self.ort.InferenceSession(model, so, providers=prov)
                    except Exception:
                        sess = self.ort.InferenceSession(model, so, providers=self.gpu + ["CPUExecutionProvider"])
                    sess.run(None, {sess.get_inputs()[0].name: np.zeros((1, 3, H, W), np.float32)})
                except Exception as e:
                    self._gpu_failed(e)
                    sess = None
            if sess is None:
                sess = self.ort.InferenceSession(self.path, so, providers=["CPUExecutionProvider"])
            self.sessions[key] = sess
        return self.sessions[key]

    def _gpu_failed(self, e):
        self.gpu = []
        self.sessions = {}
        self.device = "procesor"
        self.note = "Karta graficzna nie zadziałała, wykrywanie idzie na procesorze: " + str(e).splitlines()[0][:200]

    def _anchor(self, h, w, stride):
        key = (h, w, stride)
        if key not in self._centers:
            yy, xx = np.mgrid[:h, :w]
            c = (np.stack([xx, yy], axis=-1).astype(np.float32) * stride).reshape(-1, 2)
            self._centers[key] = np.repeat(c, 2, axis=0)
        return self._centers[key]

    def detect(self, rgb, thresh=0.4):
        """rgb: obraz HxWx3 (wymiary podzielne przez 32). Zwraca tablicę Nx5: x1,y1,x2,y2,wynik."""
        H, W = rgb.shape[:2]
        blob = (rgb.astype(np.float32) - 127.5) / 128.0
        blob = blob.transpose(2, 0, 1)[None]
        sess = self._session(H, W)
        feed = {sess.get_inputs()[0].name: blob}
        try:
            outs = sess.run(None, feed)
        except Exception as e:
            if not self.gpu:
                raise
            self._gpu_failed(e)
            outs = self._session(H, W).run(None, feed)
        boxes, scores = [], []
        for i, s in enumerate(self.strides):
            sc = outs[i].reshape(-1)
            bb = outs[i + 3].reshape(-1, 4) * s
            ctr = self._anchor(H // s, W // s, s)
            keep = np.where(sc >= thresh)[0]
            if keep.size == 0:
                continue
            c, d = ctr[keep], bb[keep]
            boxes.append(np.stack([c[:, 0] - d[:, 0], c[:, 1] - d[:, 1],
                                   c[:, 0] + d[:, 2], c[:, 1] + d[:, 3]], axis=1))
            scores.append(sc[keep])
        if not boxes:
            return np.zeros((0, 5), np.float32)
        b = np.concatenate(boxes)
        s = np.concatenate(scores)
        return nms(np.hstack([b, s[:, None]]), 0.4)


class PersonMatter:
    """Robust Video Matting – oddziela ludzi od tła, klatka po klatce (pamięta poprzednie klatki,
    więc krawędzie nie migoczą). Zwraca maskę: 255 = człowiek, 0 = tło."""

    def __init__(self, use_gpu=True):
        import onnxruntime as ort
        self.ort = ort
        self.path = res_path("tlo.onnx") or res_path("rvm.onnx")
        if not self.path:
            raise RuntimeError("Brak pliku modelu tła (tlo.onnx).")
        avail = ort.get_available_providers()
        self.gpu = [p for p in ("DmlExecutionProvider", "CUDAExecutionProvider") if use_gpu and p in avail]
        self.sess = None
        self.device = "procesor"
        self.reset()

    def reset(self):
        self.rec = [np.zeros((1, 1, 1, 1), np.float32)] * 4

    def _make(self, cpu=False):
        so = self.ort.SessionOptions()
        so.log_severity_level = 3
        if self.gpu and not cpu:
            try:
                self.sess = self.ort.InferenceSession(self.path, so, providers=self.gpu + ["CPUExecutionProvider"])
                self.device = "karta graficzna"
                return
            except Exception:
                pass
        self.sess = self.ort.InferenceSession(self.path, so, providers=["CPUExecutionProvider"])
        self.device = "procesor"

    def alpha(self, rgb):
        if self.sess is None:
            self._make()
        h, w = rgb.shape[:2]
        src = (rgb.astype(np.float32) / 255.0).transpose(2, 0, 1)[None]
        ratio = np.array([min(1.0, 400.0 / max(w, h))], np.float32)
        feed = {"src": src, "r1i": self.rec[0], "r2i": self.rec[1], "r3i": self.rec[2], "r4i": self.rec[3],
                "downsample_ratio": ratio}
        try:
            out = self.sess.run(["pha", "r1o", "r2o", "r3o", "r4o"], feed)
        except Exception:
            if self.device == "procesor":
                raise
            self._make(cpu=True)
            self.reset()
            feed.update({"r1i": self.rec[0], "r2i": self.rec[1], "r3i": self.rec[2], "r4i": self.rec[3]})
            out = self.sess.run(["pha", "r1o", "r2o", "r3o", "r4o"], feed)
        self.rec = out[1:]
        return (np.clip(out[0][0, 0], 0, 1) * 255).astype(np.uint8)


def nms(dets, thr):
    if len(dets) == 0:
        return dets
    x1, y1, x2, y2, s = dets.T
    area = (x2 - x1) * (y2 - y1)
    order = s.argsort()[::-1]
    keep = []
    while order.size:
        i = order[0]
        keep.append(i)
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0, xx2 - xx1) * np.maximum(0, yy2 - yy1)
        iou = inter / (area[i] + area[order[1:]] - inter + 1e-6)
        order = order[1:][iou <= thr]
    return dets[keep]


def _r32(x):
    return max(32, int(round(x / 32.0)) * 32)


def detection_size(w, h, accuracy):
    """Rozmiar obrazu podawanego do wykrywania (dłuższy bok)."""
    long_side = (1280, 1920, 1920)[accuracy]
    s = min(1.0, long_side / max(w, h)) if accuracy < 2 else min(2.0, 3840 / max(w, h))
    return _r32(w * s), _r32(h * s)


def detect_frame(det, rgb, accuracy, thresh):
    """Wykrywa twarze na klatce; w trybie maksymalnym dodatkowo na 4 nakładających się kafelkach."""
    H, W = rgb.shape[:2]
    if accuracy < 2:
        return det.detect(rgb, thresh)
    # całość w połowie rozdzielczości + 2×2 kafelki w pełnej
    half = cv2.resize(rgb, (_r32(W / 2), _r32(H / 2)), interpolation=cv2.INTER_AREA)
    sx, sy = W / half.shape[1], H / half.shape[0]
    d0 = det.detect(half, thresh)
    d0[:, [0, 2]] *= sx
    d0[:, [1, 3]] *= sy
    out = [d0]
    tw, th = _r32(W * 0.56), _r32(H * 0.56)
    for x0 in (0, W - tw):
        for y0 in (0, H - th):
            tile = np.ascontiguousarray(rgb[y0:y0 + th, x0:x0 + tw])
            if tile.shape[0] != th or tile.shape[1] != tw:
                tile = cv2.copyMakeBorder(tile, 0, th - tile.shape[0], 0, tw - tile.shape[1], cv2.BORDER_CONSTANT)
            d = det.detect(tile, thresh)
            d[:, [0, 2]] += x0
            d[:, [1, 3]] += y0
            out.append(d)
    return nms(np.concatenate(out), 0.4)


# ---------------------------------------------------------------- śledzenie twarzy między klatkami
def _iou(a, b):
    xx1, yy1 = max(a[0], b[0]), max(a[1], b[1])
    xx2, yy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, xx2 - xx1) * max(0.0, yy2 - yy1)
    u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / u if u > 0 else 0.0


def build_tracks(dets, fps, thresh):
    """dets: lista (na każdą klatkę) tablic Nx5 we współrzędnych 0..1.
    Łączy wykrycia w ścieżki, uzupełnia przerwy, wydłuża początek i koniec, wygładza ruch.
    Zwraca listę (na każdą klatkę) list (cx, cy, w, h) w 0..1."""
    n = len(dets)
    max_gap = max(3, int(fps * 1.0))
    tracks, active = [], []
    for t, D in enumerate(dets):
        D = [d for d in D]
        pairs = []
        for ti, tr in enumerate(active):
            last_t, lb = tr["t"][-1], tr["b"][-1]
            if len(tr["t"]) >= 2:
                pt, pb = tr["t"][-2], tr["b"][-2]
                v = (np.array(lb) - np.array(pb)) / max(1, last_t - pt)
                pred = np.array(lb) + v * min(t - last_t, 5)
            else:
                pred = np.array(lb)
            pw, ph = pred[2] - pred[0], pred[3] - pred[1]
            sz = math.sqrt(max(pw * ph, 1e-9))
            pc = ((pred[0] + pred[2]) / 2, (pred[1] + pred[3]) / 2)
            for di, d in enumerate(D):
                iou = _iou(pred, d)
                dc = ((d[0] + d[2]) / 2, (d[1] + d[3]) / 2)
                dist = math.hypot(dc[0] - pc[0], dc[1] - pc[1]) / sz
                dsz = math.sqrt(max((d[2] - d[0]) * (d[3] - d[1]), 1e-9))
                ratio = min(dsz, sz) / max(dsz, sz)
                sim = iou + 0.6 * max(0.0, 1.0 - dist / (1.0 + 0.15 * (t - last_t))) * ratio
                if sim > 0.35:
                    pairs.append((sim, ti, di))
        pairs.sort(reverse=True)
        used_t, used_d = set(), set()
        for sim, ti, di in pairs:
            if ti in used_t or di in used_d:
                continue
            used_t.add(ti)
            used_d.add(di)
            tr = active[ti]
            tr["t"].append(t)
            tr["b"].append(list(D[di][:4]))
            tr["s"].append(float(D[di][4]))
        for di, d in enumerate(D):
            if di not in used_d:
                tr = {"t": [t], "b": [list(d[:4])], "s": [float(d[4])]}
                tracks.append(tr)
                active.append(tr)
        active = [tr for tr in active if t - tr["t"][-1] <= max_gap]

    out = [[] for _ in range(n)]
    pre, post = int(fps * 0.4) + 1, int(fps * 0.4) + 1
    win = max(1, int(fps / 8)) | 1
    for tr in tracks:
        s = np.array(tr["s"])
        if not (s.max() >= thresh + 0.15 or len(s) >= 3):
            continue                      # pojedynczy słaby błysk – nie twarz
        T = np.array(tr["t"])
        B = np.array(tr["b"], dtype=np.float64)
        cx, cy = (B[:, 0] + B[:, 2]) / 2, (B[:, 1] + B[:, 3]) / 2
        bw, bh = B[:, 2] - B[:, 0], B[:, 3] - B[:, 1]
        t0, t1 = max(0, T[0] - pre), min(n - 1, T[-1] + post)
        full = np.arange(t0, t1 + 1)
        icx, icy = np.interp(full, T, cx), np.interp(full, T, cy)
        ibw, ibh = np.interp(full, T, bw), np.interp(full, T, bh)
        # niepewność: im dalej od prawdziwego wykrycia, tym większe pole
        dist = np.min(np.abs(full[:, None] - T[None, :]), axis=1)
        grow = 1.0 + np.minimum(dist / max(1.0, fps), 1.0) * 0.5
        if len(full) >= win and win > 1:
            k = np.ones(win) / win
            pad = win // 2
            sm = lambda a: np.convolve(np.pad(a, pad, mode="edge"), k, mode="valid")
            scx, scy, sbw, sbh = sm(icx), sm(icy), sm(ibw), sm(ibh)
            # wygładzone pole musi nadal zakrywać prawdziwe położenie
            sbw = np.maximum(sbw, ibw) + 2 * np.abs(scx - icx)
            sbh = np.maximum(sbh, ibh) + 2 * np.abs(scy - icy)
        else:
            scx, scy, sbw, sbh = icx, icy, ibw, ibh
        for i, t in enumerate(full):
            out[t].append((scx[i], scy[i], sbw[i] * grow[i], sbh[i] * grow[i]))
        # twarz wychodzi z kadru (albo do niego wchodzi) – prowadź pole dalej, aż całkiem zniknie
        for end in (1, -1):
            idx = slice(-6, None) if end == 1 else slice(None, 6)
            tt, xx, yy = T[idx], cx[idx], cy[idx]
            ww, hh = bw[idx].max() * 1.3, bh[idx].max() * 1.3
            x, y = xx[-1 if end == 1 else 0], yy[-1 if end == 1 else 0]
            near = min(x - ww / 2, y - hh / 2, 1 - (x + ww / 2), 1 - (y + hh / 2)) < 0.03
            if not near or len(tt) < 2:
                continue
            span = max(1, tt[-1] - tt[0])
            vx, vy = (xx[-1] - xx[0]) / span, (yy[-1] - yy[0]) / span
            t = (t1 if end == 1 else t0) + end
            for k in range(int(fps * 2)):
                if not (0 <= t < n):
                    break
                x, y = x + vx * end, y + vy * end
                if x + ww / 2 < 0 or x - ww / 2 > 1 or y + hh / 2 < 0 or y - hh / 2 > 1:
                    break
                out[t].append((x, y, ww * 1.15, hh * 1.15))
                t += end
    return out


def draw_mask(faces, mw, mh, margin):
    """Maska (0..255) z miękkimi krawędziami: elipsa na każdą twarz razem z włosami i brodą."""
    m = np.zeros((mh, mw), np.uint8)
    if not faces:
        return m
    k = 1.0 + margin / 100.0
    for cx, cy, w, h in faces:
        ax = max(2.0, w * mw * k * 0.5 * 1.08)
        ay = max(2.0, h * mh * k * 0.5 * 1.18)
        cxp, cyp = cx * mw, (cy - 0.04 * h) * mh
        feather = max(1.0, 0.18 * min(ax, ay))
        x0, x1 = int(max(0, cxp - ax - 3 * feather)), int(min(mw, cxp + ax + 3 * feather + 1))
        y0, y1 = int(max(0, cyp - ay - 3 * feather)), int(min(mh, cyp + ay + 3 * feather + 1))
        if x1 <= x0 or y1 <= y0:
            continue
        roi = np.zeros((y1 - y0, x1 - x0), np.uint8)
        cv2.ellipse(roi, (int(round((cxp - x0) * 4)), int(round((cyp - y0) * 4))),
                    (int(round(ax * 4)), int(round(ay * 4))), 0, 0, 360, 255, -1, cv2.LINE_AA, 2)
        roi = cv2.GaussianBlur(roi, (0, 0), feather)
        roi = cv2.dilate(roi, None) if feather > 2 else roi
        np.maximum(m[y0:y1, x0:x1], roi, out=m[y0:y1, x0:x1])
    return m


def mask_size(w, h):
    s = min(1.0, 1280 / max(w, h))
    return _even(w * s), _even(h * s)


# ---------------------------------------------------------------- polecenia ffmpeg
def pre_filters(info, prof, crop, W, H, fps, for_blur):
    f = []
    if crop:
        f.append(crop)
    if (W, H) != (info["width"], info["height"]) or crop:
        f.append(f"scale={W}:{H}:flags=lanczos")
    if for_blur or prof.get("fps", "orig") != "orig" or info.get("vfr"):
        f.append(f"fps={fps:g}" if abs(fps - round(fps)) < 1e-3 else f"fps={fps:.6f}")
    if for_blur:
        f.append("setpts=PTS-STARTPTS")
    return f


# ---------------------------------------------------------------- koder na karcie graficznej
HW_VENDORS = (("nvenc", "NVIDIA"), ("amf", "AMD"), ("qsv", "Intel"))
_hw_cache = {}
_hw_lock = threading.Lock()


def hw_encoder(codec, depth):
    """Sprawdza, który koder sprzętowy działa na tym komputerze (NVIDIA, AMD albo Intel).
    Zwraca (nazwa kodera, producent) albo (None, None)."""
    key = (codec, depth)
    with _hw_lock:
        if key in _hw_cache:
            return _hw_cache[key]
        base = {"h265": "hevc", "av1": "av1"}.get(codec, "h264")
        pix = "p010le" if depth == 10 else "nv12"
        found = (None, None)
        for suf, vendor in HW_VENDORS:
            name = f"{base}_{suf}"
            args = [tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=gray:s=640x360:r=25:d=0.4", "-vf", f"format={pix}", "-c:v", name]
            if depth == 10 and codec == "h265":
                args += ["-profile:v", "main10"]
            try:
                r = run_quiet(args + ["-f", "null", "-"], timeout=30)
                if r.returncode == 0:
                    found = (name, vendor)
                    break
            except Exception:
                pass
        _hw_cache[key] = found
        return found


def gpu_name():
    """Nazwa producenta karty, której koder działa (do wyświetlenia w oknie)."""
    for c, d in (("h265", 8), ("h264", 8)):
        n, v = hw_encoder(c, d)
        if n:
            return v
    return None


def video_codec_args(prof, depth, info, log=lambda s: None):
    c, enc, q, sp = prof["codec"], prof.get("encoder", "cpu"), int(prof["quality"]), prof.get("speed", "fast")
    a = []
    if c == "copy":
        return ["-c:v", "copy"]
    hw = None
    if enc in ("gpu", "amd") and c == "h264" and max(plan_geometry(info, prof)[1:]) > 4096:
        log("Koder H.264 na karcie graficznej obsługuje najwyżej 4096 px – ten film koduje procesor "
            "(albo wybierz H.265 lub rozdzielczość 4K).")
        enc = "cpu"
    if enc in ("gpu", "amd"):
        hw, vendor = hw_encoder(c, depth)
        if hw:
            log(f"Kodowanie na karcie graficznej {vendor} ({hw})")
        else:
            log("Ta karta graficzna nie umie kodować tego formatu – koduje procesor.")
    if hw and c == "av1":
        q = q + 10                          # AV1 ma inną skalę jakości
    if hw and hw.endswith("_amf"):
        sc = 4 if c == "av1" else 1         # AMF AV1: skala 0–255
        a += ["-c:v", hw, "-quality", "quality" if sp in ("medium", "slow") else "balanced",
              "-rc", "cqp", "-qp_i", str(q * sc), "-qp_p", str(min(51 * sc, (q + 2) * sc))]
        if c == "h264":
            a += ["-qp_b", str(min(51, q + 4))]
    elif hw and hw.endswith("_nvenc"):
        a += ["-c:v", hw, "-preset", "p6" if sp in ("medium", "slow") else "p4", "-tune", "hq",
              "-rc", "vbr", "-cq", str(q), "-b:v", "0", "-spatial-aq", "1"]
    elif hw and hw.endswith("_qsv"):
        a += ["-c:v", hw, "-preset", "slower" if sp in ("medium", "slow") else "medium",
              "-global_quality", str(q)]
    elif c == "av1":
        a += ["-c:v", "libsvtav1", "-preset", {"veryfast": "10", "fast": "8", "medium": "6", "slow": "4"}.get(sp, "8"),
              "-crf", str(min(63, q + 10)), "-svtav1-params", "tune=0:film-grain=0"]
    elif c == "h265":
        a += ["-c:v", "libx265", "-preset", sp, "-crf", str(q), "-x265-params", "log-level=error"]
    else:
        a += ["-c:v", "libx264", "-preset", sp, "-crf", str(q)]
    if hw and c == "h265" and depth == 10:
        a += ["-profile:v", "main10"]
    if c == "h265" and prof.get("container") in ("mp4", "mov"):
        a += ["-tag:v", "hvc1"]
    col = info.get("color", {})
    for key, opt in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"),
                     ("color_space", "-colorspace"), ("color_range", "-color_range")):
        if col.get(key):
            a += [opt, col[key]]
    return a


def out_pix_fmt(prof, depth, info=None):
    too_big = info is not None and prof.get("codec") == "h264" and max(plan_geometry(info, prof)[1:]) > 4096
    if prof.get("encoder") in ("gpu", "amd") and prof.get("codec") != "copy" and not too_big and \
            hw_encoder(prof["codec"], depth)[0]:
        return "p010le" if depth == 10 else "nv12"
    return "yuv420p10le" if depth == 10 else "yuv420p"


def audio_filter(prof):
    f = []
    if prof.get("wind"):
        f.append("highpass=f=100,afftdn=nf=-30:nr=12")          # dudnienie wiatru i szum
    if prof.get("loud"):
        f.append("loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000")  # równa głośność
    return ",".join(f)


def audio_args(prof, info):
    a = prof.get("audio", "orig")
    if not info.get("acodec") or a == "none":
        return ["-an"]
    if a == "orig" and audio_filter(prof):
        return ["-c:a", "aac", "-b:a", "320k"]
    if a == "orig":
        if info.get("merged"):
            return ["-c:a", "aac", "-b:a", "320k"]
        ac, ct = info["acodec"], prof.get("container", "mp4")
        ok = ct in ("mkv", "mov") or ac in ("aac", "mp3", "ac3", "eac3", "alac", "opus", "flac")
        if ct == "mov" and ac in ("opus", "flac"):
            ok = False
        return ["-c:a", "copy"] if ok else ["-c:a", "aac", "-b:a", "320k"]
    return ["-c:a", "aac", "-b:a", a[3:] + "k"]


def container_args(prof):
    c = prof.get("container", "mp4")
    if c in ("mp4", "mov"):
        return ["-movflags", "+faststart+use_metadata_tags"]
    return []


BLUR_L = (170, 110, 72, 46)      # im mniej, tym mocniej rozmyte
MOSAIC_L = (110, 72, 48, 32)


def blur_branch(effect, strength, W, H, pix):
    """Filtr tworzący rozmytą (albo spikselowaną) wersję całego kadru."""
    if effect == "black":
        return "drawbox=x=0:y=0:w=iw:h=ih:color=black@1:t=fill"
    L = (MOSAIC_L if effect == "mosaic" else BLUR_L)[strength]   # szerokość kadru po zmniejszeniu
    sw = max(8, int(L))
    sh = max(8, int(round(L * H / W)))
    if effect == "mosaic":
        return f"scale={sw}:{sh}:flags=area,scale={W}:{H}:flags=neighbor"
    return f"scale={sw}:{sh}:flags=area,gblur=sigma=1.6:steps=2,scale={W}:{H}:flags=bicubic"


# ---------------------------------------------------------------- wejście: przycinanie i łączenie
def work_info(sources):
    """sources: lista (ścieżka, info, początek, koniec) – jeden film albo kilka do połączenia.
    Zwraca opis „wirtualnego” filmu wejściowego: rozmiar i kl/s pierwszego, łączny czas."""
    first = sources[0][1]
    wi = dict(first)
    segs, total = [], 0.0
    for path, inf, st, en in sources:
        st = max(0.0, float(st or 0))
        en = float(en or 0)
        if en <= st or en > inf["duration"]:
            en = inf["duration"]
        segs.append({"path": path, "info": inf, "start": st, "dur": max(0.04, en - st)})
        total += max(0.04, en - st)
    wi["sources"] = segs
    wi["duration"] = total
    wi["frames"] = int(total * wi["fps"])
    wi["merged"] = len(segs) > 1
    if wi["merged"]:
        wi["vfr"] = True
        wi["depth"] = max(sg["info"]["depth"] for sg in segs)
        wi["acodec"] = "aac" if any(sg["info"].get("acodec") for sg in segs) else None
        wi["color"] = {}
    return wi


def input_args(wi):
    a = []
    for sg in wi.get("sources") or [{"path": wi["path"], "info": wi, "start": 0, "dur": wi["duration"]}]:
        trimmed = sg["start"] > 0.001 or sg["dur"] < sg["info"]["duration"] - 0.01
        if sg["start"] > 0.001:
            a += ["-ss", f"{sg['start']:.3f}"]
        if trimmed:
            a += ["-t", f"{sg['dur']:.3f}"]
        a += ["-i", sg["path"]]
    return a


def _fps_str(f):
    return f"{f:g}" if abs(f - round(f)) < 1e-3 else f"{f:.6f}"


def source_graph(wi, want_audio, depth):
    """Dla kilku filmów: część filtra, która skleja je w jeden (wyrównując rozmiar, kl/s i dźwięk).
    Zwraca (początek filtra, etykieta obrazu, etykieta dźwięku albo None)."""
    segs = wi.get("sources") or []
    if len(segs) <= 1:
        return "", "[0:v:0]", None
    W0, H0, R = wi["width"], wi["height"], wi["fps"]
    fmt = "yuv420p10le" if depth == 10 else "yuv420p"
    parts, cat = [], ""
    for i, sg in enumerate(segs):
        parts.append(f"[{i}:v:0]scale={W0}:{H0}:force_original_aspect_ratio=decrease:flags=lanczos,"
                     f"pad={W0}:{H0}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={_fps_str(R)},format={fmt},"
                     f"setpts=PTS-STARTPTS[v{i}]")
        if want_audio:
            if sg["info"].get("acodec"):
                parts.append(f"[{i}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                             f"apad,atrim=duration={sg['dur']:.3f},asetpts=PTS-STARTPTS[a{i}]")
            else:
                parts.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={sg['dur']:.3f},"
                             f"aformat=sample_fmts=fltp[a{i}]")
            cat += f"[v{i}][a{i}]"
        else:
            cat += f"[v{i}]"
    parts.append(f"{cat}concat=n={len(segs)}:v=1:a={1 if want_audio else 0}[vc]" + ("[ac]" if want_audio else ""))
    return ";".join(parts) + ";", "[vc]", ("[ac]" if want_audio else None)


def copy_merge_problem(wi):
    """Czy filmy da się połączyć bez kodowania (szybko, bez strat)? Zwraca opis przeszkody albo ''."""
    segs = wi["sources"]
    a = segs[0]["info"]
    for sg in segs[1:]:
        b = sg["info"]
        if (b["vcodec"], b["width"], b["height"], b["pix_fmt"]) != (a["vcodec"], a["width"], a["height"], a["pix_fmt"]):
            return "filmy mają różny format obrazu (kodek, rozmiar albo głębię)"
        if abs(b["fps"] - a["fps"]) > 0.05:
            return "filmy mają różną liczbę klatek na sekundę"
        if b.get("acodec") != a.get("acodec"):
            return "filmy mają różny dźwięk"
    return ""


def _concat_list(wi, path):
    with open(path, "w", encoding="utf-8") as f:
        f.write("ffconcat version 1.0\n")
        for sg in wi["sources"]:
            f.write("file '" + os.path.abspath(sg["path"]).replace("\\", "/").replace("'", "'\\''") + "'\n")
            if sg["start"] > 0.001:
                f.write(f"inpoint {sg['start']:.3f}\n")
            if sg["start"] > 0.001 or sg["dur"] < sg["info"]["duration"] - 0.01:
                f.write(f"outpoint {sg['start'] + sg['dur']:.3f}\n")


def build_encode_cmd(info, prof, out_path, blur=None, mask_wh=None, log=lambda s: None):
    crop, W, H = plan_geometry(info, prof)
    fps = out_fps(info, prof)
    depth = out_depth(info, prof)
    segs = info.get("sources") or []
    n = max(1, len(segs))
    ff = [tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y"] + ([] if blur else ["-nostdin"])
    if prof["codec"] == "copy":
        if n > 1:
            prob = copy_merge_problem(info)
            if prob:
                raise RuntimeError("Tych filmów nie da się połączyć bez kodowania – " + prob +
                                   ".\nWybierz kodek H.264 albo H.265.")
            lst = out_path + ".lista.txt"
            _concat_list(info, lst)
            inp = ["-f", "concat", "-safe", "0", "-i", lst]
        else:
            inp = input_args(info)
        af = audio_filter(prof)
        cmd = ff + inp + ["-map", "0:v:0", "-map", "0:a?", "-c:v", "copy"] + (["-af", af] if af and info.get("acodec") else []) + \
            audio_args(prof, dict(info, merged=False)) + \
            ["-map_metadata", "0"] + container_args(prof)
        return cmd + ["-progress", "pipe:1", "-nostats", out_path], fps
    ff += input_args(info)
    want_audio = prof.get("audio") != "none" and bool(info.get("acodec"))
    prefix, vlab, alab = source_graph(info, want_audio, depth)
    af = audio_filter(prof) if want_audio else ""
    if alab and af:
        prefix += f"{alab}{af}[ad];"
        alab = "[ad]"
    amap = ["-map", alab] if alab else ["-map", "0:a?"]
    af_simple = ["-af", af] if (af and not alab) else []
    pre = pre_filters(info, prof, crop, W, H, fps, bool(blur))
    pix = out_pix_fmt(prof, depth, info)
    if blur and blur.get("background"):
        mw, mh = mask_wh
        work = "yuv444p10le" if depth == 10 else "yuv444p"
        gray = "gray10le" if depth == 10 else "gray"
        ff += ["-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{mw}x{mh * 2}", "-framerate", f"{fps:.6f}",
               "-i", "pipe:0"]
        L = BG_L[int(blur.get("bg_strength", 1))]
        bw_, bh_ = max(16, L), max(16, int(round(L * H / W)))
        mp = f"mergeplanes=map0s=0:map0p=0:map1s=0:map1p=0:map2s=0:map2p=0:format={work}"
        chain = ",".join(pre + [f"format={work}", "split=3[a][b][c]"])
        fc = (f"{prefix}{vlab}{chain};"
              f"[b]{blur_branch(blur['effect'], blur['strength'], W, H, work)}[bl];"
              f"[c]scale={bw_}:{bh_}:flags=area,gblur=sigma=2:steps=2,scale={W}:{H}:flags=bicubic[bg];"
              f"[{n}:v]split[m1][m2];"
              f"[m1]crop={mw}:{mh}:0:0,scale={W}:{H}:flags=bicubic,format={gray},{mp}[mf];"
              f"[m2]crop={mw}:{mh}:0:{mh},scale={W}:{H}:flags=bicubic,format={gray},{mp}[mb];"
              f"[a][bg][mb]maskedmerge[x];[x][bl][mf]maskedmerge,format={pix}[v]")
        cmd = ff + ["-filter_complex", fc, "-map", "[v]"] + amap
    elif blur:
        mw, mh = mask_wh
        work = "yuv444p10le" if depth == 10 else "yuv444p"
        gray = "gray10le" if depth == 10 else "gray"
        ff += ["-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{mw}x{mh}", "-framerate", f"{fps:.6f}",
               "-i", "pipe:0"]
        chain = ",".join(pre + [f"format={work}", "split[a][b]"])
        fc = (f"{prefix}{vlab}{chain};"
              f"[b]{blur_branch(blur['effect'], blur['strength'], W, H, work)}[bl];"
              f"[{n}:v]scale={W}:{H}:flags=bicubic,format={gray},"
              f"mergeplanes=map0s=0:map0p=0:map1s=0:map1p=0:map2s=0:map2p=0:format={work}[m];"
              f"[a][bl][m]maskedmerge,format={pix}[v]")
        cmd = ff + ["-filter_complex", fc, "-map", "[v]"] + amap
    elif prefix:
        fc = f"{prefix}{vlab}" + ",".join(pre + [f"format={pix}"]) + "[v]"
        cmd = ff + ["-filter_complex", fc, "-map", "[v]"] + amap
    else:
        vf = ",".join(pre + [f"format={pix}"])
        cmd = ff + ["-map", "0:v:0", "-map", "0:a?", "-vf", vf]
    cmd += video_codec_args(prof, depth, info, log) + af_simple + audio_args(prof, info)
    cmd += ["-map_metadata", "0", "-map_chapters", "-1"] + container_args(prof)
    cmd += ["-progress", "pipe:1", "-nostats", out_path]
    return cmd, fps


def build_analysis_cmd(info, prof, dw, dh):
    crop, W, H = plan_geometry(info, prof)
    fps = out_fps(info, prof)
    depth = out_depth(info, prof)
    prefix, vlab, _ = source_graph(info, False, depth)
    pre = [x for x in pre_filters(info, prof, crop, W, H, fps, True) if not x.startswith("scale=")]
    chain = ",".join(pre + [f"scale={dw}:{dh}:flags=area", "format=rgb24"])
    return [tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin"] + input_args(info) + \
        ["-filter_complex", f"{prefix}{vlab}{chain}[o]", "-map", "[o]", "-f", "rawvideo", "-pix_fmt", "rgb24",
         "pipe:1"]


def locate(wi, t):
    """Czas w gotowym filmie -> (plik, info, czas w tym pliku)."""
    segs = wi.get("sources") or [{"path": wi["path"], "info": wi, "start": 0.0, "dur": wi["duration"]}]
    for sg in segs:
        if t < sg["dur"] or sg is segs[-1]:
            return sg["path"], sg["info"], sg["start"] + min(max(0.0, t), max(0.0, sg["dur"] - 0.05))
        t -= sg["dur"]


def grab_frame(info, prof, t, max_w=1280):
    """Jedna klatka (RGB) z czasu t gotowego filmu, po przycięciu kadru – do podglądu."""
    crop, W, H = plan_geometry(info, prof)
    s = min(1.0, max_w / W)
    w, h = _even(W * s), _even(H * s)
    path, inf, lt = locate(info, t)
    f = []
    if info.get("merged") and (inf["width"], inf["height"]) != (info["width"], info["height"]):
        f.append(f"scale={info['width']}:{info['height']}:force_original_aspect_ratio=decrease,"
                 f"pad={info['width']}:{info['height']}:(ow-iw)/2:(oh-ih)/2")
    if crop:
        f.append(crop)
    vf = ",".join(f + [f"scale={w}:{h}:flags=area", "format=rgb24"])
    r = run_quiet([tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-ss", f"{lt:.3f}", "-i", path,
                   "-frames:v", "1", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
    if len(r.stdout) < w * h * 3:
        return None
    return np.frombuffer(r.stdout[:w * h * 3], np.uint8).reshape(h, w, 3).copy()


# ---------------------------------------------------------------- szacowanie rozmiaru pliku
def _audio_bytes(wi, prof):
    a = prof.get("audio", "orig")
    if a == "none" or not wi.get("acodec"):
        return 0
    if a == "orig":
        if prof.get("codec") == "copy" or not wi.get("merged"):
            args = audio_args(prof, wi)
            if "copy" in args:
                kb = sum((sg["info"].get("abitrate") or 256000) * sg["dur"] for sg in wi["sources"]) / 8
                return kb
        return 320000 / 8 * wi["duration"]
    return int(a[3:]) * 1000 / 8 * wi["duration"]


def estimate_size(wi, prof):
    """Szybkie szacowanie (bez kodowania): (rozmiar, od, do) w bajtach."""
    dur = wi["duration"]
    if prof["codec"] == "copy":
        v = sum((sg["info"]["bitrate"] or sg["info"]["size"] * 8 / max(1, sg["info"]["duration"])) * sg["dur"]
                for sg in wi["sources"]) / 8
        if prof.get("audio") not in ("orig", None):
            v = v - sum((sg["info"].get("abitrate") or 0) * sg["dur"] for sg in wi["sources"]) / 8 + _audio_bytes(wi, prof)
        return v, v * 0.97, v * 1.03
    crop, W, H = plan_geometry(wi, prof)
    fps = out_fps(wi, prof)
    q = int(prof["quality"])
    bpp = 0.11 * 2 ** ((23 - q) / 6.0) * ((1920 * 1080) / (W * H)) ** 0.3 * (30.0 / fps) ** 0.3
    if prof["codec"] == "h265":
        bpp *= 0.6
    elif prof["codec"] == "av1":
        bpp *= 0.45
    if prof.get("encoder") in ("gpu", "amd"):
        bpp *= 1.35
    else:
        bpp *= {"veryfast": 1.15, "fast": 1.0, "medium": 0.97, "slow": 0.93}.get(prof.get("speed"), 1.0)
    v = bpp * W * H * fps * dur / 8
    # nie więcej niż kilka razy oryginał (przy bardzo wysokiej jakości)
    src = sum(sg["info"]["size"] * sg["dur"] / max(0.1, sg["info"]["duration"]) for sg in wi["sources"])
    v = min(v, src * 3)
    a = _audio_bytes(wi, prof)
    return v + a, v * 0.55 + a, v * 1.7 + a


def sample_size(wi, prof, cancel=None, log=lambda s: None):
    """Dokładniejsze szacowanie: koduje 3 krótkie próbki (po 2 s) i przelicza na cały film."""
    import tempfile
    dur = wi["duration"]
    if prof["codec"] == "copy":
        return estimate_size(wi, prof)[0], 5.0
    piece = 2.0
    if dur <= 8:
        parts = [(sg["path"], sg["info"], sg["start"], sg["start"] + sg["dur"]) for sg in wi["sources"]]
        total = dur
    else:
        parts = []
        for f in (0.2, 0.5, 0.8):
            path, inf, lt = locate(wi, dur * f)
            lt = min(lt, max(0.0, inf["duration"] - piece))
            parts.append((path, inf, lt, lt + piece))
        total = piece * len(parts)
    sub = work_info(parts)
    sub["width"], sub["height"], sub["fps"] = wi["width"], wi["height"], wi["fps"]
    p2 = dict(prof, audio="none")
    out = os.path.join(tempfile.gettempdir(), f"konwerter_probka_{os.getpid()}.{prof.get('container', 'mp4')}")
    cmd, _ = build_encode_cmd(sub, p2, out, None, None, log)
    t0 = time.time()
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                         creationflags=NO_WINDOW)
    while p.poll() is None:
        if cancel is not None and cancel.is_set():
            p.kill()
            return None
        time.sleep(0.1)
    try:
        size = os.path.getsize(out)
        os.remove(out)
    except Exception:
        return None
    if p.returncode != 0 or size < 1000:
        return None
    speed = max(0.0, time.time() - t0 - 0.6) / total        # sekund pracy na sekundę filmu
    return size / total * dur + _audio_bytes(wi, prof), speed * dur


RES_STEPS = ["orig", "3840", "2560", "1920", "1280", "854"]


def fit_to_size(wi, prof, target, cancel=None, log=lambda s: None, progress=lambda f: None):
    """Dobiera jakość (a w razie potrzeby rozdzielczość), żeby plik zmieścił się w target bajtów."""
    _, W0, H0 = plan_geometry(wi, dict(prof, resolution="orig"))
    long0 = max(W0, H0)
    cur = prof.get("resolution", "orig")
    lim = long0 if cur == "orig" else int(cur)
    cands = [cur] + [r for r in RES_STEPS[1:] if int(r) < lim]
    goal = target * 0.92
    n = 0
    for ri, r in enumerate(cands):
        p = dict(prof, resolution=r)
        last = ri == len(cands) - 1
        lo, hi = 14, (45 if last else 32)
        sm = sample_size(wi, dict(p, quality=hi), cancel)
        n += 1
        progress(min(0.9, n / 8))
        if sm is None:
            return None
        if sm[0] > goal and not last:
            log(f"Przy rozdzielczości {r} nawet niska jakość nie mieści się w limicie – zmniejszam rozdzielczość.")
            continue
        if sm[0] > goal:
            return dict(p, quality=hi)
        while hi - lo > 1:
            mid = (lo + hi) // 2
            sm = sample_size(wi, dict(p, quality=mid), cancel)
            n += 1
            progress(min(0.9, n / 8))
            if sm and sm[0] <= goal:
                hi = mid
            else:
                lo = mid
        return dict(p, quality=hi)
    return dict(prof, resolution=cands[-1], quality=45)


def fmt_size(b):
    if b >= 1e9:
        return f"{b / 1e9:.2f} GB"
    return f"{b / 1e6:.0f} MB" if b >= 1e6 else f"{b / 1e3:.0f} kB"


# ---------------------------------------------------------------- ręcznie zaznaczone obszary
def _make_tracker():
    for name in ("TrackerCSRT_create", "TrackerKCF_create", "TrackerMIL_create"):
        f = getattr(cv2, name, None) or getattr(getattr(cv2, "legacy", None), name, None)
        if f:
            try:
                return f()
            except Exception:
                continue
    return None


class ObjectFollower:
    """Śledzi jedną zaznaczoną rzecz (twarz, kota, tablicę…) klatka po klatce.
    Gdy ją zgubi, szuka jej po wyglądzie w coraz większym obszarze i podejmuje śledzenie na nowo."""

    def __init__(self, frame, box, fps):
        H, W = frame.shape[:2]
        self.fps = fps
        self.box = box                                   # x, y, w, h w ułamkach
        self.lost = 0
        self.n = 0
        self._init(frame)

    def _px(self, frame, box):
        H, W = frame.shape[:2]
        x, y = int(box[0] * W), int(box[1] * H)
        w, h = max(6, int(box[2] * W)), max(6, int(box[3] * H))
        x, y = min(max(0, x), W - w), min(max(0, y), H - h)
        return x, y, w, h

    def _init(self, frame):
        f = np.ascontiguousarray(frame)
        x, y, w, h = self._px(f, self.box)
        self.trk = _make_tracker()
        if self.trk is not None:
            try:
                self.trk.init(f, (x, y, w, h))
            except Exception:
                self.trk = None
        g = cv2.cvtColor(f, cv2.COLOR_RGB2GRAY)
        self.tpl = g[y:y + h, x:x + w].copy()

    def _search(self, frame, scale):
        """Szukanie po wyglądzie (dopasowanie wzorca) wokół ostatniego położenia."""
        if self.tpl is None or self.tpl.size == 0:
            return None
        g = cv2.cvtColor(np.ascontiguousarray(frame), cv2.COLOR_RGB2GRAY)
        H, W = g.shape
        x, y, w, h = self._px(frame, self.box)
        cx, cy = x + w / 2, y + h / 2
        rw, rh = w * scale, h * scale
        x0, y0 = int(max(0, cx - rw)), int(max(0, cy - rh))
        x1, y1 = int(min(W, cx + rw)), int(min(H, cy + rh))
        best = None
        for sc in (0.8, 1.0, 1.25):
            t = cv2.resize(self.tpl, (max(6, int(self.tpl.shape[1] * sc)), max(6, int(self.tpl.shape[0] * sc))))
            reg = g[y0:y1, x0:x1]
            if reg.shape[0] <= t.shape[0] or reg.shape[1] <= t.shape[1]:
                continue
            res = cv2.matchTemplate(reg, t, cv2.TM_CCOEFF_NORMED)
            _, mv, _, ml = cv2.minMaxLoc(res)
            if best is None or mv > best[0]:
                best = (mv, (x0 + ml[0]) / W, (y0 + ml[1]) / H, t.shape[1] / W, t.shape[0] / H)
        if best and best[0] > 0.6:
            return best[1:]
        return None

    def step(self, frame, dets=()):
        """Zwraca pole (x, y, w, h) albo None, gdy rzecz zniknęła z kadru na dłużej."""
        self.n += 1
        ok = False
        if self.trk is not None:
            try:
                ok, bb = self.trk.update(np.ascontiguousarray(frame))
            except Exception:
                ok = False
            if ok:
                H, W = frame.shape[:2]
                nb = (bb[0] / W, bb[1] / H, bb[2] / W, bb[3] / H)
                # śledzenie odjechało daleko w jednej klatce – nie ufamy
                if abs(nb[0] - self.box[0]) > 0.25 or abs(nb[1] - self.box[1]) > 0.25:
                    ok = False
                else:
                    self.box = nb
        if not ok:
            self.lost += 1
            found = self._search(frame, 1.5 + min(self.lost, 30) * 0.3)
            if found is None and self.lost % 8 == 0:
                found = self._search(frame, 50)                     # cały kadr
            if found is not None:
                self.box, self.lost = found, 0
                self._init(frame)
        else:
            self.lost = 0
        # podepnij do wykrytej twarzy, jeśli się pokrywa (twarz to najpewniejsze położenie)
        bx = self.box
        best, bi = 0.3, None
        for d in dets:
            iou = _iou((bx[0], bx[1], bx[0] + bx[2], bx[1] + bx[3]), d[:4])
            if iou > best:
                best, bi = iou, d
        if bi is not None:
            self.box = (bi[0], bi[1], bi[2] - bi[0], bi[3] - bi[1])
            self.lost = 0
        if self.n % 15 == 0 and self.lost == 0:
            self._init(frame)                       # odśwież wygląd (rzecz może się obrócić)
        if self.lost > self.fps * 3:
            return None
        g = 1.0 + min(self.lost, self.fps) / max(1.0, self.fps) * 0.4   # zgubiona: większe pole
        x, y, w, h = self.box
        return (x - w * (g - 1) / 2, y - h * (g - 1) / 2, w * g, h * g)


def sub_sources(wi, t, length):
    """Kawałek gotowego filmu od t przez length sekund – jako lista źródeł do work_info."""
    out, off = [], 0.0
    end = t + length
    for sg in wi["sources"]:
        a, b = off, off + sg["dur"]
        lo, hi = max(a, t), min(b, end)
        if hi - lo > 0.05:
            out.append((sg["path"], sg["info"], sg["start"] + (lo - a), sg["start"] + (hi - a)))
        off = b
    return out


def _read_frames(cmd, dw, dh, cancel=None):
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    fr = []
    fsz = dw * dh * 3
    try:
        while True:
            if cancel is not None and cancel.is_set():
                p.kill()
                raise Cancelled()
            b = p.stdout.read(fsz)
            if not b or len(b) < fsz:
                break
            fr.append(np.frombuffer(b, np.uint8).reshape(dh, dw, 3))
    finally:
        if p.poll() is None:
            p.kill()
    return fr


def track_backward(region, wi, prof, dw, dh, fps, cancel=None, log=lambda s: None):
    """Śledzenie wstecz: od chwili zaznaczenia do początku (albo do „od”), kawałkami po 4 s."""
    out = {}
    seed = region.get("seed", region["t0"])
    stop = region["t0"]
    if seed - stop < 0.05:
        return out
    fol = None
    end = seed
    while end > stop + 0.01:
        start = max(stop, end - 4.0)
        sub = work_info(sub_sources(wi, start, end - start + (1.0 / fps if fol is None else 0)))
        sub["width"], sub["height"], sub["fps"] = wi["width"], wi["height"], wi["fps"]
        frames = _read_frames(build_analysis_cmd(sub, prof, dw, dh), dw, dh, cancel)
        if not frames:
            break
        i0 = int(round(start * fps))
        for i in range(len(frames) - 1, -1, -1):
            idx = i0 + i
            if fol is None:
                fol = ObjectFollower(frames[i], (region["x"], region["y"], region["w"], region["h"]), fps)
                out[idx] = fol.box
                continue
            b = fol.step(frames[i])
            if b is None:
                log("Śledzenie wstecz: zaznaczona rzecz zniknęła – koniec śledzenia wstecz.")
                return out
            out[idx] = b
        end = start
    return out


class ManualTracker:
    """Ręcznie zaznaczone obszary: stałe albo śledzone (do przodu w głównym przebiegu, wstecz osobno)."""

    def __init__(self, regions, fps):
        self.regions = [dict(r) for r in (regions or [])]
        self.fps = fps
        self.state = {}
        self.out = {}
        self.back = {}

    def prepare_backward(self, wi, prof, dw, dh, cancel=None, log=lambda s: None):
        for k, r in enumerate(self.regions):
            if r.get("track", True) and r.get("seed", r["t0"]) - r["t0"] > 0.05:
                log(f"Śledzenie wstecz obszaru {k + 1}…")
                self.back[k] = track_backward(r, wi, prof, dw, dh, self.fps, cancel, log)

    def step(self, t, frame, dets):
        if not self.regions:
            return
        ts = t / self.fps
        for k, r in enumerate(self.regions):
            t1 = r.get("t1") or 1e12
            seed = r.get("seed", r["t0"]) if r.get("track", True) else r["t0"]
            if ts + 1e-6 < seed or ts > t1:
                self.state.pop(k, None)
                continue
            box = (r["x"], r["y"], r["w"], r["h"])
            if r.get("track", True):
                st = self.state.get(k)
                if st is None:
                    st = self.state[k] = ObjectFollower(frame, box, self.fps)
                    box = st.box
                elif st is False:
                    continue
                else:
                    box = st.step(frame, dets)
                    if box is None:
                        self.state[k] = False
                        continue
            self.out.setdefault(k, []).append((t, box[0] + box[2] / 2, box[1] + box[3] / 2, box[2], box[3]))

    def add_to(self, tracks):
        for k, back in self.back.items():
            rows = self.out.setdefault(k, [])
            rows += [(t, b[0] + b[2] / 2, b[1] + b[3] / 2, b[2], b[3]) for t, b in back.items()]
        for k, rows in self.out.items():
            if not rows:
                continue
            a = np.array(sorted(rows), dtype=np.float64)
            if len(a) >= 5:
                kern = np.ones(5) / 5
                for c in (1, 2, 3, 4):
                    a[:, c] = np.convolve(np.pad(a[:, c], 2, mode="edge"), kern, mode="valid")
            for t, cx, cy, w, h in a:
                t = int(t)
                if 0 <= t < len(tracks):
                    tracks[t].append((cx, cy, w * 1.1, h * 1.1))


# ---------------------------------------------------------------- raport miejsc do sprawdzenia
def make_report(dets, tracks, fps, thresh):
    """Szuka miejsc, gdzie wykrywanie było niepewne: słabe wykrycia, małe twarze, twarz zgubiona na chwilę."""
    marks = []
    for t, D in enumerate(dets):
        for d in D:
            w = d[2] - d[0]
            if d[4] < thresh + 0.1:
                marks.append((t, "niepewna twarz (bokiem, zasłonięta albo nieostra)"))
            elif w < 0.022:
                marks.append((t, "bardzo mała, daleka twarz"))
    # twarz rozmyta (ze śledzenia), ale na tej klatce niewykryta przez dłuższą chwilę
    miss = 0
    for t in range(len(tracks)):
        if len(tracks[t]) > len(dets[t]):
            miss += 1
            if miss == int(fps * 0.5):
                marks.append((t, "twarz na chwilę zgubiona – pole prowadzone ze śledzenia"))
        else:
            miss = 0
    marks.sort()
    out = []
    for t, why in marks:
        ts = t / fps
        if out and ts - out[-1][0] < 2.0:
            if why not in out[-1][1]:
                out[-1] = (out[-1][0], out[-1][1] + "; " + why)
            continue
        out.append((ts, why))
    return out[:40]


def blur_any(b):
    return bool(b and (b.get("enabled") or b.get("background")))


def blur_suffix(b):
    if b.get("enabled") and b.get("background"):
        return "_bez_twarzy_i_tla"
    return "_bez_twarzy" if b.get("enabled") else "_rozmyte_tlo"


def preview_background(rgb, alpha, blur):
    """Rozmyte tło na klatce podglądu (alpha: 255 = człowiek)."""
    h, w = rgb.shape[:2]
    L = BG_L[int(blur.get("bg_strength", 1))]
    small = cv2.resize(rgb, (max(16, L), max(16, int(round(L * h / w)))), interpolation=cv2.INTER_AREA)
    bg = cv2.resize(cv2.GaussianBlur(small, (0, 0), 2.8), (w, h), interpolation=cv2.INTER_CUBIC)
    a = cv2.resize(cv2.GaussianBlur(cv2.dilate(alpha, np.ones((3, 3), np.uint8)), (0, 0), 1.2), (w, h))
    a = a.astype(np.float32)[..., None] / 255.0
    return (rgb * a + bg * (1 - a)).astype(np.uint8)


def preview_effect(rgb, faces, blur):
    """Przybliżony wygląd efektu na klatce podglądu."""
    h, w = rgb.shape[:2]
    m = draw_mask(faces, w, h, blur["margin"]).astype(np.float32)[..., None] / 255.0
    if blur["effect"] == "black":
        eff = np.zeros_like(rgb)
    else:
        L = (MOSAIC_L if blur["effect"] == "mosaic" else BLUR_L)[blur["strength"]]
        sw, sh = max(8, L), max(8, int(round(L * h / w)))
        small = cv2.resize(rgb, (sw, sh), interpolation=cv2.INTER_AREA)
        if blur["effect"] == "mosaic":
            eff = cv2.resize(small, (w, h), interpolation=cv2.INTER_NEAREST)
        else:
            small = cv2.GaussianBlur(small, (0, 0), 1.6 * 1.4)
            eff = cv2.resize(small, (w, h), interpolation=cv2.INTER_CUBIC)
    return (rgb * (1 - m) + eff * m).astype(np.uint8)


# ---------------------------------------------------------------- jedno zadanie
class Cancelled(Exception):
    pass


def _read_progress(proc, total_s, cb, phase):
    for raw in proc.stdout:
        line = raw.decode("ascii", "ignore").strip()
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                us = int(line.split("=")[1])
                if total_s > 0:
                    cb(phase, min(1.0, us / 1e6 / total_s))
            except ValueError:
                pass


def unique_path(p):
    if not os.path.exists(p):
        return p
    base, ext = os.path.splitext(p)
    i = 2
    while os.path.exists(f"{base} ({i}){ext}"):
        i += 1
    return f"{base} ({i}){ext}"


def convert(info, prof, out_path, blur=None, progress=lambda ph, f: None, cancel=threading.Event(),
            detector=None, log=lambda s: None, report=None):
    """Konwertuje plik. Przy rozmywaniu: 1) analiza i śledzenie twarzy, 2) kodowanie z maską."""
    tmp = out_path + ".czesciowy" + os.path.splitext(out_path)[1]
    procs = []

    def check():
        if cancel.is_set():
            for p in procs:
                try:
                    p.kill()
                except Exception:
                    pass
            raise Cancelled()

    try:
        blur = blur if blur and (blur.get("enabled") or blur.get("background")) and prof["codec"] != "copy" else None
        faces_on = bool(blur and blur.get("enabled"))
        bg_on = bool(blur and blur.get("background"))
        tracks = None
        bgstore = None
        if blur:
            # ---- przebieg 1: wykrywanie twarzy na każdej klatce
            crop, W, H = plan_geometry(info, prof)
            fps = out_fps(info, prof)
            dw, dh = detection_size(W, H, blur["accuracy"])
            thresh = 0.62 - blur["sensitivity"] / 100 * 0.4         # czułość 0..100 -> próg 0.62..0.22
            det = (detector or FaceDetector()) if faces_on else None
            if det:
                log(f"Wykrywanie twarzy: {det.device}, obraz {dw}×{dh}")
                if det.note:
                    log(det.note)
            matter = None
            if bg_on:
                import tempfile
                matter = PersonMatter()
                matter.reset()
                aw = min(640, dw)
                ah = max(16, int(round(aw * dh / dw / 2)) * 2)
                bgstore = {"f": tempfile.TemporaryFile(), "idx": [], "w": aw, "h": ah}
            cmd = build_analysis_cmd(info, prof, dw, dh)
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 creationflags=NO_WINDOW, bufsize=dw * dh * 3)
            procs.append(p)
            fsz = dw * dh * 3
            manual = ManualTracker(blur.get("manual"), fps)
            if manual.regions:
                log(f"Ręcznie zaznaczonych obszarów: {len(manual.regions)}")
                progress("analiza", 0.0)
                manual.prepare_backward(info, prof, dw, dh, cancel, log)
            expected = max(1, int(info["duration"] * fps))
            dets = []
            while True:
                check()
                buf = p.stdout.read(fsz)
                if not buf or len(buf) < fsz:
                    break
                fr = np.frombuffer(buf, np.uint8).reshape(dh, dw, 3)
                if matter is not None:
                    al = matter.alpha(cv2.resize(fr, (bgstore["w"], bgstore["h"]), interpolation=cv2.INTER_AREA))
                    z = zlib.compress(al.tobytes(), 1)
                    bgstore["idx"].append((bgstore["f"].tell(), len(z)))
                    bgstore["f"].write(z)
                    if len(dets) == 0:
                        log(f"Oddzielanie ludzi od tła: {matter.device}")
                d = detect_frame(det, fr, blur["accuracy"], thresh) if det else np.zeros((0, 5), np.float32)
                if len(d):
                    d = d.copy()
                    d[:, [0, 2]] /= dw
                    d[:, [1, 3]] /= dh
                manual.step(len(dets), fr, d)
                dets.append(d)
                if len(dets) % 5 == 0:
                    progress("analiza", min(1.0, len(dets) / expected))
            p.wait()
            if not dets:
                err = p.stderr.read().decode("utf-8", "replace")[-600:]
                raise RuntimeError("Nie udało się odczytać klatek filmu.\n" + err)
            n_faces = sum(len(d) for d in dets)
            log(f"Klatek: {len(dets)}, wykryć twarzy: {n_faces}")
            tracks = build_tracks(dets, fps, thresh) if faces_on else [[] for _ in dets]
            if report is not None and faces_on:
                report[:] = make_report(dets, tracks, fps, thresh)
            manual.add_to(tracks)
            progress("analiza", 1.0)

        # ---- przebieg 2: kodowanie (gdy karta graficzna odmówi – drugi raz na procesorze)
        attempts = [prof]
        if prof.get("encoder") in ("gpu", "amd") and prof["codec"] != "copy":
            attempts.append(dict(prof, encoder="cpu"))
        for attempt, prof in enumerate(attempts):
            mw, mh = (0, 0)
            if blur:
                _, W, H = plan_geometry(info, prof)
                mw, mh = mask_size(W, H)
            cmd, fps = build_encode_cmd(info, prof, tmp, blur, (mw, mh), log)
            log("ffmpeg " + " ".join(cmd[1:]))
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE if blur else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
            procs.append(p)
            err_lines = []
            threading.Thread(target=lambda: err_lines.extend(p.stderr.readlines()), daemon=True).start()
            if blur:
                threading.Thread(target=lambda: [None for _ in p.stdout], daemon=True).start()
                total = len(tracks)
                try:
                    for i, faces in enumerate(tracks):
                        check()
                        p.stdin.write(draw_mask(faces, mw, mh, blur["margin"]).tobytes())
                        if bgstore is not None:
                            off, ln = bgstore["idx"][min(i, len(bgstore["idx"]) - 1)]
                            bgstore["f"].seek(off)
                            al = np.frombuffer(zlib.decompress(bgstore["f"].read(ln)), np.uint8).reshape(
                                bgstore["h"], bgstore["w"])
                            # tło = odwrotność ludzi; lekko poszerzona sylwetka, żeby krawędź tła nie wchodziła na osobę
                            al = cv2.dilate(al, np.ones((3, 3), np.uint8))
                            al = cv2.GaussianBlur(al, (0, 0), 1.2)
                            p.stdin.write((255 - cv2.resize(al, (mw, mh), interpolation=cv2.INTER_LINEAR)).tobytes())
                        if i % 5 == 0:
                            progress("kodowanie", i / total)
                except (BrokenPipeError, OSError):
                    pass
                try:
                    p.stdin.close()
                except Exception:
                    pass
            else:
                t = threading.Thread(target=_read_progress, args=(p, info["duration"], progress, "kodowanie"),
                                     daemon=True)
                t.start()
            while p.poll() is None:
                check()
                time.sleep(0.2)
            if p.returncode != 0:
                check()
                msg = b"".join(err_lines).decode("utf-8", "replace").strip().splitlines()[-6:]
                if attempt + 1 < len(attempts):
                    log("Karta graficzna nie dała rady zakodować tego filmu (" + (msg[-1] if msg else "") +
                        ") – koduje procesor.")
                    procs.remove(p)
                    if os.path.exists(tmp):
                        os.remove(tmp)
                    continue
                raise RuntimeError("ffmpeg zgłosił błąd:\n" + "\n".join(msg))
            break

        progress("kodowanie", 1.0)
        os.replace(tmp, out_path)
        if prof.get("_keep_date"):
            try:
                st = os.stat((info.get("sources") or [{"path": info["path"]}])[0]["path"])
                os.utime(out_path, (st.st_atime, st.st_mtime))     # data pliku jak w oryginale
            except Exception:
                pass
        return out_path
    finally:
        for p in procs:
            if p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass
        if bgstore is not None:
            try:
                bgstore["f"].close()
            except Exception:
                pass
        for f in (tmp, tmp + ".lista.txt"):
            if os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass

# ================================================================ OKNO PROGRAMU
import datetime
from PySide6.QtCore import Qt, QObject, Signal, QThread, QTimer, QSize, QPoint
from PySide6.QtGui import QImage, QPixmap, QPainter, QColor, QIcon, QPen, QFont, QAction, QPolygon
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QSplitter, QVBoxLayout, QHBoxLayout,
                               QGridLayout, QLabel, QComboBox, QCheckBox, QPushButton, QFileDialog,
                               QDialog, QTableWidget, QTableWidgetItem, QHeaderView, QMessageBox,
                               QInputDialog, QProgressBar, QMenu, QSlider, QGroupBox, QRadioButton,
                               QLineEdit, QProgressDialog, QAbstractItemView, QScrollArea, QFrame,
                               QPlainTextEdit, QToolButton)

APP_NAME = "Konwerter filmów"
VERSION = "1.10"
GITHUB_REPO = "bari12pl/KonwerterFilmow"
CFG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "KonwerterFilmow")
CFG_FILE = os.path.join(CFG_DIR, "ustawienia.json")
VID_EXT = {".mp4", ".mov", ".avi", ".mts", ".m2ts", ".m4v", ".3gp", ".mkv", ".wmv", ".mpg", ".mpeg",
           ".webm", ".mxf"}


def app_version():
    f = res_path("wersja.txt")
    if f:
        try:
            return open(f, encoding="utf-8").read().strip() or VERSION
        except Exception:
            pass
    return VERSION


def load_cfg():
    try:
        with open(CFG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cfg(cfg):
    os.makedirs(CFG_DIR, exist_ok=True)
    tmp = CFG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CFG_FILE)


def keep_awake(on):
    """Nie pozwala Windowsowi uśpić komputera w trakcie konwersji (ekran może zgasnąć)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
    except Exception:
        pass


def fmt_time(s):
    s = int(max(0, s))
    if s >= 3600:
        return f"{s // 3600} h {s % 3600 // 60:02d} min"
    if s >= 60:
        return f"{s // 60} min {s % 60:02d} s"
    return f"{s} s"


# ---------------------------------------------------------------- dźwięk po zakończeniu
SOUNDS = {"kropla": "Kropla", "dwa": "Dwa tony", "akord": "Akord"}


def make_chime(path, style="dwa", ok=True):
    """Łagodne dźwięki: czyste, niskie tony z miękkim początkiem i krótkim pogłosem."""
    import wave
    sr = 44100
    if ok:
        spec = {"kropla": ([(659.3, 0, 1.0)], 1.4, 0.012, 0.35, 0.16),
                "dwa": ([(587.3, 0, 0.9), (880.0, 0.16, 0.8)], 1.6, 0.015, 0.38, 0.15),
                "akord": ([(523.3, 0, 0.7), (659.3, 0.03, 0.6), (784.0, 0.06, 0.55)], 2.0, 0.09, 0.55, 0.13)}[style]
    else:   # błąd – ten sam styl, tony w dół
        spec = {"kropla": ([(440.0, 0, 1.0)], 1.4, 0.012, 0.35, 0.15),
                "dwa": ([(659.3, 0, 0.9), (493.9, 0.18, 0.8)], 1.6, 0.015, 0.38, 0.14),
                "akord": ([(440.0, 0, 0.7), (523.3, 0.03, 0.6), (659.3, 0.06, 0.55)], 2.0, 0.09, 0.55, 0.12)}[style]
    notes, length, attack, decay, vol = spec
    n = int(sr * length)
    t = np.arange(n) / sr
    out = np.zeros(n)
    for f, st, amp in notes:
        x = (t - st).clip(0)
        env = np.where(t >= st, (1 - np.exp(-x / attack)) * np.exp(-x / decay), 0)
        out += np.where(t >= st, np.sin(2 * np.pi * f * x) * env * amp, 0)
    for d, g in ((0.06, 0.18), (0.097, 0.12), (0.151, 0.08), (0.23, 0.05)):
        k = int(sr * d)
        out[k:] += out[:-k] * g
    out = out / np.abs(out).max() * vol
    fl = int(sr * 0.3)
    out[-fl:] *= np.linspace(1, 0, fl)
    data = (out * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(np.stack([data, data], axis=1).tobytes())


def play_chime(style="dwa", ok=True):
    if style not in SOUNDS:
        return
    try:
        os.makedirs(CFG_DIR, exist_ok=True)
        path = os.path.join(CFG_DIR, f"dzwiek_{style}_{'ok' if ok else 'blad'}_v2.wav")
        if not os.path.exists(path):
            make_chime(path, style, ok)
        if os.name == "nt":
            import winsound
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
    except Exception:
        pass


# ---------------------------------------------------------------- aktualizacje (jak w Przeglądarce zdjęć)
def version_tuple(v):
    try:
        return tuple(int(x) for x in str(v).strip().lstrip("vV").split("."))
    except Exception:
        return ()


class UpdateChecker(QObject):
    found = Signal(dict)
    none = Signal(str)

    def check(self, manual=False):
        def work():
            import urllib.request
            try:
                req = urllib.request.Request(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                                             headers={"User-Agent": "KonwerterFilmow",
                                                      "Accept": "application/vnd.github+json"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    data = json.loads(r.read().decode("utf-8"))
                remote = version_tuple(data.get("tag_name", ""))
                local = version_tuple(app_version())
                asset = next((a for a in data.get("assets", []) if a.get("name", "").endswith("Instalator.exe")), None)
                if asset and local and remote > local:
                    self.found.emit({"name": data.get("name", ""), "url": asset["browser_download_url"],
                                     "size": asset.get("size", 0)})
                elif manual:
                    self.none.emit("Masz najnowszą wersję.")
            except Exception as e:
                if manual:
                    msg = str(e)
                    if "404" in msg:
                        msg = ("Nie widać wydań na GitHubie. Repozytorium KonwerterFilmow musi być publiczne "
                               "(Settings → Change visibility → Public).")
                    self.none.emit("Nie udało się sprawdzić aktualizacji:\n" + msg)
        threading.Thread(target=work, daemon=True).start()


def download_and_install(parent, info):
    import urllib.request, tempfile
    dest = os.path.join(tempfile.gettempdir(), "Konwerter_Filmow_Instalator.exe")
    dlg = QProgressDialog("Pobieranie nowej wersji…", "Anuluj", 0, 100, parent)
    dlg.setWindowModality(Qt.WindowModal)
    dlg.setMinimumDuration(0)
    try:
        req = urllib.request.Request(info["url"], headers={"User-Agent": "KonwerterFilmow"})
        with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
            total = int(r.headers.get("Content-Length") or info.get("size") or 0)
            got = 0
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if total:
                    dlg.setValue(int(got * 100 / total))
                QApplication.processEvents()
                if dlg.wasCanceled():
                    return
    except Exception as e:
        dlg.close()
        QMessageBox.warning(parent, APP_NAME, f"Nie udało się pobrać aktualizacji:\n{e}")
        return
    dlg.close()
    try:
        subprocess.Popen([dest, "/SILENT", "/CLOSEAPPLICATIONS", "/NORESTART"], close_fds=True)
    except Exception as e:
        QMessageBox.warning(parent, APP_NAME, f"Nie udało się uruchomić instalatora:\n{e}")
        return
    QApplication.quit()


# ---------------------------------------------------------------- zadania w kolejce
def tfmt(t):
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:04.1f}" if t >= 3600 else f"{int(t // 60)}:{t % 60:04.1f}"


class Job:
    def __init__(self, path, info, prof_name, prof, blur):
        self.path, self.info = path, info
        self.prof_name, self.prof = prof_name, dict(prof)
        self.blur = dict(blur)
        self.blur["manual"] = []
        self.start, self.end = 0.0, 0.0     # przycięcie (0 = bez)
        self.parts = None                   # przy łączeniu: lista (ścieżka, info, początek, koniec)
        self.merge_name = ""
        self.report = []
        self.state = "czeka"       # czeka / pracuje / gotowe / błąd / przerwane
        self.status = "Czeka"
        self.out = ""
        self.error = ""

    def work(self):
        return work_info(self.parts or [(self.path, self.info, self.start, self.end)])

    def trimmed(self):
        return self.start > 0.001 or (self.end and self.end < self.info["duration"] - 0.01)

    def title(self):
        if self.parts:
            return f"🔗 {self.merge_name} ({len(self.parts)} filmy)"
        return ("✂ " if self.trimmed() else "") + os.path.basename(self.path)

    def details(self):
        if self.parts:
            d = self.work()["duration"]
            return f"Połączone: {len(self.parts)} filmy, razem {tfmt(d)}"
        t = describe(self.info)
        if self.trimmed():
            t += f"  ✂ {tfmt(self.start)}–{tfmt(self.end or self.info['duration'])}"
        return t


class Worker(QThread):
    job_progress = Signal(int, str, float, str)   # wiersz, faza, ułamek, tekst
    job_done = Signal(int, bool, str)
    log = Signal(str)

    def __init__(self, jobs, rows, out_cfg, detector_holder):
        super().__init__()
        self.jobs, self.rows, self.out_cfg = jobs, rows, out_cfg
        self.cancel = threading.Event()
        self.holder = detector_holder

    def out_path(self, job):
        src = job.path
        ext = "." + job.prof.get("container", "mp4")
        name = os.path.splitext(os.path.basename(src))[0]
        if job.parts:
            return unique_path(os.path.join(self.out_cfg.get("folder") if self.out_cfg.get("mode") == "folder"
                                            and self.out_cfg.get("folder") else os.path.dirname(src),
                                            job.merge_name + (blur_suffix(job.blur) if blur_any(job.blur)
                                                              and job.prof["codec"] != "copy" else "") + ext))
        suffix = self.out_cfg.get("suffix", "_nowy")
        if blur_any(job.blur) and job.prof["codec"] != "copy":
            suffix = blur_suffix(job.blur)
        folder = os.path.dirname(src) if self.out_cfg.get("mode", "obok") == "obok" else self.out_cfg.get("folder")
        folder = folder or os.path.dirname(src)
        os.makedirs(folder, exist_ok=True)
        return unique_path(os.path.join(folder, name + suffix + ext))

    def run(self):
        keep_awake(True)
        try:
            for row in self.rows:
                if self.cancel.is_set():
                    break
                job = self.jobs[row]
                t0 = {"t": time.time(), "phase": None}

                def prog(phase, f, row=row, t0=t0, job=job):
                    if t0["phase"] != phase:
                        t0["phase"], t0["t"] = phase, time.time()
                    el = time.time() - t0["t"]
                    name = ("Szukanie twarzy" if job.blur.get("enabled") else "Oddzielanie ludzi od tła") \
                        if phase == "analiza" else "Kodowanie"
                    txt = f"{name} {f * 100:.0f}%"
                    if 0.02 < f < 1 and el > 5:
                        txt += f" – zostało ok. {fmt_time(el / f * (1 - f))}"
                    if blur_any(job.blur) and job.prof["codec"] != "copy":
                        total = 0.5 * f if phase == "analiza" else 0.5 + 0.5 * f
                    else:
                        total = f
                    self.job_progress.emit(row, phase, total, txt)

                try:
                    if job.prof.get("codec") == "av1" and job.prof.get("container") == "mov":
                        job.prof["container"] = "mp4"          # AV1 nie pasuje do MOV
                    out = self.out_path(job)
                    det = None
                    if job.blur.get("enabled") and job.prof["codec"] != "copy":
                        self.job_progress.emit(row, "analiza", 0.0, "Wczytywanie wykrywacza twarzy…")
                        det = self.holder.get()
                    wi = job.work()
                    prof = dict(job.prof, _keep_date=self.out_cfg.get("keep_date", False))
                    limit = int(prof.get("limit_mb") or 0) * 1_000_000
                    if limit and prof["codec"] != "copy":
                        self.job_progress.emit(row, "analiza", 0.0, f"Dobieram jakość, żeby zmieścić się w {limit // 1_000_000} MB…")
                        fp = fit_to_size(wi, prof, limit, self.cancel, self.log.emit,
                                         lambda f: self.job_progress.emit(row, "analiza", 0.0,
                                                                          f"Dobieram jakość pod limit {f * 100:.0f}%…"))
                        if self.cancel.is_set():
                            raise Cancelled()
                        if fp:
                            prof = fp
                            self.log.emit(f"Limit {limit // 1_000_000} MB: jakość {prof['quality']}, "
                                          f"rozdzielczość {RESOLUTIONS.get(prof['resolution'], prof['resolution'])}")
                    rep = []
                    convert(wi, prof, out, job.blur, prog, self.cancel, det, self.log.emit, rep)
                    if limit and prof["codec"] != "copy" and os.path.getsize(out) > limit:
                        self.log.emit(f"Plik wyszedł {fmt_size(os.path.getsize(out))} – więcej niż limit, robię jeszcze raz z niższą jakością.")
                        os.remove(out)
                        prof = dict(prof, quality=min(51, int(prof["quality"]) + 3))
                        rep = []
                        convert(wi, prof, out, job.blur, prog, self.cancel, det, self.log.emit, rep)
                    job.report = rep
                    job.out = out
                    self.job_done.emit(row, True, out)
                except Cancelled:
                    self.job_done.emit(row, False, "Przerwano")
                    break
                except Exception as e:
                    self.job_done.emit(row, False, str(e))
        finally:
            keep_awake(False)


class DetectorHolder:
    def __init__(self):
        self.det = None
        self.lock = threading.Lock()

    def get(self):
        with self.lock:
            if self.det is None:
                self.det = FaceDetector()
            return self.det

    def matter(self):
        with self.lock:
            if getattr(self, "_m", None) is None:
                self._m = PersonMatter()
            return self._m


# ---------------------------------------------------------------- podgląd rozmywania
def to_pixmap(rgb):
    h, w = rgb.shape[:2]
    img = QImage(rgb.data, w, h, 3 * w, QImage.Format_RGB888).copy()
    return QPixmap.fromImage(img)


class ImageView(QLabel):
    """Obraz klatki, na którym można zaznaczyć prostokąt myszką."""
    drawn = Signal(float, float, float, float)        # x, y, w, h w ułamkach obrazu

    def __init__(self):
        super().__init__(alignment=Qt.AlignCenter)
        self.setMinimumSize(640, 360)
        self.setStyleSheet("background:#111;")
        self.setMouseTracking(True)
        self.base = None
        self.p0 = self.p1 = None
        self.draw_enabled = True

    def set_image(self, pm):
        self.base = pm
        self._update()

    def _rect(self):
        if not self.base:
            return None
        sc = self.base.scaled(self.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        x0 = (self.width() - sc.width()) // 2
        y0 = (self.height() - sc.height()) // 2
        return x0, y0, sc.width(), sc.height(), sc

    def _update(self):
        r = self._rect()
        if not r:
            return
        x0, y0, w, h, sc = r
        if self.p0 and self.p1:
            sc = QPixmap(sc)
            p = QPainter(sc)
            p.setPen(QPen(QColor("#ffcc33"), 2, Qt.DashLine))
            p.drawRect(min(self.p0[0], self.p1[0]) - x0, min(self.p0[1], self.p1[1]) - y0,
                       abs(self.p1[0] - self.p0[0]), abs(self.p1[1] - self.p0[1]))
            p.end()
        self.setPixmap(sc)

    def mousePressEvent(self, e):
        if self.draw_enabled and e.button() == Qt.LeftButton and self.base:
            self.p0 = self.p1 = (e.position().x(), e.position().y())

    def mouseMoveEvent(self, e):
        if self.p0:
            self.p1 = (e.position().x(), e.position().y())
            self._update()

    def mouseReleaseEvent(self, e):
        if not self.p0:
            return
        x0, y0, w, h, _ = self._rect()
        ax, ay = sorted((self.p0[0], self.p1[0])), sorted((self.p0[1], self.p1[1]))
        self.p0 = self.p1 = None
        self._update()
        if ax[1] - ax[0] < 6 or ay[1] - ay[0] < 6:
            return
        fx = lambda v: min(1.0, max(0.0, (v - x0) / w))
        fy = lambda v: min(1.0, max(0.0, (v - y0) / h))
        self.drawn.emit(fx(ax[0]), fy(ay[0]), fx(ax[1]) - fx(ax[0]), fy(ay[1]) - fy(ay[0]))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._update()


class RegionDialog(QDialog):
    def __init__(self, parent, t, dur):
        super().__init__(parent)
        self.setWindowTitle("Ręczne rozmycie")
        g = QGridLayout(self)
        from PySide6.QtWidgets import QDoubleSpinBox
        self.t0 = QDoubleSpinBox()
        self.t1 = QDoubleSpinBox()
        for w in (self.t0, self.t1):
            w.setRange(0, dur)
            w.setDecimals(1)
            w.setSuffix(" s")
        self.t0.setValue(0.0)
        self.t1.setValue(dur)
        self.track = QCheckBox("Śledź ruch – w przód i wstecz od tej klatki")
        self.track.setChecked(True)
        g.addWidget(QLabel("Rozmywaj od:"), 0, 0)
        g.addWidget(self.t0, 0, 1)
        g.addWidget(QLabel("do:"), 1, 0)
        g.addWidget(self.t1, 1, 1)
        g.addWidget(self.track, 2, 0, 1, 2)
        hint = QLabel(f"Zaznaczono w chwili {tfmt(t)}. Program poprowadzi pole za tą rzeczą do przodu i wstecz,\n"
                      "a gdy ją zgubi (np. kot schowa się za meblem), spróbuje ją odnaleźć.\n"
                      "Bez śledzenia rozmyte będzie zawsze to samo miejsce kadru w podanym czasie.")
        hint.setStyleSheet("color:#9aa4ae;")
        g.addWidget(hint, 3, 0, 1, 2)
        b = QHBoxLayout()
        ok, no = QPushButton("Dodaj"), QPushButton("Anuluj")
        ok.clicked.connect(self.accept)
        no.clicked.connect(self.reject)
        b.addStretch(1)
        b.addWidget(ok)
        b.addWidget(no)
        g.addLayout(b, 4, 0, 1, 2)


class PreviewDialog(QDialog):
    clip_done = Signal(str, str)

    def __init__(self, parent, job, holder, start=None):
        super().__init__(parent)
        self.job, self.holder = job, holder
        self.wi = job.work()
        self.clip_done.connect(self.on_clip)
        self.setWindowTitle("Podgląd rozmywania – " + job.title())
        self.resize(1200, 800)
        root = QHBoxLayout(self)
        lay = QVBoxLayout()
        root.addLayout(lay, 1)
        self.pic = ImageView()
        self.pic.drawn.connect(self.add_region)
        lay.addWidget(self.pic, 1)
        row = QHBoxLayout()
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, max(1, int(self.wi["duration"] * 10)))
        self.slider.setValue(int(start * 10) if start is not None else self.slider.maximum() // 3)
        self.tlabel = QLabel()
        self.boxes = QCheckBox("Pokaż ramki")
        self.b_clip = QPushButton("▶ Sprawdź 10 s w ruchu")
        self.b_clip.setToolTip("Przerabia 10 sekund od tego miejsca z prawdziwym śledzeniem twarzy i od razu je odtwarza")
        self.b_clip.clicked.connect(self.make_clip)
        row.addWidget(self.slider, 1)
        row.addWidget(self.tlabel)
        row.addWidget(self.boxes)
        row.addWidget(self.b_clip)
        lay.addLayout(row)
        self.info = QLabel()
        self.info.setWordWrap(True)
        self.info.setStyleSheet("color:#9aa4ae;")
        lay.addWidget(self.info)

        side = QVBoxLayout()
        root.addLayout(side)
        t = QLabel("<b>Twarz nie została rozmyta?</b><br>Zaznacz ją myszką na obrazie "
                   "(przeciągnij prostokąt). Program będzie ją śledził przez film.")
        t.setWordWrap(True)
        t.setFixedWidth(250)
        side.addWidget(t)
        side.addWidget(QLabel("Ręcznie zaznaczone:"))
        from PySide6.QtWidgets import QListWidget
        self.lst = QListWidget()
        self.lst.setFixedWidth(250)
        self.lst.itemDoubleClicked.connect(self.goto_region)
        side.addWidget(self.lst, 1)
        b = QPushButton("Usuń zaznaczone")
        b.clicked.connect(self.del_region)
        side.addWidget(b)
        close = QPushButton("Gotowe")
        close.clicked.connect(self.accept)
        side.addWidget(close)

        self.timer = QTimer(self, singleShot=True, interval=250)
        self.timer.timeout.connect(self.render)
        self.slider.valueChanged.connect(lambda _: self.timer.start())
        self.boxes.toggled.connect(lambda _: self.render())
        self.fill_list()
        QTimer.singleShot(100, self.render)

    def regions(self):
        return self.job.blur.setdefault("manual", [])

    def make_clip(self):
        import tempfile
        t = self.slider.value() / 10
        L = min(10.0, max(1.0, self.wi["duration"] - t))
        sub = work_info(sub_sources(self.wi, t, L))
        sub["width"], sub["height"], sub["fps"] = self.wi["width"], self.wi["height"], self.wi["fps"]
        prof = dict(self.job.prof, speed="veryfast", audio="aac128", container="mp4", limit_mb=0)
        if prof["codec"] == "copy":
            prof["codec"] = "h264"
        if prof.get("resolution", "orig") in ("orig", "3840", "2560"):
            prof["resolution"] = "1920"
        blur = dict(self.job.blur, enabled=True)
        man = []
        for r in self.regions():
            r2 = dict(r)
            for k in ("t0", "seed"):
                if k in r2:
                    r2[k] = max(0.0, r2[k] - t)
            if r2.get("t1"):
                r2["t1"] = r2["t1"] - t
                if r2["t1"] <= 0:
                    continue
            if r.get("t0", 0) > t + L:
                continue
            man.append(r2)
        blur["manual"] = man
        out = os.path.join(tempfile.gettempdir(), f"Konwerter_proba_{int(time.time())}.mp4")
        self.clip_cancel = threading.Event()
        self.pd = QProgressDialog("Przerabiam 10 sekund z rozmywaniem…", "Anuluj", 0, 100, self)
        self.pd.setWindowModality(Qt.WindowModal)
        self.pd.setMinimumDuration(0)
        self.pd.canceled.connect(self.clip_cancel.set)
        self.pd.show()
        self.clip_prog = 0

        def prog(ph, f):
            self.clip_prog = int((0.5 * f if ph == "analiza" else 0.5 + 0.5 * f) * 100)

        def work():
            try:
                convert(sub, prof, out, blur, prog, self.clip_cancel, self.holder.get())
                self.clip_done.emit(out, "")
            except Cancelled:
                self.clip_done.emit("", "")
            except Exception as e:
                self.clip_done.emit("", str(e))
        self.clip_timer = QTimer(self, interval=300)
        self.clip_timer.timeout.connect(lambda: self.pd.setValue(min(99, self.clip_prog)))
        self.clip_timer.start()
        threading.Thread(target=work, daemon=True).start()

    def on_clip(self, path, err):
        self.clip_timer.stop()
        self.pd.close()
        if err:
            QMessageBox.warning(self, APP_NAME, "Nie udało się zrobić próbki:\n" + err)
        elif path:
            if os.name == "nt":
                os.startfile(path)
            else:
                QMessageBox.information(self, APP_NAME, "Próbka zapisana:\n" + path)

    def fill_list(self):
        self.lst.clear()
        for r in self.regions():
            end = tfmt(r["t1"]) if r.get("t1") else "koniec"
            self.lst.addItem(f"{tfmt(r['t0'])} – {end}   " + (f"śledzony (zaznaczony w {tfmt(r.get('seed', r['t0']))})"
                                                               if r.get("track", True) else "stały"))

    def add_region(self, x, y, w, h):
        t = self.slider.value() / 10
        d = RegionDialog(self, t, self.wi["duration"])
        if d.exec() != QDialog.Accepted:
            return
        t1 = d.t1.value()
        t0 = min(d.t0.value(), t)
        self.regions().append(dict(t0=t0, seed=t, t1=0 if t1 >= self.wi["duration"] - 0.05 else max(t1, t),
                                   x=x, y=y, w=w, h=h, track=d.track.isChecked()))
        if not self.job.blur.get("enabled"):
            self.job.blur["enabled"] = True
        self.fill_list()
        self.render()

    def del_region(self):
        i = self.lst.currentRow()
        if i >= 0:
            del self.regions()[i]
            self.fill_list()
            self.render()

    def goto_region(self, item):
        r = self.regions()[self.lst.row(item)]
        self.slider.setValue(int(r.get("seed", r["t0"]) * 10))

    def render(self):
        t = self.slider.value() / 10
        self.tlabel.setText(tfmt(t))
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            j, wi = self.job, self.wi
            crop, W, H = plan_geometry(wi, j.prof)
            dw, dh = detection_size(W, H, j.blur["accuracy"])
            frame = grab_frame(wi, j.prof, t, max_w=dw)
            if frame is None:
                self.pic.setText("Nie udało się odczytać klatki.")
                return
            det_in = cv2.resize(frame, (dw, dh), interpolation=cv2.INTER_AREA)
            thresh = 0.62 - j.blur["sensitivity"] / 100 * 0.4
            det = self.holder.get()
            d = detect_frame(det, det_in, j.blur["accuracy"], thresh)
            faces = [((x1 + x2) / 2 / dw, (y1 + y2) / 2 / dh, (x2 - x1) / dw, (y2 - y1) / dh)
                     for x1, y1, x2, y2, s in d]
            man = [r for r in self.regions() if abs(r.get("seed", r["t0"]) - t) < 0.15 or
                   (not r.get("track", True) and r["t0"] - 0.05 <= t <= (r.get("t1") or 1e12))]
            mfaces = [(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2, r["w"] * 1.1, r["h"] * 1.1) for r in man]
            show = frame
            if show.shape[1] > 1600:
                s = 1600 / show.shape[1]
                show = cv2.resize(show, (_even(show.shape[1] * s), _even(show.shape[0] * s)),
                                  interpolation=cv2.INTER_AREA)
            out = show.copy()
            if j.blur.get("background"):
                m = self.holder.matter()
                m.reset()
                small = cv2.resize(show, (min(640, show.shape[1]), max(16, int(min(640, show.shape[1]) *
                                   show.shape[0] / show.shape[1] / 2) * 2)), interpolation=cv2.INTER_AREA)
                al = None
                for _ in range(3):              # kilka przebiegów – model „rozgrzewa się” na tej samej klatce
                    al = m.alpha(small)
                out = preview_background(out, al, j.blur)
            if j.blur.get("enabled"):
                out = preview_effect(out, faces + mfaces, j.blur)
            if self.boxes.isChecked():
                h, w = out.shape[:2]
                for (cx, cy, fw, fh), dd in zip(faces, d):
                    cv2.rectangle(out, (int((cx - fw / 2) * w), int((cy - fh / 2) * h)),
                                  (int((cx + fw / 2) * w), int((cy + fh / 2) * h)), (80, 220, 120), 2)
                for r in man:
                    cv2.rectangle(out, (int(r["x"] * w), int(r["y"] * h)),
                                  (int((r["x"] + r["w"]) * w), int((r["y"] + r["h"]) * h)), (255, 204, 51), 2)
            self.pic.set_image(to_pixmap(np.ascontiguousarray(out)))
            note = det.note + "   •   " if det.note else ""
            self.info.setText(f"Twarzy na tej klatce: {len(faces)}" + (f" + ręcznie: {len(man)}" if man else "") +
                              f"   •   wykrywanie: {det.device}   •   {note}"
                              "Ramki: zielone – wykryte, żółte – zaznaczone ręcznie (śledzone widać na klatce, na której je "
                              "zaznaczono; ich ruch sprawdzisz przyciskiem „Sprawdź 10 s w ruchu”).")
        except Exception as e:
            self.pic.setText("Błąd podglądu:\n" + str(e))
        finally:
            QApplication.restoreOverrideCursor()


class TrimDialog(QDialog):
    def __init__(self, parent, job):
        super().__init__(parent)
        self.job = job
        self.setWindowTitle("Przycinanie – " + os.path.basename(job.path))
        self.resize(1000, 700)
        self.dur = job.info["duration"]
        self.a, self.b = job.start, (job.end or self.dur)
        lay = QVBoxLayout(self)
        self.pic = QLabel(alignment=Qt.AlignCenter)
        self.pic.setMinimumSize(640, 360)
        self.pic.setStyleSheet("background:#111;")
        lay.addWidget(self.pic, 1)
        row = QHBoxLayout()
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, max(1, int(self.dur * 10)))
        self.tl = QLabel()
        row.addWidget(self.slider, 1)
        row.addWidget(self.tl)
        lay.addLayout(row)
        btn = QHBoxLayout()
        b1 = QPushButton("⟦ Początek tutaj")
        b2 = QPushButton("Koniec tutaj ⟧")
        b3 = QPushButton("Idź do początku")
        b4 = QPushButton("Idź do końca")
        b5 = QPushButton("Cały film")
        b1.clicked.connect(lambda: self.set_mark(0))
        b2.clicked.connect(lambda: self.set_mark(1))
        b3.clicked.connect(lambda: self.slider.setValue(int(self.a * 10)))
        b4.clicked.connect(lambda: self.slider.setValue(int(self.b * 10)))
        b5.clicked.connect(self.reset)
        for b in (b1, b2, b3, b4, b5):
            btn.addWidget(b)
        btn.addStretch(1)
        lay.addLayout(btn)
        self.sel = QLabel()
        self.sel.setStyleSheet("font-weight:bold;")
        lay.addWidget(self.sel)
        hint = QLabel("Przy kodeku „Bez kodowania” film da się przyciąć tylko w najbliższym miejscu klatki "
                      "kluczowej (zwykle do 1 sekundy dokładności). Przy H.264/H.265 cięcie jest co do klatki.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#9aa4ae;")
        lay.addWidget(hint)
        ok = QHBoxLayout()
        bo, bc = QPushButton("Zapisz przycięcie"), QPushButton("Anuluj")
        bo.setStyleSheet("font-weight:bold;")
        bo.clicked.connect(self.accept)
        bc.clicked.connect(self.reject)
        ok.addStretch(1)
        ok.addWidget(bo)
        ok.addWidget(bc)
        lay.addLayout(ok)
        self.timer = QTimer(self, singleShot=True, interval=200)
        self.timer.timeout.connect(self.render)
        self.slider.valueChanged.connect(lambda _: (self.tl.setText(tfmt(self.slider.value() / 10)), self.timer.start()))
        self.slider.setValue(int(self.a * 10))
        self.upd()
        QTimer.singleShot(100, self.render)

    def set_mark(self, which):
        t = self.slider.value() / 10
        if which == 0:
            self.a = min(t, self.b - 0.5)
        else:
            self.b = max(t, self.a + 0.5)
        self.upd()

    def reset(self):
        self.a, self.b = 0.0, self.dur
        self.upd()

    def upd(self):
        self.sel.setText(f"Zostaje: {tfmt(self.a)} – {tfmt(self.b)}   (długość {tfmt(self.b - self.a)})")

    def render(self):
        t = self.slider.value() / 10
        self.tl.setText(tfmt(t))
        prof = dict(self.job.prof, crop="orig")
        fr = grab_frame(work_info([(self.job.path, self.job.info, 0, 0)]), prof, t, max_w=1280)
        if fr is not None:
            pm = to_pixmap(fr)
            self.pic.setPixmap(pm.scaled(self.pic.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))


class MergeDialog(QDialog):
    def __init__(self, parent, jobs):
        super().__init__(parent)
        self.setWindowTitle("Połącz filmy w jeden")
        self.resize(560, 420)
        from PySide6.QtWidgets import QListWidget, QListWidgetItem
        self.jobs = list(jobs)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Kolejność w gotowym filmie (przeciągnij myszką albo użyj strzałek):"))
        self.lst = QListWidget()
        self.lst.setDragDropMode(QAbstractItemView.InternalMove)
        for j in self.jobs:
            it = QListWidgetItem(j.title() + "   " + tfmt(j.work()["duration"]))
            it.setData(Qt.UserRole, j)
            self.lst.addItem(it)
        row = QHBoxLayout()
        row.addWidget(self.lst, 1)
        col = QVBoxLayout()
        up, dn = QPushButton("▲"), QPushButton("▼")
        up.clicked.connect(lambda: self.move(-1))
        dn.clicked.connect(lambda: self.move(1))
        col.addWidget(up)
        col.addWidget(dn)
        col.addStretch(1)
        row.addLayout(col)
        lay.addLayout(row, 1)
        nl = QHBoxLayout()
        nl.addWidget(QLabel("Nazwa nowego pliku:"))
        self.name = QLineEdit(os.path.splitext(os.path.basename(self.jobs[0].path))[0] + "_polaczony")
        nl.addWidget(self.name, 1)
        lay.addLayout(nl)
        h = QLabel("Filmy z różnych urządzeń zostaną wyrównane do rozmiaru i klatek pierwszego filmu. "
                   "Przycięcia poszczególnych filmów są zachowane. Wybierz „Bez kodowania”, żeby połączyć "
                   "w kilka sekund bez utraty jakości – działa tylko dla filmów z tego samego urządzenia.")
        h.setWordWrap(True)
        h.setStyleSheet("color:#9aa4ae;")
        lay.addWidget(h)
        b = QHBoxLayout()
        ok, no = QPushButton("Połącz"), QPushButton("Anuluj")
        ok.setStyleSheet("font-weight:bold;")
        ok.clicked.connect(self.accept)
        no.clicked.connect(self.reject)
        b.addStretch(1)
        b.addWidget(ok)
        b.addWidget(no)
        lay.addLayout(b)

    def move(self, d):
        r = self.lst.currentRow()
        if r < 0 or not (0 <= r + d < self.lst.count()):
            return
        it = self.lst.takeItem(r)
        self.lst.insertItem(r + d, it)
        self.lst.setCurrentRow(r + d)

    def ordered(self):
        return [self.lst.item(i).data(Qt.UserRole) for i in range(self.lst.count())]


# ---------------------------------------------------------------- okno główne
COLS = ["Plik", "Informacje", "Profil", "Rozmycie", "Stan"]


class MainWindow(QMainWindow):
    gpu_found = Signal(str)
    est_ready = Signal(int, object)

    def __init__(self):
        super().__init__()
        self.gpu_vendor = None
        self.cfg = load_cfg()
        self.cfg.setdefault("profiles", {})
        self.cfg.setdefault("blur", dict(BLUR_DEFAULTS))
        self.cfg.setdefault("out", {"mode": "obok", "folder": "", "suffix": "_nowy", "suffix_blur": "_bez_twarzy"})
        self.cfg.setdefault("last_profile", "Jak oryginał – najwyższa jakość")
        self.cfg.setdefault("auto_update", True)
        if self.cfg.get("sound") in (True, None):
            self.cfg["sound"] = "dwa"
        elif self.cfg.get("sound") is False:
            self.cfg["sound"] = "brak"
        for p in list(self.cfg["profiles"].values()) + [self.cfg.get("last_custom") or {}]:
            if p.get("encoder") == "amd":
                p["encoder"] = "gpu"
        if self.cfg.get("last_profile") == "Szybko – karta AMD (H.265)":
            self.cfg["last_profile"] = "Szybko – karta graficzna (H.265)"
        self.jobs = []
        self.worker = None
        self.holder = DetectorHolder()
        self.loading = False
        self.updater = UpdateChecker()
        self.updater.found.connect(self.update_found)
        self.updater.none.connect(lambda m: QMessageBox.information(self, APP_NAME, m))
        self.setWindowTitle(f"{APP_NAME}  {app_version()}")
        self.setAcceptDrops(True)
        self.resize(1380, 820)
        self.build_ui()
        g = self.cfg.get("geom")
        if g:
            from PySide6.QtCore import QByteArray
            try:
                self.restoreGeometry(QByteArray.fromBase64(g.encode("ascii")))
            except Exception:
                pass
        self.fill_profiles()
        self.show_settings()
        QTimer.singleShot(4000, self.auto_check_update)
        self.gpu_vendor = None
        self.gpu_found.connect(self.on_gpu_found)
        self.est_gen = 0
        self.est_cancel = threading.Event()
        self.est_cache = {}
        self.est_ready.connect(self.on_estimate)
        self.est_timer = QTimer(self, singleShot=True, interval=1200)
        self.est_timer.timeout.connect(self.sample_estimate)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.row_menu)
        self.update_buttons()
        self.update_estimate()
        threading.Thread(target=lambda: self.gpu_found.emit(gpu_name() or ""), daemon=True).start()
        if not res_path("ffmpeg.exe") and not shutil.which("ffmpeg"):
            QTimer.singleShot(500, lambda: QMessageBox.warning(self, APP_NAME, "Nie znaleziono programu ffmpeg."))

    # ---------- budowa okna
    def build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)

        bar = QHBoxLayout()
        b_add = QPushButton("＋ Dodaj filmy")
        b_add.setStyleSheet("font-weight:bold;padding:6px 14px;")
        b_add.clicked.connect(self.add_dialog)
        b_rem = QPushButton("Usuń z listy")
        b_rem.clicked.connect(self.remove_selected)
        b_clr = QPushButton("Usuń gotowe")
        b_clr.clicked.connect(self.remove_done)
        self.b_prev = QPushButton("👁 Podgląd rozmycia")
        self.b_prev.clicked.connect(self.preview)
        b_trim = QPushButton("✂ Przytnij")
        b_trim.clicked.connect(self.trim)
        b_merge = QPushButton("🔗 Połącz zaznaczone")
        b_merge.setToolTip("Zaznacz kilka filmów (Ctrl + klik) i połącz je w jeden")
        b_merge.clicked.connect(self.merge)
        self.b_trim, self.b_merge = b_trim, b_merge
        self.b_rem = b_rem
        bar.addWidget(b_add)
        bar.addWidget(b_rem)
        bar.addWidget(b_clr)
        bar.addStretch(1)
        sep = QFrame()
        sep.setFrameShape(QFrame.VLine)
        sep.setStyleSheet("color:#3a4048;")
        bar.addWidget(sep)
        sel = QLabel("Zaznaczony film:")
        sel.setStyleSheet("color:#9aa4ae;")
        bar.addWidget(sel)
        bar.addWidget(self.b_prev)
        bar.addWidget(b_trim)
        bar.addWidget(b_merge)
        bar.addSpacing(12)
        more = QToolButton()
        more.setText("Więcej ▾")
        more.setPopupMode(QToolButton.InstantPopup)
        m = QMenu(more)
        m.addAction("Sprawdź aktualizacje…", lambda: self.updater.check(manual=True))
        self.a_auto = m.addAction("Sprawdzaj aktualizacje przy starcie")
        self.a_auto.setCheckable(True)
        self.a_auto.setChecked(self.cfg.get("auto_update", True))
        self.a_auto.toggled.connect(lambda v: (self.cfg.__setitem__("auto_update", v), save_cfg(self.cfg)))
        from PySide6.QtGui import QActionGroup
        sm = m.addMenu("Dźwięk po zakończeniu")
        grp = QActionGroup(sm)
        for key, name in list(SOUNDS.items()) + [("brak", "Bez dźwięku")]:
            a = sm.addAction(name)
            a.setCheckable(True)
            a.setChecked(self.cfg.get("sound") == key)
            grp.addAction(a)
            a.triggered.connect(lambda _=False, k=key: (self.cfg.__setitem__("sound", k), save_cfg(self.cfg),
                                                       play_chime(k, True)))
        m.addSeparator()
        m.addAction("Pokaż dziennik", self.show_log)
        m.addAction("O programie", self.about)
        more.setMenu(m)
        bar.addWidget(more)
        root.addLayout(bar)

        split = QSplitter(Qt.Horizontal)
        self.split = split
        # lista
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(4, QHeaderView.Stretch)
        hh.setMinimumSectionSize(50)
        self.table.setColumnWidth(0, 170)
        self.table.setColumnWidth(1, 235)
        self.table.setColumnWidth(2, 175)
        self.table.setColumnWidth(3, 70)
        self.table.setWordWrap(False)
        self.table.itemSelectionChanged.connect(self.show_settings)
        self.table.itemSelectionChanged.connect(self.update_buttons)
        self.table.cellClicked.connect(self.cell_clicked)
        self.table.cellDoubleClicked.connect(self.open_result)
        self.empty = QLabel("Przeciągnij tu filmy albo kliknij „＋ Dodaj filmy”.\n\n"
                            "Każdy film może mieć swój profil i własne ustawienia rozmywania twarzy.\n"
                            "Filmy można przycinać (✂) i łączyć w jeden (🔗).",
                            alignment=Qt.AlignCenter)
        self.empty.setStyleSheet("color:#7d8791;font-size:15px;")
        ll.addWidget(self.table, 1)
        ll.addWidget(self.empty)
        split.addWidget(left)

        # ustawienia
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        panel = QWidget()
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(6, 0, 6, 0)
        self.sel_label = QLabel()
        self.sel_label.setStyleSheet("color:#9aa4ae;")
        self.sel_label.setWordWrap(True)
        pl.addWidget(self.sel_label)

        gp = QGroupBox("Profil konwersji")
        g = QGridLayout(gp)
        self.prof_combo = QComboBox()
        self.prof_combo.activated.connect(self.choose_profile)
        g.addWidget(self.prof_combo, 0, 0, 1, 2)
        pb = QHBoxLayout()
        b_from = QPushButton("Z oryginalnego pliku")
        b_from.setToolTip("Ustawia wszystko tak jak w oryginale: rozdzielczość, kl/s, głębię i podobną jakość")
        b_from.clicked.connect(self.profile_from_files)
        b_save = QPushButton("Zapisz jako profil…")
        b_save.clicked.connect(self.save_profile)
        b_del = QPushButton("Usuń profil")
        b_del.clicked.connect(self.delete_profile)
        for b in (b_from, b_save, b_del):
            pb.addWidget(b)
        g.addLayout(pb, 1, 0, 1, 2)
        self.fields = {}
        r = 2
        for key, label, opts in (("codec", "Kodek", CODECS), ("encoder", "Kodowanie na", ENCODERS),
                                 ("speed", "Szybkość", SPEEDS), ("resolution", "Rozdzielczość", RESOLUTIONS),
                                 ("fps", "Klatki na sekundę", FPS_OPTS), ("depth", "Głębia kolorów", DEPTHS),
                                 ("crop", "Kadr", CROPS), ("audio", "Dźwięk", AUDIO),
                                 ("container", "Plik", CONTAINERS)):
            cb = QComboBox()
            for k, v in opts.items():
                cb.addItem(v, k)
            cb.currentIndexChanged.connect(lambda _, k=key: self.field_changed(k))
            g.addWidget(QLabel(label), r, 0)
            g.addWidget(cb, r, 1)
            self.fields[key] = cb
            r += 1
            if key == "encoder":
                self.q_slider = QSlider(Qt.Horizontal)
                self.q_slider.setRange(0, 40)
                self.q_slider.setInvertedAppearance(True)
                self.q_label = QLabel()
                self.q_slider.valueChanged.connect(lambda _: self.field_changed("quality"))
                g.addWidget(QLabel("Jakość"), r, 0)
                ql = QHBoxLayout()
                ql.addWidget(self.q_slider, 1)
                g.addLayout(ql, r, 1)
                r += 1
                g.addWidget(self.q_label, r, 1)
                r += 1
        self.wind = QCheckBox("Usuń szum wiatru")
        self.loud = QCheckBox("Wyrównaj głośność")
        self.wind.setToolTip("Wycina dudnienie wiatru i szum – przydatne przy nagraniach w górach")
        self.loud.setToolTip("Ciche i głośne filmy będą grały podobnie głośno")
        al = QHBoxLayout()
        al.addWidget(self.wind)
        al.addWidget(self.loud)
        al.addStretch(1)
        g.addWidget(QLabel("Poprawa dźwięku"), r, 0)
        g.addLayout(al, r, 1)
        r += 1
        from PySide6.QtWidgets import QSpinBox
        self.limit_on = QCheckBox("Plik nie większy niż")
        self.limit_mb = QSpinBox()
        self.limit_mb.setRange(1, 1000000)
        self.limit_mb.setValue(100)
        self.limit_mb.setSuffix(" MB")
        self.limit_mb.setToolTip("Np. 16 MB – WhatsApp, 25 MB – e-mail, 100 MB, 2000 MB. Program sam dobierze jakość, "
                                 "a jeśli trzeba, zmniejszy rozdzielczość.")
        ll2 = QHBoxLayout()
        ll2.addWidget(self.limit_on)
        ll2.addWidget(self.limit_mb)
        ll2.addStretch(1)
        g.addWidget(QLabel("Rozmiar"), r, 0)
        g.addLayout(ll2, r, 1)
        r += 1
        for w in (self.wind, self.loud, self.limit_on):
            w.toggled.connect(lambda _, w=w: self.field_changed({self.wind: "wind", self.loud: "loud"}.get(w, "limit_mb")))
        self.limit_mb.valueChanged.connect(lambda _: self.field_changed("limit_mb") if self.limit_on.isChecked() else None)
        self.est = QLabel()
        self.est.setWordWrap(True)
        self.est.setStyleSheet("background:#2a3038;padding:6px;border-radius:4px;")
        g.addWidget(self.est, r, 0, 1, 2)
        g.setColumnStretch(1, 1)
        pl.addWidget(gp)

        gb = QGroupBox("Rozmywanie (w pełni automatyczne)")
        gl = QGridLayout(gb)
        self.blur_on = QCheckBox("Rozmyj wszystkie twarze w filmie")
        self.blur_on.setStyleSheet("font-weight:bold;")
        self.blur_on.toggled.connect(lambda _: self.blur_changed())
        gl.addWidget(self.blur_on, 0, 0, 1, 2)
        self.effect = QComboBox()
        for k, v in EFFECTS.items():
            self.effect.addItem(v, k)
        self.strength = QComboBox()
        self.strength.addItems(STRENGTHS)
        self.accuracy = QComboBox()
        self.accuracy.addItems(ACCURACY)
        self.sens = QSlider(Qt.Horizontal)
        self.sens.setRange(0, 100)
        self.margin = QSlider(Qt.Horizontal)
        self.margin.setRange(0, 100)
        self.sens_l, self.margin_l = QLabel(), QLabel()
        for w in (self.effect, self.strength, self.accuracy):
            w.currentIndexChanged.connect(lambda _: self.blur_changed())
        for w in (self.sens, self.margin):
            w.valueChanged.connect(lambda _: self.blur_changed())
        rows = [("Efekt", self.effect), ("Siła", self.strength), ("Wykrywanie", self.accuracy)]
        for i, (lab, w) in enumerate(rows, start=1):
            gl.addWidget(QLabel(lab), i, 0)
            gl.addWidget(w, i, 1)
        gl.addWidget(QLabel("Czułość"), 4, 0)
        sl = QHBoxLayout()
        sl.addWidget(self.sens, 1)
        sl.addWidget(self.sens_l)
        gl.addLayout(sl, 4, 1)
        gl.addWidget(QLabel("Zapas wokół twarzy"), 5, 0)
        ml = QHBoxLayout()
        ml.addWidget(self.margin, 1)
        ml.addWidget(self.margin_l)
        gl.addLayout(ml, 5, 1)
        hint = QLabel("Program sam znajduje twarze na każdej klatce i śledzi je, gdy się ruszają, "
                      "odwracają albo na chwilę znikają. Nic nie trzeba zaznaczać.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#9aa4ae;")
        gl.addWidget(hint, 6, 0, 1, 2)
        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setStyleSheet("color:#3a4048;")
        gl.addWidget(line, 7, 0, 1, 2)
        self.bg_on = QCheckBox("Rozmyj tło (ludzie zostają ostrzy)")
        self.bg_on.setStyleSheet("font-weight:bold;")
        self.bg_on.toggled.connect(lambda _: self.blur_changed())
        gl.addWidget(self.bg_on, 8, 0, 1, 2)
        self.bg_strength = QComboBox()
        self.bg_strength.addItems(BG_STRENGTHS)
        self.bg_strength.currentIndexChanged.connect(lambda _: self.blur_changed())
        gl.addWidget(QLabel("Siła rozmycia tła"), 9, 0)
        gl.addWidget(self.bg_strength, 9, 1)
        hint2 = QLabel("Razem z rozmywaniem twarzy: widać tylko sylwetki ludzi – bez twarzy i bez otoczenia.")
        hint2.setWordWrap(True)
        hint2.setStyleSheet("color:#9aa4ae;")
        gl.addWidget(hint2, 10, 0, 1, 2)
        gl.setColumnStretch(1, 1)
        pl.addWidget(gb)

        go = QGroupBox("Gdzie zapisać")
        ol = QGridLayout(go)
        self.out_next = QRadioButton("Obok oryginału")
        self.out_folder = QRadioButton("W folderze:")
        self.folder_edit = QLineEdit()
        self.folder_edit.setReadOnly(True)
        b_f = QPushButton("Wybierz…")
        b_f.clicked.connect(self.pick_folder)
        o = self.cfg["out"]
        (self.out_next if o.get("mode") == "obok" else self.out_folder).setChecked(True)
        self.folder_edit.setText(o.get("folder", ""))
        self.out_next.toggled.connect(self.out_changed)
        ol.addWidget(self.out_next, 0, 0, 1, 3)
        ol.addWidget(self.out_folder, 1, 0)
        ol.addWidget(self.folder_edit, 1, 1)
        ol.addWidget(b_f, 1, 2)
        self.keep_date = QCheckBox("Data pliku jak w oryginale (zamiast dzisiejszej)")
        self.keep_date.setChecked(bool(o.get("keep_date", False)))
        self.keep_date.setToolTip("Data nagrania i tak zostaje zapisana w środku filmu – Zdjęcia Google pokażą go "
                                  "we właściwym dniu. Stara data pliku może przeszkadzać w usuwaniu na telefonie.")
        self.keep_date.toggled.connect(self.out_changed)
        ol.addWidget(self.keep_date, 2, 0, 1, 3)
        lab = QLabel("Oryginały nigdy nie są zmieniane. Nowy plik dostaje dopisek „_nowy” albo "
                     "„_bez_twarzy”. Data nagrania zostaje zapisana w środku filmu.")
        lab.setWordWrap(True)
        lab.setStyleSheet("color:#9aa4ae;")
        ol.addWidget(lab, 3, 0, 1, 3)
        pl.addWidget(go)
        pl.addStretch(1)
        sc.setWidget(panel)
        split.addWidget(sc)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        split.setSizes([900, 480])
        root.addWidget(split, 1)

        bottom = QHBoxLayout()
        self.total = QProgressBar()
        self.total.setRange(0, 1000)
        self.total.setFormat("")
        self.total.setTextVisible(True)
        self.shutdown = QCheckBox("Wyłącz komputer po zakończeniu")
        self.b_start = QPushButton("▶  Start")
        self.b_start.setStyleSheet("font-weight:bold;padding:7px 22px;background:#2f6f3e;color:white;")
        self.b_start.clicked.connect(self.start)
        self.b_stop = QPushButton("■  Zatrzymaj")
        self.b_stop.setEnabled(False)
        self.b_stop.clicked.connect(self.stop)
        bottom.addWidget(self.total, 1)
        bottom.addWidget(self.shutdown)
        bottom.addWidget(self.b_start)
        bottom.addWidget(self.b_stop)
        root.addLayout(bottom)
        self.statusBar().showMessage("Gotowy. Dodaj filmy, wybierz profil i kliknij Start.")
        self.logtext = []
        self.update_empty()

    # ---------- profile
    def all_profiles(self):
        d = dict(BUILTIN_PROFILES)
        d.update(self.cfg["profiles"])
        return d

    def fill_profiles(self):
        self.prof_combo.blockSignals(True)
        self.prof_combo.clear()
        for name in BUILTIN_PROFILES:
            self.prof_combo.addItem(name, name)
        if self.cfg["profiles"]:
            self.prof_combo.insertSeparator(self.prof_combo.count())
            for name in self.cfg["profiles"]:
                self.prof_combo.addItem("★ " + name, name)
        self.prof_combo.insertSeparator(self.prof_combo.count())
        self.prof_combo.addItem("Z oryginalnego pliku", "__plik__")
        self.prof_combo.addItem("Własne ustawienia", "__wlasny__")
        self.prof_combo.blockSignals(False)

    def match_profile(self, prof):
        for name, p in self.all_profiles().items():
            if all(p.get(k) == prof.get(k) for k in PROFILE_KEYS) and \
                    all(bool(p.get(k)) == bool(prof.get(k)) for k in ("wind", "loud", "limit_mb")):
                return name
        return None

    def sel_rows(self):
        return sorted({i.row() for i in self.table.selectedIndexes()})

    def target_jobs(self):
        rows = self.sel_rows()
        return [self.jobs[r] for r in rows if self.jobs[r].state != "pracuje"], rows

    def current_settings(self):
        """Ustawienia z panelu (dla nowych plików, gdy nic nie jest zaznaczone)."""
        prof = {k: self.fields[k].currentData() for k in self.fields}
        prof["quality"] = self.q_slider.value()
        prof["wind"] = self.wind.isChecked()
        prof["loud"] = self.loud.isChecked()
        prof["limit_mb"] = self.limit_mb.value() if self.limit_on.isChecked() else 0
        return prof

    def _set_extra(self, prof):
        self.wind.setChecked(bool(prof.get("wind")))
        self.loud.setChecked(bool(prof.get("loud")))
        lim = int(prof.get("limit_mb") or 0)
        self.limit_on.setChecked(lim > 0)
        if lim:
            self.limit_mb.setValue(lim)

    def show_settings(self):
        """Wypełnia panel ustawieniami pierwszego zaznaczonego filmu (albo domyślnymi)."""
        self.loading = True
        rows = self.sel_rows()
        if rows:
            j = self.jobs[rows[0]]
            prof, name, blur = j.prof, j.prof_name, j.blur
            self.sel_label.setText(f"Ustawienia dla: {j.title()}" if len(rows) == 1 else
                                   f"Ustawienia dla {len(rows)} zaznaczonych filmów")
        else:
            name = self.cfg.get("last_profile")
            prof = self.all_profiles().get(name) or self.cfg.get("last_custom") or BUILTIN_PROFILES[
                "Jak oryginał – najwyższa jakość"]
            if name not in self.all_profiles():
                name = "Własne ustawienia"
            blur = self.cfg["blur"]
            self.sel_label.setText("Nic nie jest zaznaczone – to ustawienia dla filmów, które dopiero dodasz. Kliknij film na liście, żeby zmienić jego ustawienia.")
        for k, cb in self.fields.items():
            i = cb.findData(prof.get(k))
            cb.setCurrentIndex(max(0, i))
        self.q_slider.setValue(int(prof.get("quality", 20)))
        self._set_extra(prof)
        key = {"Z oryginalnego pliku": "__plik__", "Własne ustawienia": "__wlasny__"}.get(name, name)
        i = self.prof_combo.findData(key)
        self.prof_combo.setCurrentIndex(max(0, i if i >= 0 else self.prof_combo.findData("__wlasny__")))
        self.blur_on.setChecked(bool(blur.get("enabled")))
        self.bg_on.setChecked(bool(blur.get("background")))
        self.bg_strength.setCurrentIndex(int(blur.get("bg_strength", 1)))
        self.effect.setCurrentIndex(max(0, self.effect.findData(blur.get("effect", "blur"))))
        self.strength.setCurrentIndex(int(blur.get("strength", 2)))
        self.accuracy.setCurrentIndex(int(blur.get("accuracy", 1)))
        self.sens.setValue(int(blur.get("sensitivity", 50)))
        self.margin.setValue(int(blur.get("margin", 35)))
        self.loading = False
        self.refresh_labels()
        if hasattr(self, "est_cache"):
            self.update_estimate()

    def refresh_labels(self):
        self.q_label.setText("Jakość: " + quality_label(self.q_slider.value()) +
                             ("" if self.fields["encoder"].currentData() == "cpu" else
                              f"  (karta {self.gpu_vendor})" if self.gpu_vendor else
                              "  (karta – sprawdzam…)" if self.gpu_vendor is None else "  (brak – zakoduje procesor)"))
        copy = self.fields["codec"].currentData() == "copy"
        for k in ("encoder", "speed", "resolution", "fps", "depth", "crop"):
            self.fields[k].setEnabled(not copy)
        self.q_slider.setEnabled(not copy and not self.limit_on.isChecked())
        self.limit_on.setEnabled(not copy)
        self.limit_mb.setEnabled(not copy and self.limit_on.isChecked())
        self.fields["depth"].setEnabled(not copy and self.fields["codec"].currentData() != "h264")
        self.fields["speed"].setEnabled(not copy and self.fields["encoder"].currentData() == "cpu")
        on = self.blur_on.isChecked() and not copy
        self.blur_on.setEnabled(not copy)
        for w in (self.effect, self.strength, self.accuracy, self.sens, self.margin):
            w.setEnabled(on)
        self.bg_on.setEnabled(not copy)
        self.bg_strength.setEnabled(not copy and self.bg_on.isChecked())
        self.sens_l.setText(f"{self.sens.value()}%")
        self.margin_l.setText(f"{self.margin.value()}%")

    def touch(self, j):
        """Zmieniono ustawienia gotowego filmu – można go zrobić jeszcze raz."""
        if j.state in ("gotowe", "błąd", "przerwane"):
            j.state, j.status, j.error = "czeka", "Czeka – nowe ustawienia", ""

    # ---------- szacowanie rozmiaru i czasu
    def est_key(self, j):
        return (id(j), json.dumps(j.prof, sort_keys=True), j.start, j.end, len(j.parts or []))

    def update_estimate(self):
        rows = self.sel_rows()
        if not rows:
            self.est.setText("Zaznacz film na liście, żeby zobaczyć, ile zajmie i jak długo potrwa.")
            return
        jobs = [self.jobs[r] for r in rows]
        tot, lo, hi, src = 0, 0, 0, 0
        exact, t_sum, all_exact = 0, 0, True
        for j in jobs:
            wi = j.work()
            e = estimate_size(wi, j.prof)
            tot, lo, hi = tot + e[0], lo + e[1], hi + e[2]
            src += sum(sg["info"]["size"] * sg["dur"] / max(0.1, sg["info"]["duration"]) for sg in wi["sources"])
            c = self.est_cache.get(self.est_key(j))
            if c:
                exact += c[0]
                t_sum += c[1] + (wi["duration"] * 0.6 if j.blur.get("enabled") and j.prof["codec"] != "copy" else 0) + \
                    (wi["duration"] * 0.3 if j.blur.get("background") and j.prof["codec"] != "copy" else 0)
            else:
                all_exact = False
        head = "Szacunek dla " + (f"{len(jobs)} filmów" if len(jobs) > 1 else "tego filmu") + \
            f"  (oryginał: {fmt_size(src)}):<br>"
        if any(j.prof.get("encoder") in ("gpu", "amd") and j.prof["codec"] == "h264" and
               max(plan_geometry(j.work(), j.prof)[1:]) > 4096 for j in jobs):
            head = ("<span style='color:#e6b450'>⚠ H.264 na karcie graficznej obsługuje najwyżej 4096 px – "
                    "ten film zakoduje procesor (wolno). Wybierz H.265 albo rozdzielczość 4K.</span><br>") + head
        lims = [int(j.prof.get("limit_mb") or 0) for j in jobs if j.prof["codec"] != "copy"]
        if lims and all(lims):
            self.est.setText(head + f"<b>Plik: najwyżej {sum(lims)} MB</b> – jakość zostanie dobrana automatycznie "
                             "przed startem (chwilę to potrwa).")
            return
        if all_exact:
            txt = (f"<b>Plik: ok. {fmt_size(exact)}</b> ({exact / max(1, src) * 100:.0f}% oryginału)<br>"
                   f"<b>Czas: ok. {fmt_time(t_sum)}</b>")
            if any(blur_any(j.blur) and j.prof["codec"] != "copy" for j in jobs):
                txt += " (z rozmywaniem – to zgrubne)"
            txt += "<br><span style='color:#9aa4ae'>Policzone na próbce z filmu.</span>"
        else:
            txt = (f"<b>Plik: ok. {fmt_size(tot)}</b> (od {fmt_size(lo)} do {fmt_size(hi)})<br>"
                   "<span style='color:#9aa4ae'>Liczę dokładniej na próbce z filmu…</span>")
        self.est.setText(head + txt)
        if not all_exact:
            self.est_timer.start()

    def sample_estimate(self):
        if self.worker:                      # nie przeszkadzamy w konwersji
            self.est.setText(self.est.text().replace("Liczę dokładniej na próbce z filmu…",
                                                     "Dokładny szacunek po zakończeniu konwersji."))
            return
        self.est_cancel.set()
        self.est_cancel = threading.Event()
        cancel = self.est_cancel
        self.est_gen += 1
        gen = self.est_gen
        todo = [(self.est_key(j), j.work(), dict(j.prof)) for j in (self.jobs[r] for r in self.sel_rows())
                if self.est_key(j) not in self.est_cache][:4]

        def work():
            res = {}
            for key, wi, prof in todo:
                if cancel.is_set():
                    return
                try:
                    r = sample_size(wi, prof, cancel)
                except Exception:
                    r = None
                if r:
                    res[key] = r
            if not cancel.is_set():
                self.est_ready.emit(gen, res)
        threading.Thread(target=work, daemon=True).start()

    def on_estimate(self, gen, res):
        self.est_cache.update(res)
        if gen == self.est_gen:
            self.update_estimate()

    def update_buttons(self):
        rows = self.sel_rows()
        one = len(rows) == 1
        self.b_prev.setEnabled(one)
        self.b_trim.setEnabled(one and not self.jobs[rows[0]].parts)
        self.b_merge.setEnabled(len(rows) >= 2)
        self.b_rem.setEnabled(bool(rows))
        self.b_prev.setToolTip("Podgląd rozmywania zaznaczonego filmu" if one else "Zaznacz jeden film na liście")
        self.b_trim.setToolTip("Przytnij zaznaczony film" if one else "Zaznacz jeden film na liście")
        self.b_merge.setToolTip("Połącz zaznaczone filmy w jeden" if len(rows) >= 2 else
                                "Zaznacz co najmniej 2 filmy (Ctrl + klik)")

    # ---------- menu prawego przycisku
    def row_menu(self, pos):
        r = self.table.rowAt(pos.y())
        if r < 0:
            return
        if r not in self.sel_rows():
            self.table.selectRow(r)
        j = self.jobs[r]
        m = QMenu(self)
        rows = self.sel_rows()
        p1 = m.addAction("👁 Podgląd twarzy")
        p1.setEnabled(len(rows) == 1)
        p2 = m.addAction("✂ Przytnij")
        p2.setEnabled(len(rows) == 1 and not j.parts)
        p3 = m.addAction(f"🔗 Połącz zaznaczone ({len(rows)})")
        p3.setEnabled(len(rows) >= 2)
        m.addSeparator()
        a1 = m.addAction("Dodaj jeszcze raz (z innymi ustawieniami)")
        a2 = m.addAction("Zrób ponownie")
        a2.setEnabled(j.state in ("gotowe", "błąd", "przerwane"))
        m.addSeparator()
        a5 = m.addAction(f"Miejsca do sprawdzenia ({len(j.report)})")
        a5.setEnabled(bool(j.report))
        a3 = m.addAction("Pokaż w folderze")
        a4 = m.addAction("Usuń z listy")
        act = m.exec(self.table.viewport().mapToGlobal(pos))
        if act == a1:
            self.duplicate(j)
        elif act == a2:
            j.state, j.status, j.error = "czeka", "Czeka", ""
            self.update_row(r)
        elif act == a3:
            self.open_result(r, 0)
        elif act == a4:
            self.remove_selected()
        elif act == a5:
            self.show_report(j)
        elif act == p1:
            self.preview()
        elif act == p2:
            self.trim()
        elif act == p3:
            self.merge()

    def show_report(self, j):
        from PySide6.QtWidgets import QListWidget
        d = QDialog(self)
        d.setWindowTitle("Miejsca do sprawdzenia – " + j.title())
        d.resize(700, 460)
        l = QVBoxLayout(d)
        lab = QLabel("W tych miejscach program nie był pewny twarzy. Kliknij dwa razy, żeby otworzyć podgląd w tym "
                     "miejscu. Jeśli jakaś twarz jest odkryta – zaznacz ją myszką i zrób film jeszcze raz.")
        lab.setWordWrap(True)
        l.addWidget(lab)
        lst = QListWidget()
        for t, why in j.report:
            lst.addItem(f"{tfmt(t)}   {why}")
        l.addWidget(lst, 1)

        def open_at(item):
            t = j.report[lst.row(item)][0]
            PreviewDialog(self, j, self.holder, start=t).exec()
            self.update_row(self.jobs.index(j))
        lst.itemDoubleClicked.connect(open_at)
        b = QPushButton("Zamknij")
        b.clicked.connect(d.accept)
        l.addWidget(b)
        d.exec()

    def duplicate(self, j):
        import copy
        n = Job(j.path, j.info, j.prof_name, j.prof, j.blur)
        n.blur["manual"] = copy.deepcopy(j.blur.get("manual", []))
        n.start, n.end, n.merge_name = j.start, j.end, j.merge_name
        n.parts = list(j.parts) if j.parts else None
        self.jobs.append(n)
        self.table.insertRow(self.table.rowCount())
        self.update_row(len(self.jobs) - 1)
        self.table.clearSelection()
        self.table.selectRow(len(self.jobs) - 1)
        self.statusBar().showMessage("Dodano kopię – zmień jej ustawienia po prawej. Gotowy plik dostanie numer (2).", 7000)

    def apply_to_targets(self, prof=None, name=None, blur=None):
        jobs, rows = self.target_jobs()
        if not rows:   # nic nie zaznaczone -> zapamiętaj jako domyślne dla nowych plików
            if prof is not None:
                self.cfg["last_profile"] = name
                self.cfg["last_custom"] = prof
            if blur is not None:
                self.cfg["blur"] = blur
            save_cfg(self.cfg)
            return
        for j in jobs:
            if prof is not None:
                j.prof = dict(prof) if name != "Z oryginalnego pliku" else profile_from_file(j.info)
                j.prof_name = name
            if blur is not None:
                j.blur = dict(blur, manual=j.blur.get("manual", []))
            self.touch(j)
            r = self.jobs.index(j)
            self.update_row(r)

    def choose_profile(self, _=None):
        key = self.prof_combo.currentData()
        if key == "__wlasny__":
            return
        if key == "__plik__":
            self.profile_from_files()
            return
        prof = self.all_profiles()[key]
        self.apply_to_targets(prof=prof, name=key)
        self.show_settings() if self.sel_rows() else self._load_prof_fields(prof)

    def _load_prof_fields(self, prof):
        self.loading = True
        for k, cb in self.fields.items():
            cb.setCurrentIndex(max(0, cb.findData(prof.get(k))))
        self.q_slider.setValue(int(prof.get("quality", 20)))
        self._set_extra(prof)
        self.loading = False
        self.refresh_labels()

    def profile_from_files(self):
        jobs, rows = self.target_jobs()
        if not rows:
            self.cfg["last_profile"] = "Z oryginalnego pliku"
            save_cfg(self.cfg)
            self.statusBar().showMessage("Nowe filmy dostaną ustawienia ze swojego oryginalnego pliku.", 6000)
            self.loading = True
            self.prof_combo.setCurrentIndex(self.prof_combo.findData("__plik__"))
            self.loading = False
            return
        for j in jobs:
            j.prof = profile_from_file(j.info)
            j.prof_name = "Z oryginalnego pliku"
            self.update_row(self.jobs.index(j))
        self.show_settings()

    def field_changed(self, key):
        if self.loading:
            return
        self.refresh_labels()
        prof = self.current_settings()
        jobs, rows = self.target_jobs()
        if rows:
            for j in jobs:
                self.touch(j)
                j.prof[key] = prof[key]
                j.prof_name = self.match_profile(j.prof) or "Własne ustawienia"
                self.update_row(self.jobs.index(j))
            name = jobs[0].prof_name if jobs else "Własne ustawienia"
        else:
            name = self.match_profile(prof) or "Własne ustawienia"
            self.apply_to_targets(prof=prof, name=name)
        self.loading = True
        k = {"Własne ustawienia": "__wlasny__", "Z oryginalnego pliku": "__plik__"}.get(name, name)
        self.prof_combo.setCurrentIndex(max(0, self.prof_combo.findData(k)))
        self.loading = False
        self.update_estimate()

    def save_profile(self):
        name, ok = QInputDialog.getText(self, "Zapisz profil", "Nazwa profilu (np. „Fuji 4K do archiwum”):")
        name = (name or "").strip()
        if not ok or not name:
            return
        if name in BUILTIN_PROFILES:
            QMessageBox.information(self, APP_NAME, "Ta nazwa jest zajęta przez profil wbudowany. Wybierz inną.")
            return
        self.cfg["profiles"][name] = self.current_settings()
        save_cfg(self.cfg)
        self.fill_profiles()
        self.apply_to_targets(prof=self.cfg["profiles"][name], name=name)
        self.show_settings()
        self.statusBar().showMessage(f"Zapisano profil „{name}”.", 5000)

    def delete_profile(self):
        key = self.prof_combo.currentData()
        if key not in self.cfg["profiles"]:
            QMessageBox.information(self, APP_NAME, "Usunąć można tylko własne profile (oznaczone ★).")
            return
        if QMessageBox.question(self, APP_NAME, f"Usunąć profil „{key}”?") != QMessageBox.Yes:
            return
        del self.cfg["profiles"][key]
        save_cfg(self.cfg)
        self.fill_profiles()
        for j in self.jobs:
            if j.prof_name == key:
                j.prof_name = "Własne ustawienia"
        self.refresh_table()
        self.show_settings()

    # ---------- rozmywanie
    def blur_settings(self):
        return dict(enabled=self.blur_on.isChecked(), background=self.bg_on.isChecked(),
                    bg_strength=self.bg_strength.currentIndex(), effect=self.effect.currentData(),
                    strength=self.strength.currentIndex(), accuracy=self.accuracy.currentIndex(),
                    sensitivity=self.sens.value(), margin=self.margin.value())

    def blur_changed(self):
        self.refresh_labels()
        if self.loading:
            return
        self.apply_to_targets(blur=self.blur_settings())

    def cell_clicked(self, r, c):
        if c == 3 and self.jobs[r].state != "pracuje" and self.jobs[r].prof["codec"] != "copy":
            j = self.jobs[r]
            j.blur["enabled"] = not j.blur.get("enabled")
            self.touch(j)
            self.update_row(r)
            self.show_settings()

    # ---------- lista plików
    def update_empty(self):
        self.empty.setVisible(not self.jobs)
        self.table.setVisible(bool(self.jobs))

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        paths = []
        for u in e.mimeData().urls():
            p = u.toLocalFile()
            if os.path.isdir(p):
                for root, _, files in os.walk(p):
                    paths += [os.path.join(root, f) for f in sorted(files)
                              if os.path.splitext(f)[1].lower() in VID_EXT]
            elif p:
                paths.append(p)
        self.add_files(paths)

    def add_dialog(self):
        start = self.cfg.get("last_dir", "")
        files, _ = QFileDialog.getOpenFileNames(self, "Wybierz filmy", start,
                                                "Filmy (" + " ".join("*" + e for e in sorted(VID_EXT)) +
                                                ");;Wszystkie pliki (*.*)")
        if files:
            self.cfg["last_dir"] = os.path.dirname(files[0])
            save_cfg(self.cfg)
            self.add_files(files)

    def add_files(self, paths):
        have = {j.path for j in self.jobs}
        name = self.cfg.get("last_profile")
        base = self.all_profiles().get(name) or self.cfg.get("last_custom") or BUILTIN_PROFILES[
            "Jak oryginał – najwyższa jakość"]
        bad = []
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for p in paths:
                p = os.path.normpath(p)
                if p in have:
                    continue
                try:
                    info = probe(p)
                except Exception as e:
                    bad.append(f"{os.path.basename(p)}: {e}")
                    continue
                if name == "Z oryginalnego pliku":
                    prof, pname = profile_from_file(info), name
                else:
                    prof, pname = base, (name if name in self.all_profiles() else "Własne ustawienia")
                self.jobs.append(Job(p, info, pname, prof, self.cfg["blur"]))
                self.table.insertRow(self.table.rowCount())
                self.update_row(len(self.jobs) - 1)
                have.add(p)
        finally:
            QApplication.restoreOverrideCursor()
        self.update_empty()
        if self.jobs and not self.sel_rows():
            self.table.selectRow(len(self.jobs) - 1)
        if bad:
            QMessageBox.warning(self, APP_NAME, "Tych plików nie da się otworzyć:\n\n" + "\n".join(bad[:15]))

    def update_row(self, r):
        j = self.jobs[r]
        vals = [j.title(), j.details(), j.prof_name,
                ("–" if j.prof["codec"] == "copy" or not blur_any(j.blur) else
                 "✔ + tło" if j.blur.get("enabled") and j.blur.get("background") else
                 "✔" if j.blur.get("enabled") else "tło"), j.status]
        for c, v in enumerate(vals):
            it = self.table.item(r, c)
            if it is None:
                it = QTableWidgetItem()
                self.table.setItem(r, c, it)
            it.setText(v)
            if c == 0:
                it.setToolTip("\n".join(p for p, *_ in j.parts) if j.parts else j.path)
            if c == 3:
                it.setTextAlignment(Qt.AlignCenter)
                it.setToolTip("Kliknij, żeby włączyć lub wyłączyć rozmywanie twarzy dla tego filmu")
            if c == 4:
                it.setToolTip(j.error or j.out or "")
                col = {"gotowe": "#6fcf86", "błąd": "#ff7b7b", "przerwane": "#e6b450",
                       "pracuje": "#6fa8ff"}.get(j.state)
                it.setForeground(QColor(col) if col else self.palette().text().color())

    def refresh_table(self):
        for r in range(len(self.jobs)):
            self.update_row(r)

    def remove_selected(self):
        for r in reversed(self.sel_rows()):
            if self.jobs[r].state == "pracuje":
                continue
            del self.jobs[r]
            self.table.removeRow(r)
        self.update_empty()
        self.show_settings()

    def remove_done(self):
        for r in reversed(range(len(self.jobs))):
            if self.jobs[r].state == "gotowe":
                del self.jobs[r]
                self.table.removeRow(r)
        self.update_empty()

    def open_result(self, r, c):
        j = self.jobs[r]
        target = j.out if j.out and os.path.exists(j.out) else j.path
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(target)])

    def pick_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Folder na gotowe filmy", self.folder_edit.text())
        if d:
            self.folder_edit.setText(d)
            self.out_folder.setChecked(True)
            self.out_changed()

    def out_changed(self, *_):
        self.cfg["out"]["mode"] = "obok" if self.out_next.isChecked() else "folder"
        self.cfg["out"]["folder"] = self.folder_edit.text()
        self.cfg["out"]["keep_date"] = self.keep_date.isChecked()
        save_cfg(self.cfg)

    # ---------- podgląd
    def preview(self):
        rows = self.sel_rows() or ([0] if self.jobs else [])
        if not rows:
            QMessageBox.information(self, APP_NAME, "Najpierw dodaj film.")
            return
        j = self.jobs[rows[0]]
        if j.prof["codec"] == "copy":
            QMessageBox.information(self, APP_NAME, "Przy kodeku „Bez kodowania” nie da się rozmywać twarzy.")
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.holder.get()
        except Exception as e:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, APP_NAME, f"Nie udało się wczytać wykrywacza twarzy:\n{e}")
            return
        QApplication.restoreOverrideCursor()
        PreviewDialog(self, j, self.holder).exec()
        self.update_row(self.jobs.index(j))
        self.show_settings()

    # ---------- przycinanie i łączenie
    def trim(self):
        rows = self.sel_rows()
        if len(rows) != 1:
            QMessageBox.information(self, APP_NAME, "Zaznacz na liście jeden film do przycięcia.")
            return
        j = self.jobs[rows[0]]
        if j.parts:
            QMessageBox.information(self, APP_NAME, "Połączonego filmu nie da się przyciąć. Przytnij filmy "
                                    "przed połączeniem albo usuń połączony i połącz je jeszcze raz.")
            return
        if j.state == "pracuje":
            return
        d = TrimDialog(self, j)
        if d.exec() == QDialog.Accepted:
            j.start = d.a if d.a > 0.05 else 0.0
            j.end = d.b if d.b < j.info["duration"] - 0.05 else 0.0
            self.touch(j)
            self.update_row(rows[0])
            self.update_estimate()

    def merge(self):
        rows = self.sel_rows()
        if len(rows) < 2:
            QMessageBox.information(self, APP_NAME, "Zaznacz na liście co najmniej dwa filmy "
                                    "(przytrzymaj Ctrl i klikaj), a potem kliknij „Połącz zaznaczone”.")
            return
        jobs = [self.jobs[r] for r in rows]
        if any(j.state == "pracuje" for j in jobs):
            return
        d = MergeDialog(self, jobs)
        if d.exec() != QDialog.Accepted:
            return
        order = d.ordered()
        parts = []
        for j in order:
            parts += j.parts if j.parts else [(j.path, j.info, j.start, j.end)]
        first = order[0]
        m = Job(parts[0][0], parts[0][1], first.prof_name, first.prof, first.blur)
        m.parts = parts
        m.merge_name = re.sub(r'[\\/:*?"<>|]', "_", d.name.text().strip()) or "polaczony"
        for r in reversed(rows):
            del self.jobs[r]
            self.table.removeRow(r)
        self.jobs.append(m)
        self.table.insertRow(self.table.rowCount())
        self.update_row(len(self.jobs) - 1)
        self.table.clearSelection()
        self.table.selectRow(len(self.jobs) - 1)
        self.statusBar().showMessage(f"Połączono {len(parts)} filmy w jeden: {m.merge_name}", 6000)

    # ---------- praca
    def start(self):
        rows = [r for r, j in enumerate(self.jobs) if j.state in ("czeka", "błąd", "przerwane")]
        if not rows:
            QMessageBox.information(self, APP_NAME, "Nie ma filmów do przerobienia. Dodaj filmy do listy.")
            return
        if self.out_folder.isChecked() and not self.folder_edit.text():
            QMessageBox.information(self, APP_NAME, "Wybierz folder na gotowe filmy albo zaznacz „Obok oryginału”.")
            return
        for r in rows:
            j = self.jobs[r]
            j.state, j.status, j.error = "czeka", "Czeka", ""
            self.update_row(r)
        self.done_rows = []
        self.run_rows = rows
        self.worker = Worker(self.jobs, rows, dict(self.cfg["out"]), self.holder)
        self.worker.job_progress.connect(self.on_progress)
        self.worker.job_done.connect(self.on_done)
        self.worker.log.connect(self.add_log)
        self.worker.finished.connect(self.on_finished)
        self.b_start.setEnabled(False)
        self.b_stop.setEnabled(True)
        self.t_start = time.time()
        self.worker.start()

    def stop(self):
        if self.worker and QMessageBox.question(self, APP_NAME, "Zatrzymać konwersję? Bieżący film nie zostanie "
                                                "zapisany.") == QMessageBox.Yes:
            self.worker.cancel.set()

    def on_progress(self, r, phase, frac, txt):
        j = self.jobs[r]
        j.state, j.status = "pracuje", txt
        self.update_row(r)
        i = self.run_rows.index(r)
        tot = (i + frac) / len(self.run_rows)
        self.total.setValue(int(tot * 1000))
        el = time.time() - self.t_start
        left = f"  –  do końca wszystkich ok. {fmt_time(el / tot * (1 - tot))}" if tot > 0.02 and el > 10 else ""
        self.total.setFormat(f"Film {i + 1} z {len(self.run_rows)}  –  {tot * 100:.0f}%{left}")
        self.statusBar().showMessage(f"{os.path.basename(j.path)}: {txt}")

    def on_done(self, r, ok, msg):
        j = self.jobs[r]
        if ok:
            size = os.path.getsize(msg) / 1e9 if os.path.exists(msg) else 0
            j.state, j.status, j.out = "gotowe", f"✔ Gotowe – {os.path.basename(msg)} ({size:.2f} GB)", msg
            if j.report:
                j.status += f" – {len(j.report)} miejsc do sprawdzenia (prawy przycisk)"
        elif msg == "Przerwano":
            j.state, j.status = "przerwane", "Przerwano"
        else:
            j.state, j.status, j.error = "błąd", "✖ Błąd – najedź, żeby zobaczyć", msg
            self.add_log(f"BŁĄD {j.path}:\n{msg}")
        self.update_row(r)

    def on_finished(self):
        self.b_start.setEnabled(True)
        self.b_stop.setEnabled(False)
        ok = sum(1 for r in self.run_rows if self.jobs[r].state == "gotowe")
        bad = sum(1 for r in self.run_rows if self.jobs[r].state == "błąd")
        self.total.setValue(1000 if ok == len(self.run_rows) else self.total.value())
        msg = f"Zakończono: gotowe {ok}" + (f", błędy {bad}" if bad else "") + \
              f"  •  czas {fmt_time(time.time() - self.t_start)}"
        self.total.setFormat(msg)
        self.statusBar().showMessage(msg + "  •  dwuklik na filmie otwiera jego folder")
        cancelled = self.worker.cancel.is_set()
        self.worker = None
        if not cancelled:
            play_chime(self.cfg.get("sound", "dwa"), bad == 0)
            QApplication.alert(self, 0)          # miganie ikony na pasku zadań
        self.update_estimate()
        if self.shutdown.isChecked() and not cancelled and os.name == "nt":
            subprocess.Popen(["shutdown", "/s", "/t", "120", "/c",
                              "Konwerter filmów skończył pracę. Komputer wyłączy się za 2 minuty "
                              "(anulowanie: shutdown /a)."], creationflags=NO_WINDOW)
            box = QMessageBox(self)
            box.setWindowTitle(APP_NAME)
            box.setText("Wszystko gotowe. Komputer wyłączy się za 2 minuty.")
            b = box.addButton("Nie wyłączaj", QMessageBox.RejectRole)
            box.addButton("OK", QMessageBox.AcceptRole)
            box.exec()
            if box.clickedButton() == b:
                subprocess.Popen(["shutdown", "/a"], creationflags=NO_WINDOW)

    def on_gpu_found(self, vendor):
        self.gpu_vendor = vendor          # "" = brak kodera na karcie
        i = self.fields["encoder"].findData("gpu")
        self.fields["encoder"].setItemText(i, f"Karta graficzna {vendor} (dużo szybciej)" if vendor else
                                           "Karta graficzna (niedostępna – zakoduje procesor)")
        self.refresh_labels()

    # ---------- dziennik, aktualizacje, inne
    def add_log(self, s):
        self.logtext.append(f"[{datetime.datetime.now():%H:%M:%S}] {s}")
        self.logtext = self.logtext[-500:]

    def show_log(self):
        d = QDialog(self)
        d.setWindowTitle("Dziennik")
        d.resize(900, 500)
        l = QVBoxLayout(d)
        t = QPlainTextEdit("\n".join(self.logtext) or "(pusto)")
        t.setReadOnly(True)
        l.addWidget(t)
        d.exec()

    def about(self):
        QMessageBox.about(self, APP_NAME,
                          f"<b>{APP_NAME} {app_version()}</b><br><br>"
                          "Konwersja filmów z profilami jakości i automatyczne rozmywanie twarzy.<br>"
                          "Wykrywanie twarzy: SCRFD (InsightFace), kodowanie: FFmpeg.<br><br>"
                          f"Ustawienia: {CFG_DIR}")

    def auto_check_update(self):
        today = datetime.date.today().isoformat()
        if self.cfg.get("auto_update", True) and self.cfg.get("last_update_check") != today:
            self.cfg["last_update_check"] = today
            save_cfg(self.cfg)
            self.updater.check(manual=False)

    def update_found(self, info):
        if self.worker:
            return     # nie przerywamy pracy – zapytamy przy następnym uruchomieniu
        box = QMessageBox(self)
        box.setWindowTitle("Nowa wersja")
        box.setText(f"Dostępna jest nowa wersja programu:\n{info.get('name', '')}\n\nMasz wersję {app_version()}.")
        b_go = box.addButton("Aktualizuj teraz", QMessageBox.AcceptRole)
        box.addButton("Później", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() == b_go:
            save_cfg(self.cfg)
            download_and_install(self, info)

    def closeEvent(self, e):
        if self.worker:
            if QMessageBox.question(self, APP_NAME, "Trwa konwersja. Przerwać i zamknąć program?") != QMessageBox.Yes:
                e.ignore()
                return
            self.worker.cancel.set()
            self.worker.wait(5000)
        try:
            self.cfg["geom"] = bytes(self.saveGeometry().toBase64()).decode("ascii")
        except Exception:
            pass
        save_cfg(self.cfg)
        super().closeEvent(e)


# ---------------------------------------------------------------- wygląd
def dark_palette():
    from PySide6.QtGui import QPalette
    p = QPalette()
    base, alt, text = QColor("#1e2227"), QColor("#262b31"), QColor("#e3e7eb")
    p.setColor(QPalette.Window, QColor("#23272d"))
    p.setColor(QPalette.WindowText, text)
    p.setColor(QPalette.Base, base)
    p.setColor(QPalette.AlternateBase, alt)
    p.setColor(QPalette.ToolTipBase, QColor("#2f353c"))
    p.setColor(QPalette.ToolTipText, text)
    p.setColor(QPalette.Text, text)
    p.setColor(QPalette.Button, QColor("#2c3238"))
    p.setColor(QPalette.ButtonText, text)
    p.setColor(QPalette.BrightText, QColor("#ff6b6b"))
    p.setColor(QPalette.Highlight, QColor("#3b6ea5"))
    p.setColor(QPalette.HighlightedText, QColor("#ffffff"))
    p.setColor(QPalette.Link, QColor("#6fa8ff"))
    p.setColor(QPalette.PlaceholderText, QColor("#7d8791"))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        p.setColor(QPalette.Disabled, role, QColor("#6b737b"))
    return p


def make_icon():
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#2f5597"))
    p.drawRoundedRect(4, 14, 42, 36, 7, 7)
    p.drawPolygon(QPolygon([QPoint(44, 26), QPoint(60, 16), QPoint(60, 48), QPoint(44, 38)]))
    p.setBrush(QColor("#ffffff"))
    p.drawEllipse(15, 22, 20, 20)
    p.setBrush(QColor("#9bb7e0"))
    for x, y in ((19, 27), (26, 27), (19, 33), (26, 33)):
        p.drawRect(x, y, 6, 6)
    p.end()
    return QIcon(pm)


def main():
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("bari12pl.KonwerterFilmow")
        except Exception:
            pass
    app = QApplication(sys.argv)
    try:
        from PySide6.QtCore import QTranslator, QLibraryInfo, QLocale
        for name in ("qtbase", "qt"):
            tr = QTranslator(app)
            if tr.load(QLocale(QLocale.Polish, QLocale.Poland), name, "_",
                       QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
                app.installTranslator(tr)
                break
    except Exception:
        pass
    app.setApplicationName(APP_NAME)
    app.setStyle("Fusion")
    ico = res_path("ikona.ico")
    app.setWindowIcon(QIcon(ico) if ico else make_icon())
    app.setPalette(dark_palette())
    w = MainWindow()
    w.show()
    if len(sys.argv) > 1:
        w.add_files([a for a in sys.argv[1:] if os.path.isfile(a)])
    sys.exit(app.exec())


if __name__ == "__main__":
    main()

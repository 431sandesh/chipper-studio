"""Chipper Studio - face tracking for the facecam box.

"face":    the facecam window follows the streamer's face when they lean or move inside their webcam.
"speaker": two people on camera - the window moves to whoever is talking (mouth movement), and holds a
           moment before switching so it doesn't flicker.

The result is a list of camera keyframes [time, x, y] (top-left of the crop as fractions of the frame, times in the
clip's source video). The renderer already slides the crop smoothly between keyframes, so nothing else changes.
Uses Google's MediaPipe face landmarker on the processor (about 4-10 s per clip). Installs itself the first time.
"""
import os
import subprocess
import sys
import threading
import time
import urllib.request

MODEL_URL = ("https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/"
             "face_landmarker.task")
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
FPS = 6                 # how many frames a second are looked at
FACE_Y = 0.42           # where the face sits in the window (0 = top, 1 = bottom)


class FaceTracker:
    def __init__(self, folder, log=print):
        self.folder = folder
        self.model = os.path.join(folder, "face_landmarker.task")
        self.log = log
        self.state = "checking"           # checking | installing | ready | missing
        self.error = ""
        self.lock = threading.Lock()

    def _lib(self):
        try:
            import mediapipe  # noqa: F401
            import numpy  # noqa: F401
            return True
        except Exception:  # noqa: BLE001
            return False

    def available(self):
        return self.state == "ready"

    def setup(self):
        """Add MediaPipe and its small face model once (background, at start)."""
        with self.lock:
            try:
                if not self._lib():
                    self.state = "installing"
                    self.log("face tracking: adding MediaPipe (one time, about 60 MB)...")
                    r = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "mediapipe"],
                                       capture_output=True, text=True, timeout=1800, creationflags=NOWIN)
                    if r.returncode != 0 or not self._lib():
                        raise RuntimeError((r.stderr or r.stdout or "pip failed").strip()[-200:])
                if not os.path.isfile(self.model) or os.path.getsize(self.model) < 1_000_000:
                    os.makedirs(self.folder, exist_ok=True)
                    tmp = self.model + ".part"
                    with urllib.request.urlopen(MODEL_URL, timeout=120) as r, open(tmp, "wb") as f:
                        f.write(r.read())
                    os.replace(tmp, self.model)
                self.state, self.error = "ready", ""
            except Exception as e:  # noqa: BLE001
                self.state, self.error = "missing", str(e)[:200]
                self.log(f"face tracking is not available: {self.error}")

    # ------------------------------------------------------------------ tracking
    def keys(self, video, cam, mode, sw, sh, ffmpeg="ffmpeg"):
        """Camera keyframes for the facecam box `cam` ([x, y, w, h] fractions) over the whole video file."""
        if not self.available():
            return []
        import mediapipe as mp
        import numpy as np
        from mediapipe.tasks import python as mpt
        from mediapipe.tasks.python import vision

        x, y, w, h = cam
        m = 1.0 if mode == "face" else 2.2           # how far around the box to look for faces
        rx0, ry0 = max(0.0, x - w * m), max(0.0, y - h * m)
        rx1, ry1 = min(1.0, x + w * (1 + m)), min(1.0, y + h * (1 + m))
        px, py = int(rx0 * sw) // 2 * 2, int(ry0 * sh) // 2 * 2
        pw, ph = max(32, int((rx1 - rx0) * sw) // 2 * 2), max(32, int((ry1 - ry0) * sh) // 2 * 2)
        ow = min(640, pw) // 2 * 2
        oh = max(2, int(ph * ow / pw) // 2 * 2)
        cmd = [ffmpeg, "-v", "error", "-i", video, "-an", "-vf",
               f"crop={pw}:{ph}:{px}:{py},scale={ow}:{oh},fps={FPS}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NOWIN)
        opts = vision.FaceLandmarkerOptions(base_options=mpt.BaseOptions(model_asset_path=self.model),
                                            running_mode=vision.RunningMode.VIDEO,
                                            num_faces=1 if mode == "face" else 3,
                                            min_face_detection_confidence=0.4, min_tracking_confidence=0.4)
        frames = []          # per sample: list of faces (cx, cy, size, mouth) in whole-frame fractions
        size = ow * oh * 3
        with vision.FaceLandmarker.create_from_options(opts) as lm:
            i = 0
            while True:
                buf = proc.stdout.read(size)
                if len(buf) < size:
                    break
                img = mp.Image(image_format=mp.ImageFormat.SRGB, data=np.frombuffer(buf, np.uint8).reshape(oh, ow, 3))
                res = lm.detect_for_video(img, int(i * 1000 / FPS))
                faces = []
                for pts in res.face_landmarks or []:
                    xs, ys = [p.x for p in pts], [p.y for p in pts]
                    fh = max(1e-3, abs(pts[152].y - pts[10].y))
                    faces.append((rx0 + (min(xs) + max(xs)) / 2 * (rx1 - rx0), ry0 + (min(ys) + max(ys)) / 2 * (ry1 - ry0),
                                  (max(xs) - min(xs)) * (rx1 - rx0), abs(pts[14].y - pts[13].y) / fh))
                frames.append(faces)
                i += 1
        proc.wait(timeout=30)
        if not frames:
            return []
        centers = self._face_path(frames) if mode == "face" else self._speaker_path(frames)
        return self._to_keys(centers, w, h)

    @staticmethod
    def _face_path(frames):
        """The streamer's face centre per sample (the face closest to where it was), None when no face."""
        out, last = [], None
        for faces in frames:
            if not faces:
                out.append(None)
                continue
            f = max(faces, key=lambda a: a[2]) if last is None else min(faces, key=lambda a: (a[0] - last[0]) ** 2 + (a[1] - last[1]) ** 2)
            last = f
            out.append((f[0], f[1], False))
        return out

    @staticmethod
    def _speaker_path(frames):
        """Two people: follow whoever's mouth is moving. Holds 1.5 s after a switch, needs 0.5 s of clear talking."""
        tracks = []           # [{"c": (x, y), "mouth": [..]}]
        out, active, since, want, want_since = [], None, -99, None, 0
        win = int(FPS * 0.8)
        for i, faces in enumerate(frames):
            t = i / FPS
            seen = set()
            for f in sorted(faces, key=lambda a: -a[2])[:3]:
                best = min(range(len(tracks)), key=lambda k: (tracks[k]["c"][0] - f[0]) ** 2 + (tracks[k]["c"][1] - f[1]) ** 2,
                           default=None)
                if best is None or best in seen or ((tracks[best]["c"][0] - f[0]) ** 2 + (tracks[best]["c"][1] - f[1]) ** 2) > 0.02:
                    if len(tracks) >= 3:
                        continue
                    tracks.append({"c": (f[0], f[1]), "mouth": []})
                    best = len(tracks) - 1
                seen.add(best)
                tracks[best]["c"] = (f[0], f[1])
                tracks[best]["mouth"].append(f[3])
                tracks[best]["seen"] = t
            for k, tr in enumerate(tracks):
                if k not in seen:
                    tr["mouth"].append(tr["mouth"][-1] if tr["mouth"] else 0.0)
            score = []
            for k, tr in enumerate(tracks):
                mo = tr["mouth"][-win:]
                avg = sum(mo) / len(mo) if mo else 0
                score.append((sum((a - avg) ** 2 for a in mo) / max(1, len(mo))) ** 0.5 if t - tr.get("seen", -9) < 1 else 0)
            if not tracks:
                out.append(None)
                continue
            top = max(range(len(tracks)), key=lambda k: score[k])
            if active is None:
                active, since = top, t
            elif top != active and score[top] > 0.008 and score[top] > score[active] * 1.5:
                if want != top:
                    want, want_since = top, t
                if t - want_since >= 0.5 and t - since >= 1.5:
                    # we're working on a recording, so we can look back: switch when they started talking
                    j0 = max(int(round((want_since - 0.4) * FPS)), int(round(since * FPS)) + 1, 1)
                    c = tracks[top]["c"]
                    for j in range(j0, i):
                        out[j] = (c[0], c[1], j == j0)
                    active, since, want = top, j0 / FPS, None
                    out.append((c[0], c[1], False))
                    continue
            else:
                want = None
            c = tracks[active]["c"]
            out.append((c[0], c[1], False))
        return out

    @staticmethod
    def _to_keys(centers, w, h):
        """Smooth the path and keep only the keyframes needed. A speaker switch is a quick 0.3 s slide."""
        keys, sx, sy, lastk = [], None, None, None
        place = lambda cx, cy: (round(min(max(cx - w / 2, 0), 1 - w), 4), round(min(max(cy - FACE_Y * h, 0), 1 - h), 4))
        for i, c in enumerate(centers):
            t = round(i / FPS, 2)
            if c is None:
                continue
            cx, cy, switch = c
            if sx is None or switch:
                if switch and lastk:
                    keys.append([t, lastk[1], lastk[2]])
                    t = round(t + 0.3, 2)
                sx, sy = cx, cy
            else:
                sx, sy = sx + (cx - sx) * 0.35, sy + (cy - sy) * 0.35
            px, py = place(sx, sy)
            if lastk is None or switch or ((abs(px - lastk[1]) > w * 0.12 or abs(py - lastk[2]) > h * 0.12) and t - lastk[0] >= 0.5):
                lastk = [t, px, py]
                keys.append(lastk)
        if len(keys) > 80:          # keep the render filter small: thin evenly
            step = len(keys) / 80
            keys = [keys[int(k * step)] for k in range(80)]
        return keys

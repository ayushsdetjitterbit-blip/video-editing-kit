"""Hand-gesture effects: track the fingertips (MediaPipe HandLandmarker) and draw soft light trails and sparkles that follow them while the speaker gestures.
Only the hands are touched: tips that are near the face (upper half of the frame) are skipped, so the face is never covered."""
import os, json, subprocess, numpy as np, cv2

def _c(v): return tuple(float(x) for x in v)
def _p(v): return (int(v[0]), int(v[1]))
from .util import log, run

TASK_URL = "https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task"
TIPS = [4, 8, 12, 16, 20]                 # thumb, index, middle, ring, pinky tips
COLORS = [(255, 159, 10), (64, 156, 255), (191, 90, 242), (64, 156, 255), (255, 159, 10)]     # RGB: orange, blue, violet, green, pink (Apple system colours)

def _model():
    from .picture import ensure_file
    return ensure_file("hand_landmarker.task", TASK_URL)

def track(src, w, h, fps, out_json):
    """-> per frame: list of hands, each a list of 5 (x, y) fingertip positions in pixels (or [] when no hand)."""
    import mediapipe as mp
    from mediapipe.tasks import python as mpt
    from mediapipe.tasks.python import vision
    opts = vision.HandLandmarkerOptions(base_options=mpt.BaseOptions(model_asset_path=_model()), running_mode=vision.RunningMode.VIDEO, num_hands=2,
                                        min_hand_detection_confidence=0.35, min_hand_presence_confidence=0.35, min_tracking_confidence=0.35)
    lm = vision.HandLandmarker.create_from_options(opts); FS = w * h * 3; res = []
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-i", src, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE, bufsize=FS * 2); i = 0
    while True:
        b = p.stdout.read(FS)
        if len(b) < FS: break
        img = mp.Image(image_format=mp.ImageFormat.SRGB, data=np.frombuffer(b, np.uint8).reshape(h, w, 3).copy())
        r = lm.detect_for_video(img, int(i * 1000 / fps)); hs = []
        for hand in r.hand_landmarks: hs.append([(hand[k].x * w, hand[k].y * h) for k in TIPS])
        res.append(hs); i += 1
    json.dump(res, open(out_json, "w")); log(f"hands: {sum(1 for x in res if x)}/{len(res)} frames with a hand"); return res

def _assign(tracks, hands):
    """Keep identity of each hand over time: match by nearest wrist-ish centroid."""
    out = [None] * 2
    cents = [np.mean(h, 0) for h in hands]
    for k, c in enumerate(cents):
        d = [np.linalg.norm(c - t["c"]) if t is not None else 1e9 for t in tracks]
        j = int(np.argmin(d)); 
        if d[j] > 260 and None in tracks: j = tracks.index(None)
        if out[j] is None: out[j] = (hands[k], c)
    return out

def smooth_tracks(res, n, w, h, hold=4, alpha=0.55):
    """Fingertip positions per frame/hand/finger with gaps up to `hold` frames filled and light smoothing. -> array [n, 2, 5, 2] and visibility [n, 2]"""
    P = np.full((n, 2, 5, 2), np.nan, np.float32); tracks = [None, None]
    for i in range(n):
        hs = res[i] if i < len(res) else []
        if hs:
            a = _assign([None if t is None else {"c": t["c"]} for t in tracks], hs)
            for j in range(2):
                if a[j] is not None: P[i, j] = np.array(a[j][0], np.float32); tracks[j] = {"c": a[j][1], "i": i}
        for j in range(2):
            if tracks[j] is not None and i - tracks[j]["i"] > 20: tracks[j] = None
    V = np.zeros((n, 2), np.float32)
    for j in range(2):
        last = -99
        for i in range(n):
            if not np.isnan(P[i, j, 0, 0]): last = i
            elif i - last <= hold and last >= 0: P[i, j] = P[last, j]
        for i in range(n): V[i, j] = 0.0 if np.isnan(P[i, j, 0, 0]) else 1.0
        for f in range(5):
            for c in range(2):
                v = P[:, j, f, c].copy(); ok = ~np.isnan(v)
                if ok.sum() > 3: v[~ok] = np.interp(np.flatnonzero(~ok), np.flatnonzero(ok), v[ok]); 
                s = v.copy()
                for i in range(1, n): s[i] = alpha * v[i] + (1 - alpha) * s[i - 1]
                s[~ok] = np.nan; P[:, j, f, c] = s
    return P, V

class Fx:
    def __init__(self, P, V, w, h, fps, ymin=0.5, trail=22):
        self.P, self.V, self.w, self.h, self.fps, self.ymin, self.trail = P, V, w, h, fps, ymin, trail
        n = len(P); sp = np.zeros((n, 2), np.float32)               # hand speed (px/frame, index tip): the effect shows while the hand moves
        for j in range(2):
            d = np.linalg.norm(np.diff(P[:, j, 1], axis=0, prepend=P[:1, j, 1]), axis=1); d = np.nan_to_num(d)
            sp[:, j] = np.convolve(d, np.ones(7) / 7, "same")
        self.act = np.clip((sp - 2.0) / 8.0, 0, 1) * V               # 0..1 intensity
        for j in range(2): self.act[:, j] = np.convolve(self.act[:, j], np.ones(9) / 9, "same")
        self.rng = np.random.RandomState(7); self.sparks = []

    def draw(self, i, frame):
        h, w = self.h, self.w; lay = np.zeros((h // 2, w // 2, 3), np.float32); core = np.zeros((h // 2, w // 2, 3), np.float32)
        for j in range(2):
            a = float(self.act[i, j])
            if a < 0.05: continue
            for f in (0, 1, 2, 3):
                col = np.array(COLORS[f], np.float32)
                pts = [self.P[k, j, f] for k in range(max(0, i - self.trail), i + 1)]
                pts = [p for p in pts if not np.isnan(p[0]) and p[1] > self.ymin * h]
                if len(pts) < 2: continue
                for q in range(1, len(pts)):
                    t = q / len(pts); r = 2 + 9 * t; al = a * t ** 1.6
                    p0 = (pts[q - 1] / 2).astype(int); p1 = (pts[q] / 2).astype(int)
                    cv2.line(lay, _p(p0), _p(p1), _c(col * al), max(1, int(r)), cv2.LINE_AA)
                tip = (pts[-1] / 2).astype(int); cv2.circle(core, _p(tip), 5, _c(np.array([255, 255, 255], np.float32) * a), -1, cv2.LINE_AA)
                if self.rng.rand() < 0.35 * a:                                                       # sparkle drifting off the tip
                    ang = self.rng.rand() * 6.283; sp = 1 + self.rng.rand() * 3
                    self.sparks.append([pts[-1][0], pts[-1][1], np.cos(ang) * sp, np.sin(ang) * sp - 1.5, 0, 14 + int(self.rng.rand() * 10), col])
        for s in self.sparks:
            s[0] += s[2]; s[1] += s[3]; s[3] += 0.12; s[4] += 1; t = s[4] / s[5]
            if t < 1 and s[1] > self.ymin * h:
                c = (int(s[0] / 2), int(s[1] / 2)); al = (1 - t); r = max(1, int(4 * (1 - t)) + 1)
                cv2.circle(core, c, r, _c(s[6] * al + 255 * al * 0.5), -1, cv2.LINE_AA)
        self.sparks = [s for s in self.sparks if s[4] < s[5]]
        glow = cv2.GaussianBlur(lay, (0, 0), 7); body = cv2.GaussianBlur(lay, (0, 0), 1.6); cr = cv2.GaussianBlur(core, (0, 0), 1.2)
        fx = np.clip(glow * 1.1 + body * 0.9 + cr * 1.0, 0, 255); fx = cv2.resize(fx, (w, h), interpolation=cv2.INTER_LINEAR)
        fx = fx[..., ::-1]                                                                            # RGB -> BGR
        F = frame.astype(np.float32); return (255 - (255 - F) * (255 - fx) / 255).clip(0, 255).astype(np.uint8)       # screen blend: only adds light

def apply(src, dst, tracks_json, w, h, fps, n):
    res = json.load(open(tracks_json)); P, V = smooth_tracks(res, n, w, h); fx = Fx(P, V, w, h, fps); FS = w * h * 3
    g = subprocess.Popen(["ffmpeg", "-v", "error", "-i", src, "-f", "rawvideo", "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE, bufsize=FS * 2)
    e = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-", "-c:v", "libx264", "-crf", "13",
                          "-preset", "medium", "-pix_fmt", "yuv420p", "-g", str(int(fps)), "-movflags", "+faststart", dst], stdin=subprocess.PIPE); i = 0
    while True:
        b = g.stdout.read(FS)
        if len(b) < FS: break
        e.stdin.write(fx.draw(i, np.frombuffer(b, np.uint8).reshape(h, w, 3)).tobytes()); i += 1
    e.stdin.close(); e.wait(); log(f"gesture effects: {i} frames")

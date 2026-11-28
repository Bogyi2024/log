import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Callable

import cv2
import numpy as np
import requests
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont, ImageStat

# --- Configuration ---
PROJECT_DIR = Path(__file__).resolve().parent
TEMP_DIR = PROJECT_DIR / "temp_frames"
PREVIEW_PATH = PROJECT_DIR / "preview.jpg"
GRID_PREVIEW_PATH = PROJECT_DIR / "last_grid.jpg"
DEFAULT_CFG_TEMPLATE = PROJECT_DIR / "general.cfg"
KEYS_FILE = PROJECT_DIR / "gemini_keys.txt"

DEFAULT_ENGINE = "rapidocr"
DEFAULT_POSITION = "bottom+mirror"  # "bottom+mirror", "bottom", "auto", "both", "top"
DEFAULT_MODEL = "gemini-2.5-flash"
AVAILABLE_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-pro",
    "gemini-3-flash-preview",
    "gemini-3.5-flash-lite",
]

GRID_COLS = 4
GRID_ROWS = 4
DEFAULT_FRAMES_PER_ROUND = 20
DEFAULT_MAX_ROUNDS = 6
DEFAULT_CONFIRM_HITS = 2
DEFAULT_MIN_CONFIDENCE = 0.75
DEFAULT_RESIZE_WIDTH = 640
GRID_TILE_WIDTH = 400
FFMPEG_WORKERS = 6
Y_CONSISTENCY_TOL = 75
Y_TOP_PAD_RAPIDOCR = 3         # DBNet already unclips around text; keep top line tight
Y_BOT_PAD_RAPIDOCR = 6
Y_TOP_PAD_VLM = 12             # VLM boxes hug ink tightly; small safety margin for Burmese diacritics
Y_BOT_PAD_VLM = 12

load_dotenv(PROJECT_DIR / ".env")

_RAPID_OCR_LOCK = threading.Lock()
_RAPID_OCR_INSTANCE = None


def get_rapid_ocr():
    """Lazy-load RapidOCR ONNX engine once and reuse across runs."""
    global _RAPID_OCR_INSTANCE
    with _RAPID_OCR_LOCK:
        if _RAPID_OCR_INSTANCE is None:
            from rapidocr_onnxruntime import RapidOCR
            _RAPID_OCR_INSTANCE = RapidOCR()
        return _RAPID_OCR_INSTANCE


@dataclass
class SubtitleHit:
    frame_path: Path
    timestamp: float
    box: list[int]  # [ymin, xmin, ymax, xmax] (0-1000)
    line_count: int
    confidence: float
    text_color_hint: str
    border_color_hint: str
    has_border: bool


def parse_api_keys(raw_text: str) -> list[str]:
    keys: list[str] = []
    for line in raw_text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        for token in re.split(r"[,\s;]+", line):
            k = token.strip().strip('"').strip("'")
            if k and k not in keys:
                keys.append(k)
    return keys


def load_saved_gemini_keys() -> list[str]:
    keys: list[str] = []
    if KEYS_FILE.exists():
        keys.extend(parse_api_keys(KEYS_FILE.read_text(encoding="utf-8-sig")))
    env_multi = os.getenv("GEMINI_API_KEYS", "")
    env_single = os.getenv("GEMINI_API_KEY", "")
    for k in parse_api_keys(env_multi + "\n" + env_single):
        if k not in keys:
            keys.append(k)
    return keys


def save_gemini_keys(keys: list[str]) -> Path:
    header = "# Gemini API keys (one per line; lines starting with # are ignored)\n"
    body = "\n".join(keys) + ("\n" if keys else "")
    KEYS_FILE.write_text(header + body, encoding="utf-8")
    return KEYS_FILE


def mask_key(key: str) -> str:
    return "***" if len(key) <= 10 else f"{key[:6]}...{key[-4:]}"


class GeminiKeyPool:
    def __init__(self, keys: list[str], stop_event: threading.Event | None = None) -> None:
        if not keys:
            raise RuntimeError(f"No Gemini API keys found. Add keys to {KEYS_FILE} or GUI.")
        self.keys = list(keys)
        self._stop_event = stop_event
        self._lock = threading.Lock()
        self._cursor = 0
        self._cooldown_until: dict[int, float] = {i: 0.0 for i in range(len(self.keys))}
        self._dead: set[int] = set()

    def total_keys(self) -> int:
        return len(self.keys)

    def alive_count(self) -> int:
        with self._lock:
            return len(self.keys) - len(self._dead)

    def acquire(self, log_fn: Callable[[str], None] | None = None) -> tuple[int, str] | None:
        while True:
            if self._stop_event and self._stop_event.is_set():
                return None
            wait_s = 0.0
            with self._lock:
                n = len(self.keys)
                if len(self._dead) >= n:
                    raise RuntimeError("All provided Gemini API keys are invalid or disabled.")
                now = time.monotonic()
                for step in range(n):
                    idx = (self._cursor + step) % n
                    if idx in self._dead:
                        continue
                    if now >= self._cooldown_until[idx]:
                        self._cursor = (idx + 1) % n
                        return idx, self.keys[idx]
                soonest = min(self._cooldown_until[i] for i in range(n) if i not in self._dead)
                wait_s = max(0.5, soonest - now + 0.25)
            if log_fn and wait_s >= 1.0:
                log_fn(f"  [KeyPool] All {self.alive_count()} key(s) cooling down; waiting {wait_s:.1f}s...")
            self._interruptible_sleep(min(wait_s, 65.0))

    def mark_cooldown(self, idx: int, seconds: float) -> None:
        with self._lock:
            self._cooldown_until[idx] = max(self._cooldown_until[idx], time.monotonic() + max(seconds, 5.0))

    def mark_dead(self, idx: int) -> None:
        with self._lock:
            self._dead.add(idx)

    def _interruptible_sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self._stop_event and self._stop_event.is_set():
                return
            time.sleep(min(0.25, end - time.monotonic()))


def get_video_info(video_path: str) -> tuple[float, int, int]:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration",
        "-of", "json", video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    return float(data["format"]["duration"]), int(data["streams"][0]["width"]), int(data["streams"][0]["height"])


def get_round_offset(round_idx: int, step: float) -> float:
    if round_idx == 0:
        return 0.0
    n, factor, frac = round_idx, 0.5, 0.0
    while n > 0:
        frac += factor * (n % 2)
        n //= 2
        factor /= 2.0
    return frac * step


def order_middle_out(items: list) -> list:
    n = len(items)
    if n <= 2:
        return list(items)
    mid = (n - 1) / 2.0
    return [items[i] for i in sorted(range(n), key=lambda i: (abs(i - mid), i))]


def _extract_single_frame(video_path: str, ts: float, out_path: Path, resize_width: int) -> tuple[Path, float] | None:
    cmd = [
        "ffmpeg", "-y", "-noaccurate_seek", "-ss", f"{ts:.2f}",
        "-i", video_path, "-frames:v", "1",
        "-vf", f"scale={resize_width}:-1", "-q:v", "5", str(out_path),
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return (out_path, ts) if out_path.exists() else None


def extract_frames(
    video_path: str, duration: float, round_idx: int, count: int,
    resize_width: int, middle_out: bool = False, ffmpeg_workers: int = FFMPEG_WORKERS,
) -> list[tuple[Path, float]]:
    round_dir = TEMP_DIR / f"round_{round_idx}"
    round_dir.mkdir(parents=True, exist_ok=True)
    start_t = duration * 0.06
    end_t = duration * 0.94
    span = max(end_t - start_t, 1.0)
    step = span / (count + 1)
    offset = get_round_offset(round_idx, step)

    tasks = [
        (i, min(max(start_t + i * step - offset, 0.5), max(duration - 0.5, 0.5)), round_dir / f"frame_{i:02d}.jpg")
        for i in range(1, count + 1)
    ]
    extracted: dict[int, tuple[Path, float]] = {}
    with ThreadPoolExecutor(max_workers=min(ffmpeg_workers, max(1, len(tasks)))) as pool:
        fmap = {pool.submit(_extract_single_frame, video_path, ts, p, resize_width): i for i, ts, p in tasks}
        for fut, idx in fmap.items():
            res = fut.result()
            if res is not None:
                extracted[idx] = res
    ordered = [extracted[i] for i in sorted(extracted.keys())]
    return order_middle_out(ordered) if middle_out else ordered


def extract_fullres_frame(video_path: str, timestamp: float, out_path: Path) -> Path | None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-ss", f"{timestamp:.2f}", "-i", video_path, "-frames:v", "1", str(out_path)]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return out_path if out_path.exists() else None


def is_blank_or_dark(img_path: Path) -> bool:
    with Image.open(img_path).convert("L") as img:
        stat = ImageStat.Stat(img)
        return stat.mean[0] < 10 or stat.stddev[0] < 7


def _load_badge_font(size: int = 24) -> ImageFont.ImageFont:
    for name in ("arialbd.ttf", "segoeui.ttf", "arial.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def build_numbered_grid(
    frames: list[tuple[Path, float]], out_path: Path,
    cols: int = GRID_COLS, rows: int = GRID_ROWS, tile_w: int = GRID_TILE_WIDTH,
) -> Path:
    with Image.open(frames[0][0]) as sample:
        sw, sh = sample.size
    tile_h = max(120, int(round(tile_w * (sh / max(sw, 1)))))
    pad = 4
    canvas = Image.new("RGB", (cols * tile_w + (cols + 1) * pad, rows * tile_h + (rows + 1) * pad), (25, 25, 35))
    draw = ImageDraw.Draw(canvas)
    font = _load_badge_font(26)
    for idx, (frame_path, _) in enumerate(frames[: cols * rows]):
        r, c = divmod(idx, cols)
        x, y = pad + c * (tile_w + pad), pad + r * (tile_h + pad)
        with Image.open(frame_path).convert("RGB") as im:
            tile = im.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
        canvas.paste(tile, (x, y))
        label = str(idx + 1)
        badge_w = 46 if idx + 1 >= 10 else 34
        draw.rectangle([x + 2, y + 2, x + 2 + badge_w, y + 36], fill=(0, 0, 0), outline=(255, 214, 10), width=2)
        draw.text((x + 9, y + 5), label, fill=(255, 214, 10), font=font)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="JPEG", quality=82)
    return out_path


def build_stacked_pair(
    frames: list[tuple[Path, float]], out_path: Path, target_width: int = 640,
) -> tuple[Path, list[tuple[int, int, int]]]:
    tiles = []
    for frame_path, _ in frames:
        with Image.open(frame_path).convert("RGB") as im:
            w, h = im.size
            new_h = max(120, int(round(target_width * (h / max(w, 1)))))
            tiles.append(im.resize((target_width, new_h), Image.Resampling.LANCZOS))
    gap = 6
    total_h = sum(t.height for t in tiles) + gap * (len(tiles) - 1)
    canvas = Image.new("RGB", (target_width, total_h), (255, 214, 10))
    draw = ImageDraw.Draw(canvas)
    font = _load_badge_font(22)
    layout: list[tuple[int, int, int]] = []
    y = 0
    for idx, tile in enumerate(tiles):
        canvas.paste(tile, (0, y))
        draw.rectangle([2, y + 2, 42, y + 32], fill=(0, 0, 0), outline=(255, 214, 10), width=2)
        draw.text((8, y + 4), f"F{idx}", fill=(255, 214, 10), font=font)
        layout.append((y, tile.height, tile.width))
        y += tile.height + gap
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="JPEG", quality=80)
    return out_path, layout


def encode_image_b64(img_path: Path, quality: int = 80) -> str:
    with Image.open(img_path) as img:
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        return base64.b64encode(buf.getvalue()).decode("utf-8")


def _run_rapidocr_det(ocr_engine, roi_in):
    """Version-proof RapidOCR text detection (supports text_det, text_detector, and callable fallback)."""
    det_fn = getattr(ocr_engine, "text_det", None) or getattr(ocr_engine, "text_detector", None)
    if callable(det_fn):
        out = det_fn(roi_in)
        if hasattr(out, "boxes"):
            return out.boxes
        if isinstance(out, tuple) and len(out) >= 1:
            return out[0]
        return out

    # Fallback: call RapidOCR directly with detection only
    res, _ = ocr_engine(roi_in, use_det=True, use_cls=False, use_rec=False)
    if not res:
        return None
    # Normalize: res may be list of polygons OR list of [polygon, text, score]
    boxes = []
    for item in res:
        if isinstance(item, (list, tuple)) and len(item) >= 1 and isinstance(item[0], (list, tuple)) and len(item[0]) == 4 and isinstance(item[0][0], (list, tuple)):
            boxes.append(item[0])
        else:
            boxes.append(item)
    return boxes


def _detect_band_with_rapidocr(
    img: np.ndarray,
    ocr_engine,
    y_start_frac: float,
    y_end_frac: float,
    region_name: str,
) -> dict:
    """Run DBNet text_detector on a horizontal band (top or bottom) and return best centered subtitle stack."""
    full_h, full_w = img.shape[:2]
    y_offset = int(round(full_h * y_start_frac))
    y_end = int(round(full_h * y_end_frac))
    roi = img[y_offset:y_end, :]
    if roi.size == 0:
        return {"found": False, "line_count": 0, "confidence": 0.0, "region": region_name}

    scale = 1.0
    if roi.shape[0] < 220:
        scale = 220.0 / max(roi.shape[0], 1)
        roi_in = cv2.resize(roi, (int(round(roi.shape[1] * scale)), 220), interpolation=cv2.INTER_CUBIC)
    else:
        roi_in = roi

    dt_boxes = _run_rapidocr_det(ocr_engine, roi_in)
    if dt_boxes is None or len(dt_boxes) == 0:
        return {"found": False, "line_count": 0, "confidence": 0.0, "region": region_name}

    rect_boxes: list[tuple[float, float, float, float]] = []
    for poly in dt_boxes:
        pts = np.asarray(poly, dtype=np.float64) / scale
        xs = pts[:, 0]
        ys = pts[:, 1] + y_offset
        x0, x1 = float(np.min(xs)) / full_w * 1000.0, float(np.max(xs)) / full_w * 1000.0
        y0, y1 = float(np.min(ys)) / full_h * 1000.0, float(np.max(ys)) / full_h * 1000.0
        bw, bh = x1 - x0, y1 - y0
        cx = (x0 + x1) / 2.0

        # Reject tiny noise, huge non-text blocks, and off-center corner logos/watermarks
        if bh < 34.0 or bh > 175.0 or bw < 45.0:
            continue
        if (cx < 220.0 or cx > 780.0) and not (x0 < 480.0 and x1 > 520.0):
            continue
        rect_boxes.append((y0, x0, y1, x1))

    if not rect_boxes:
        return {"found": False, "line_count": 0, "confidence": 0.0, "region": region_name}

    # Merge fragments on the SAME horizontal line
    rect_boxes.sort(key=lambda b: (b[0] + b[2]) / 2.0)
    lines: list[list[float]] = []
    for y0, x0, y1, x1 in rect_boxes:
        yc, bh = (y0 + y1) / 2.0, y1 - y0
        merged = False
        for ln in lines:
            lyc, lh = (ln[0] + ln[2]) / 2.0, ln[2] - ln[0]
            overlap_y = min(y1, ln[2]) - max(y0, ln[0])
            if abs(yc - lyc) <= 0.65 * max(bh, lh) or overlap_y >= 0.45 * min(bh, lh):
                ln[0] = min(ln[0], y0)
                ln[1] = min(ln[1], x0)
                ln[2] = max(ln[2], y1)
                ln[3] = max(ln[3], x1)
                merged = True
                break
        if not merged:
            lines.append([y0, x0, y1, x1])

    # Keep only horizontally centered subtitle-like lines
    sub_lines: list[list[float]] = []
    for ln in lines:
        bw = ln[3] - ln[1]
        bh = ln[2] - ln[0]
        cx = (ln[1] + ln[3]) / 2.0
        spans_center = ln[1] <= 480.0 and ln[3] >= 520.0
        if bw >= 95.0 and bh >= 38.0 and (320.0 <= cx <= 680.0 or spans_center):
            sub_lines.append(ln)

    if not sub_lines:
        return {"found": False, "line_count": 0, "confidence": 0.0, "region": region_name}

    # Group vertically adjacent lines into stacks
    sub_lines.sort(key=lambda ln: ln[0])
    stacks: list[list[list[float]]] = [[sub_lines[0]]]
    for ln in sub_lines[1:]:
        prev = stacks[-1][-1]
        h_prev, h_curr = prev[2] - prev[0], ln[2] - ln[0]
        avg_h = (h_prev + h_curr) / 2.0
        gap = ln[0] - prev[2]
        cx_prev, cx_curr = (prev[1] + prev[3]) / 2.0, (ln[1] + ln[3]) / 2.0
        horiz_overlap = min(prev[3], ln[3]) - max(prev[1], ln[1])
        similar_height = (min(h_prev, h_curr) / max(h_prev, h_curr)) >= 0.50

        if (
            similar_height
            and -18.0 <= gap <= max(avg_h * 1.05, 58.0)
            and abs(cx_prev - cx_curr) <= 180.0
            and horiz_overlap > 20.0
        ):
            stacks[-1].append(ln)
        else:
            stacks.append([ln])

    if region_name == "top":
        best_stack = max(stacks, key=lambda st: (len(st), -min(ln[0] for ln in st), max(ln[3] - ln[1] for ln in st)))
    else:
        best_stack = max(stacks, key=lambda st: (len(st), max(ln[2] for ln in st), max(ln[3] - ln[1] for ln in st)))

    line_count = len(best_stack)
    ymin = int(np.clip(round(min(ln[0] for ln in best_stack)), 0, 1000))
    xmin = int(np.clip(round(min(ln[1] for ln in best_stack)), 0, 1000))
    ymax = int(np.clip(round(max(ln[2] for ln in best_stack)), 0, 1000))
    xmax = int(np.clip(round(max(ln[3] for ln in best_stack)), 0, 1000))
    total_h = ymax - ymin

    if line_count >= 2 and not (115 <= total_h <= 380):
        line_count = 1

    center_x = (xmin + xmax) / 2.0
    width_norm = xmax - xmin
    if line_count >= 2:
        conf = min(0.98, 0.82 + (0.10 if 380 <= center_x <= 620 else 0.0) + (0.06 if width_norm >= 200 else 0.0))
    else:
        conf = min(0.90, 0.72 + (0.10 if 380 <= center_x <= 620 else 0.0) + (0.06 if width_norm >= 180 else 0.0))

    return {
        "found": True,
        "is_burmese": True,
        "line_count": line_count,
        "confidence": round(conf, 2),
        "box": [ymin, xmin, ymax, xmax],
        "region": region_name,
        "text_color": "",
        "border_color": "",
        "has_border": True,
    }


def detect_2line_with_rapidocr(
    img_path: Path,
    ocr_engine=None,
    bottom_only: bool = False,
    position: str = DEFAULT_POSITION,
) -> dict:
    """
    Fast local DBNet text detection using rapidocr-onnxruntime (text_detector only).
    Supports position='auto' (both bottom and top halves), 'bottom', or 'top'.
    """
    if ocr_engine is None:
        ocr_engine = get_rapid_ocr()

    img = cv2.imread(str(img_path))
    if img is None:
        return {"found": False, "line_count": 0, "confidence": 0.0}

    pos = "bottom" if bottom_only else (position or "auto").lower().strip()
    if pos == "bottom":
        return _detect_band_with_rapidocr(img, ocr_engine, 0.52, 1.0, "bottom")
    if pos == "top":
        return _detect_band_with_rapidocr(img, ocr_engine, 0.0, 0.48, "top")

    # Auto mode: check bottom first (fast path if 2-line found), then top
    bot_res = _detect_band_with_rapidocr(img, ocr_engine, 0.52, 1.0, "bottom")
    if bot_res.get("found") and int(bot_res.get("line_count", 0)) >= 2:
        return bot_res

    top_res = _detect_band_with_rapidocr(img, ocr_engine, 0.0, 0.48, "top")
    if top_res.get("found") and int(top_res.get("line_count", 0)) >= 2:
        return top_res

    if bot_res.get("found") and not top_res.get("found"):
        return bot_res
    if top_res.get("found") and not bot_res.get("found"):
        return top_res
    if bot_res.get("found") and top_res.get("found"):
        # Pick the wider/higher-confidence 1-line subtitle
        bw = bot_res["box"][3] - bot_res["box"][1]
        tw = top_res["box"][3] - top_res["box"][1]
        return top_res if (top_res["confidence"], tw) > (bot_res["confidence"], bw) else bot_res

    return {"found": False, "line_count": 0, "confidence": 0.0}


def _parse_gemini_retry_seconds(resp_text: str) -> float:
    m = re.search(r'"retryDelay"\s*:\s*"([0-9.]+)s"', resp_text)
    if m:
        return float(m.group(1))
    m2 = re.search(r"retry in ([0-9.]+)s", resp_text, re.IGNORECASE)
    if m2:
        return float(m2.group(1))
    return 35.0


def _extract_json_object(text: str) -> dict | None:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.DOTALL)
        return json.loads(m.group(0)) if m else None


def _call_gemini_json(
    key_pool: GeminiKeyPool, model: str, prompt: str, b64_images: list[str],
    max_tokens: int, log_fn: Callable[[str], None] | None = None, max_attempts: int = 8,
) -> dict | None:
    parts: list[dict] = [{"text": prompt}]
    for b64 in b64_images:
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})

    use_thinking_off = "2.5" in model
    attempts = max(max_attempts, key_pool.total_keys() + 2)

    for attempt in range(1, attempts + 1):
        acquired = key_pool.acquire(log_fn=log_fn)
        if acquired is None:
            return None
        key_idx, api_key = acquired
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        gen_cfg: dict = {"temperature": 0, "maxOutputTokens": max_tokens, "responseMimeType": "application/json"}
        if use_thinking_off:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
        payload = {"contents": [{"role": "user", "parts": parts}], "generationConfig": gen_cfg}
        try:
            resp = requests.post(url, params={"key": api_key}, json=payload, timeout=45)
            if resp.status_code == 200:
                cands = resp.json().get("candidates") or []
                if not cands:
                    return None
                text_parts = [
                    p.get("text", "")
                    for p in (cands[0].get("content", {}).get("parts") or [])
                    if isinstance(p, dict) and "text" in p
                ]
                parsed = _extract_json_object("\n".join(text_parts))
                if parsed is not None:
                    return parsed
                continue
            err_text = resp.text[:400]
            if resp.status_code in (429, 503):
                cd = _parse_gemini_retry_seconds(resp.text)
                key_pool.mark_cooldown(key_idx, cd)
                if log_fn:
                    log_fn(f"  [429/503] Key #{key_idx + 1} ({mask_key(api_key)}) cooldown {cd:.0f}s -> switching key...")
                continue
            if resp.status_code == 400 and use_thinking_off and "thinking" in err_text.lower():
                use_thinking_off = False
                continue
            if resp.status_code in (400, 401, 403) and any(
                tok in err_text.lower() for tok in ("api key", "api_key", "permission_denied", "unauthenticated", "expired")
            ):
                key_pool.mark_dead(key_idx)
                if log_fn:
                    log_fn(f"  [Key Disabled] Key #{key_idx + 1} ({mask_key(api_key)}) rejected -> switching key...")
                continue
            if log_fn:
                log_fn(f"  [!] HTTP {resp.status_code} on Key #{key_idx + 1}: {err_text}")
            time.sleep(1.5)
        except requests.RequestException as exc:
            if log_fn:
                log_fn(f"  [!] Network error on Key #{key_idx + 1}: {exc}")
            time.sleep(1.5)
    return None


def scout_grid_for_burmese_2line(
    key_pool: GeminiKeyPool, model: str, grid_path: Path, cell_count: int,
    log_fn: Callable[[str], None] | None = None,
) -> tuple[list[int], list[int]]:
    b64_img = encode_image_b64(grid_path, quality=82)
    prompt = (
        f"This image is a 4x4 grid of {cell_count} video frames. "
        f"Each cell has a yellow number from 1 to {cell_count} in its top-left corner. "
        "Inspect EVERY cell ONLY for hardcoded Burmese (Myanmar script) subtitles. "
        "Ignore English, Chinese, Thai, logos, watermarks, credits, or channel names. "
        "Identify which numbered cells clearly show TWO OR MORE LINES (2+ lines) of Burmese subtitles, "
        "and which cells show only 1 line of Burmese subtitles. "
        'Reply ONLY with valid JSON: {"two_line_cells": [<int>, ...], "one_line_cells": [<int>, ...]}'
    )
    data = _call_gemini_json(key_pool, model, prompt, [b64_img], max_tokens=200, log_fn=log_fn)
    if not data:
        return [], []
    def _clean(vals) -> list[int]:
        out: list[int] = []
        if isinstance(vals, list):
            for v in vals:
                try:
                    n = int(v)
                    if 1 <= n <= cell_count and n not in out:
                        out.append(n)
                except (TypeError, ValueError):
                    pass
        return out
    return _clean(data.get("two_line_cells")), _clean(data.get("one_line_cells"))


def locate_burmese_frames(
    key_pool: GeminiKeyPool, model: str, batch: list[tuple[Path, float]],
    log_fn: Callable[[str], None] | None = None,
) -> list[dict]:
    n = len(batch)
    stacked_path = TEMP_DIR / f"stage2_stack_{int(time.time() * 1000)}.jpg"
    stacked_path, layout = build_stacked_pair(batch, stacked_path, target_width=640)
    with Image.open(stacked_path) as simg:
        total_h = simg.height
    b64_img = encode_image_b64(stacked_path, quality=80)
    labels = ", ".join(f"F{i}" for i in range(n))
    prompt = (
        f"This single image contains {n} video frame(s) stacked vertically ({labels}, yellow label at top-left of each frame). "
        "For EACH frame (index 0 for F0, index 1 for F1), inspect ONLY for hardcoded Burmese (Myanmar script) subtitles. "
        "Ignore English, Chinese, Thai, logos, watermarks, credits, or channel text. "
        "Reply ONLY with valid JSON: "
        '{"results": [{"index": <int>, "found": <bool>, "is_burmese": <bool>, '
        '"line_count": <int>, "confidence": <float 0-1>, '
        '"box": [ymin, xmin, ymax, xmax], '
        '"text_color": "<white/yellow/cyan/black>", '
        '"has_border": <bool>, "border_color": "<black/white/none>"}]} '
        "where box coordinates are integers 0-1000 relative to the ENTIRE stacked image tightly enclosing ALL lines of that frame's Burmese subtitle. "
        "If a frame has no Burmese subtitle: found=false, is_burmese=false, line_count=0, confidence=0, box=[0,0,0,0]."
    )
    data = _call_gemini_json(key_pool, model, prompt, [b64_img], max_tokens=220 * n + 60, log_fn=log_fn)
    if not data:
        return []
    raw_results = data.get("results", [])
    if not isinstance(raw_results, list):
        raw_results = [data] if "found" in data else []
    mapped: list[dict] = []
    for pos, item in enumerate(raw_results):
        if not isinstance(item, dict):
            continue
        idx = int(item.get("index", pos))
        if idx < 0 or idx >= len(layout):
            continue
        item_copy = dict(item)
        item_copy["index"] = idx
        box = item_copy.get("box")
        if item_copy.get("found") and isinstance(box, list) and len(box) == 4:
            y_off, tile_h, _ = layout[idx]
            sy0 = (float(box[0]) / 1000.0) * total_h
            sy1 = (float(box[2]) / 1000.0) * total_h
            ly0 = int(np.clip(round(((sy0 - y_off) / max(tile_h, 1)) * 1000.0), 0, 1000))
            ly1 = int(np.clip(round(((sy1 - y_off) / max(tile_h, 1)) * 1000.0), 0, 1000))
            item_copy["box"] = [ly0, int(box[1]), ly1, int(box[3])] if ly1 > ly0 + 15 else [int(v) for v in box]
        mapped.append(item_copy)
    return mapped


def find_consistent_cluster(hits: list[SubtitleHit], min_count: int) -> list[SubtitleHit]:
    if len(hits) < min_count:
        return []
    best: list[SubtitleHit] = []
    for anchor in hits:
        ay0, ay1 = anchor.box[0], anchor.box[2]
        group = [
            h for h in hits
            if abs(h.box[0] - ay0) <= Y_CONSISTENCY_TOL and abs(h.box[2] - ay1) <= Y_CONSISTENCY_TOL
        ]
        if len(group) > len(best):
            best = group
    return best if len(best) >= min_count else []


def rgb_to_opencv_lab(r: int, g: int, b: int) -> tuple[int, int, int]:
    rgb = np.array([r, g, b], dtype=np.float64) / 255.0
    linear = np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)
    x = linear[0] * 0.4124564 + linear[1] * 0.3575761 + linear[2] * 0.1804375
    y = linear[0] * 0.2126729 + linear[1] * 0.7151522 + linear[2] * 0.0721750
    z = linear[0] * 0.0193339 + linear[1] * 0.1191920 + linear[2] * 0.9503041
    xn, yn, zn = x / 0.95047, y / 1.00000, z / 1.08883
    f = lambda t: t ** (1.0 / 3.0) if t > 0.008856 else (7.787 * t) + (16.0 / 116.0)
    fx, fy, fz = f(xn), f(yn), f(zn)
    l_cv = int(np.clip(round((116.0 * fy - 16.0) * 255.0 / 100.0), 0, 255))
    a_cv = int(np.clip(round(500.0 * (fx - fy) + 128.0), 0, 255))
    b_cv = int(np.clip(round(200.0 * (fy - fz) + 128.0), 0, 255))
    return l_cv, a_cv, b_cv


def rgb_luminance(r: int, g: int, b: int) -> int:
    return int(np.clip(round(0.299 * r + 0.587 * g + 0.114 * b), 0, 255))


def _dilate_mask(mask: np.ndarray, radius: int = 3) -> np.ndarray:
    h, w = mask.shape
    padded = np.pad(mask, radius, mode="constant", constant_values=False)
    out = np.zeros_like(mask, dtype=bool)
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            if dy == 0 and dx == 0:
                continue
            out |= padded[radius + dy : radius + dy + h, radius + dx : radius + dx + w]
    return out


def analyze_subtitle_colors(video_path: str, hits: list[SubtitleHit]) -> dict:
    """
    Sample subtitle fill color and outline/border color at full resolution.
    Uses border-adjacent stroke pixels so white backgrounds don't dilute yellow/colored subtitles.
    """
    text_rgbs: list[np.ndarray] = []
    border_rgbs: list[np.ndarray] = []
    has_border_votes = 0
    text_hints = [h.text_color_hint.lower() for h in hits if h.text_color_hint]
    text_is_dark = any(k in hint for hint in text_hints for k in ("black", "dark"))

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(hits)))) as pool:
        full_paths = list(
            pool.map(
                lambda pair: extract_fullres_frame(video_path, pair[1].timestamp, TEMP_DIR / f"fullres_{pair[0]}.png")
                or pair[1].frame_path,
                enumerate(hits),
            )
        )

    for hit, src_path in zip(hits, full_paths):
        if hit.has_border:
            has_border_votes += 1
        with Image.open(src_path).convert("RGB") as img:
            w, h = img.size
            ymin, xmin, ymax, xmax = hit.box
            x0, y0 = max(0, int((xmin / 1000.0) * w) - 6), max(0, int((ymin / 1000.0) * h) - 6)
            x1, y1 = min(w, int((xmax / 1000.0) * w) + 6), min(h, int((ymax / 1000.0) * h) + 6)
            if x1 <= x0 + 4 or y1 <= y0 + 4:
                continue
            crop = np.asarray(img.crop((x0, y0, x1, y1)), dtype=np.float64)

        lum = 0.299 * crop[:, :, 0] + 0.587 * crop[:, :, 1] + 0.114 * crop[:, :, 2]

        if text_is_dark:
            text_mask = lum <= min(float(np.percentile(lum, 8)), 65.0)
        else:
            # Prefer bright pixels directly adjacent to a dark border (excludes bright background objects)
            dark_mask = lum <= 55.0
            bright_mask = lum >= max(float(np.percentile(lum, 86)), 175.0)
            if np.count_nonzero(dark_mask) >= 20:
                bordered_bright = bright_mask & _dilate_mask(dark_mask, radius=5)
                text_mask = bordered_bright if np.count_nonzero(bordered_bright) >= 25 else (lum >= max(float(np.percentile(lum, 94)), 200.0))
            else:
                text_mask = lum >= max(float(np.percentile(lum, 94)), 200.0)

        if np.count_nonzero(text_mask) < 15:
            continue

        pix = crop[text_mask]
        # For colored subtitles (e.g. yellow/cyan), sample the core saturated strokes (top 40% saturation)
        sat = np.max(pix, axis=1) - np.min(pix, axis=1)
        if not text_is_dark and float(np.median(sat)) >= 25.0:
            core_pix = pix[sat >= float(np.percentile(sat, 60))]
            if len(core_pix) >= 10:
                pix = core_pix
        text_rgbs.append(np.median(pix, axis=0))

        ring_mask = _dilate_mask(text_mask, radius=3) & (~text_mask)
        if np.count_nonzero(ring_mask) >= 15:
            ring_pixels, ring_lum = crop[ring_mask], lum[ring_mask]
            if text_is_dark:
                cand = ring_pixels[ring_lum >= float(np.percentile(ring_lum, 75))]
            else:
                cand = ring_pixels[ring_lum <= float(np.percentile(ring_lum, 25))]
            if len(cand) > 0:
                border_rgbs.append(np.median(cand, axis=0))

    tr, tg, tb = [int(np.clip(round(v), 0, 255)) for v in np.median(text_rgbs, axis=0)] if text_rgbs else (255, 255, 255)
    br, bg, bb = [int(np.clip(round(v), 0, 255)) for v in np.median(border_rgbs, axis=0)] if border_rgbs else (0, 0, 0)
    if max(br, bg, bb) <= 35:
        br, bg, bb = 0, 0, 0
    if min(tr, tg, tb) >= 230 and (max(tr, tg, tb) - min(tr, tg, tb)) <= 15:
        tr, tg, tb = 255, 255, 255

    text_lab = rgb_to_opencv_lab(tr, tg, tb)
    text_lum, border_lum = rgb_luminance(tr, tg, tb), rgb_luminance(br, bg, bb)
    has_border = (has_border_votes >= max(1, len(hits) // 2)) or (abs(text_lum - border_lum) >= 80)
    border_is_darker = 1 if border_lum < text_lum else 0
    return {
        "text_rgb": (tr, tg, tb),
        "text_lab": text_lab,
        "use_filter_color": f"Lab: l:{text_lab[0]} a:{text_lab[1]} b:{text_lab[2]}",
        "has_border": has_border,
        "border_rgb": (br, bg, bb),
        "border_lum": border_lum,
        "use_outline_filter_color": f"RGB: r:{br} g:{bg} b:{bb} L:{border_lum}" if has_border else "none",
        "border_is_darker": border_is_darker,
    }


def update_vsf_cfg(
    template_cfg: Path, output_cfg: Path, ymin_norm: int, ymax_norm: int, color_info: dict,
) -> dict[str, str]:
    bottom_pct = max(0.0, min(1.0, 1.0 - (ymax_norm / 1000.0)))
    top_pct = max(0.0, min(1.0, 1.0 - (ymin_norm / 1000.0)))
    if bottom_pct < 0.005:
        bottom_pct = 0.0

    updates = {
        "use_filter_color": color_info["use_filter_color"],
        "use_outline_filter_color": color_info["use_outline_filter_color"],
        "border_is_darker": str(color_info["border_is_darker"]),
        "bottom_video_image_percent_end": f"{bottom_pct:.6f}".rstrip("0").rstrip(".") if bottom_pct > 0 else "0",
        "top_video_image_percent_end": f"{top_pct:.6f}",
        "left_video_image_percent_end": "0",
        "right_video_image_percent_end": "1",
    }
    lines = template_cfg.read_text(encoding="utf-8-sig").splitlines() if template_cfg.exists() else []
    seen, new_lines = set(), []
    for line in lines:
        if "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in updates:
                new_lines.append(f"{key} = {updates[key]}")
                seen.add(key)
                continue
        new_lines.append(line)
    for key, val in updates.items():
        if key not in seen:
            new_lines.append(f"{key} = {val}")

    output_cfg.parent.mkdir(parents=True, exist_ok=True)
    output_cfg.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return updates


def compute_mirrored_top_band(ymin_norm: int, ymax_norm: int) -> tuple[int, int]:
    """
    Mirror a detected bottom 2-line subtitle band to the top of the frame.
    Preserves the 2-line height and uses a clean top margin (3.5%..6.0%) matching VSF custom.cfg.
    """
    band_h = max(160, min(280, ymax_norm - ymin_norm))
    bot_margin = max(0, 1000 - ymax_norm)
    top_ymin = max(35, min(60, bot_margin))
    top_ymax = min(480, top_ymin + band_h)
    return top_ymin, top_ymax


def save_preview(
    frame_path: Path,
    ymin_norm: int,
    ymax_norm: int,
    tight_box: list[int],
    out_path: Path,
    mirrored_top_band: tuple[int, int] | None = None,
) -> None:
    with Image.open(frame_path).convert("RGB") as img:
        w, h = img.size
        draw = ImageDraw.Draw(img)
        draw.rectangle([0, int((ymin_norm / 1000.0) * h), w - 1, int((ymax_norm / 1000.0) * h)], outline="#ff3b30", width=3)
        ty0, tx0, ty1, tx1 = tight_box
        draw.rectangle(
            [int((tx0 / 1000.0) * w), int((ty0 / 1000.0) * h), int((tx1 / 1000.0) * w), int((ty1 / 1000.0) * h)],
            outline="#ffd60a", width=2,
        )
        if mirrored_top_band is not None:
            m_y0 = int((mirrored_top_band[0] / 1000.0) * h)
            m_y1 = int((mirrored_top_band[1] / 1000.0) * h)
            draw.rectangle([0, m_y0, w - 1, m_y1], outline="#00d4ff", width=2)
            font = _load_badge_font(16)
            draw.rectangle([4, m_y0 + 4, 132, m_y0 + 26], fill=(0, 0, 0), outline="#00d4ff", width=1)
            draw.text((8, m_y0 + 6), "TOP (MIRROR)", fill="#00d4ff", font=font)
        img.save(out_path, format="JPEG", quality=92)


def save_dual_preview(
    bottom_info: tuple[Path, int, int, list[int]] | None,
    top_info: tuple[Path, int, int, list[int]] | None,
    out_path: Path,
) -> None:
    """Save a stacked preview showing TOP (cyan band) and BOTTOM (red band) regions."""
    panels: list[Image.Image] = []
    font = _load_badge_font(20)

    for label, color, info in [
        ("TOP", "#00d4ff", top_info),
        ("BOTTOM", "#ff3b30", bottom_info),
    ]:
        if info is None:
            continue
        frame_path, ymin_norm, ymax_norm, tight_box = info
        with Image.open(frame_path).convert("RGB") as im:
            panel = im.copy()
        w, h = panel.size
        draw = ImageDraw.Draw(panel)
        draw.rectangle([0, int((ymin_norm / 1000.0) * h), w - 1, int((ymax_norm / 1000.0) * h)], outline=color, width=3)
        ty0, tx0, ty1, tx1 = tight_box
        draw.rectangle(
            [int((tx0 / 1000.0) * w), int((ty0 / 1000.0) * h), int((tx1 / 1000.0) * w), int((ty1 / 1000.0) * h)],
            outline="#ffd60a", width=2,
        )
        draw.rectangle([4, 4, 108, 32], fill=(0, 0, 0), outline=color, width=2)
        draw.text((10, 6), label, fill=color, font=font)
        panels.append(panel)

    if not panels:
        return
    if len(panels) == 1:
        panels[0].save(out_path, format="JPEG", quality=92)
        return

    w = max(im.width for im in panels)
    gap = 6
    total_h = sum(im.height for im in panels) + gap * (len(panels) - 1)
    canvas = Image.new("RGB", (w, total_h), (24, 24, 37))
    y = 0
    for im in panels:
        canvas.paste(im, (0, y))
        y += im.height + gap
    canvas.save(out_path, format="JPEG", quality=92)


def _resolve_band_bounds(
    confirmed_cluster: list[SubtitleHit],
    two_line_hits: list[SubtitleHit],
    used_1line_fallback: bool,
    top_pad: int,
    bot_pad: int,
    log_fn: Callable[[str], None],
) -> tuple[int, int, str]:
    med_ymin = int(round(float(np.median([h.box[0] for h in confirmed_cluster]))))
    med_ymax = int(round(float(np.median([h.box[2] for h in confirmed_cluster]))))
    is_top_sub = ((med_ymin + med_ymax) / 2.0) < 500.0
    region_label = "TOP" if is_top_sub else "BOTTOM"

    if used_1line_fallback:
        same_half_2line = [
            h for h in two_line_hits
            if (((h.box[0] + h.box[2]) / 2.0) < 500.0) == is_top_sub
        ]
        if same_half_2line:
            log_fn(f"  [Smart Merge] Combining 1-line cluster with 2-line hit in {region_label} region.")
            ymin_norm = max(0, min(med_ymin, min(h.box[0] for h in same_half_2line)) - top_pad)
            ymax_norm = min(1000, max(med_ymax, max(h.box[2] for h in same_half_2line)) + bot_pad)
        else:
            line_h = max(45, med_ymax - med_ymin)
            if is_top_sub:
                ymin_norm = max(0, int(round(med_ymin - line_h * 0.15)) - top_pad)
                ymax_norm = min(1000, int(round(med_ymax + line_h * 1.20)) + bot_pad)
                log_fn(f"  [Auto-Expand TOP] 1-line height={line_h} -> expanded downward for occasional 2nd line.")
            else:
                ymin_norm = max(0, int(round(med_ymin - line_h * 1.20)) - top_pad)
                ymax_norm = min(1000, int(round(med_ymax + line_h * 0.15)) + bot_pad)
                log_fn(f"  [Auto-Expand BOTTOM] 1-line height={line_h} -> expanded upward for occasional 2nd line.")
    else:
        ymin_norm = max(0, med_ymin - top_pad)
        ymax_norm = min(1000, med_ymax + bot_pad)

    return ymin_norm, ymax_norm, region_label


def _derive_top_cfg_path(bottom_cfg: Path) -> Path:
    if bottom_cfg.name.lower() == "general.cfg":
        return bottom_cfg.with_name("custom.cfg")
    stem = bottom_cfg.stem
    if stem.endswith("_general"):
        stem = stem[: -len("_general")]
    return bottom_cfg.with_name(f"{stem}_top.cfg")


def process_locate_results(
    batch: list[tuple[Path, float]], results: list[dict], min_confidence: float, log_fn: Callable[[str], None],
) -> list[SubtitleHit]:
    new_hits: list[SubtitleHit] = []
    by_idx = {}
    for pos, item in enumerate(results):
        if isinstance(item, dict):
            by_idx[int(item.get("index", pos))] = item
    for idx, (frame_path, ts) in enumerate(batch):
        res = by_idx.get(idx)
        if not res or not res.get("found") or not res.get("is_burmese"):
            log_fn(f"    @{ts:6.1f}s -> Rejected (no Burmese subtitle).")
            continue
        line_count = int(res.get("line_count", 0) or 0)
        conf = float(res.get("confidence", 0.0) or 0.0)
        box = res.get("box")
        if not (isinstance(box, list) and len(box) == 4 and box[2] > box[0]):
            continue
        if line_count < 2 or conf < min_confidence:
            log_fn(f"    @{ts:6.1f}s -> Skipped (lines={line_count}, conf={conf:.2f})")
            continue
        hit = SubtitleHit(
            frame_path=frame_path, timestamp=ts, box=[int(v) for v in box],
            line_count=line_count, confidence=conf,
            text_color_hint=str(res.get("text_color", "")),
            border_color_hint=str(res.get("border_color", "")),
            has_border=bool(res.get("has_border", True)),
        )
        new_hits.append(hit)
        log_fn(f"    @{ts:6.1f}s -> CONFIRMED! Burmese {line_count}-line (conf={conf:.2f}) Y=[{hit.box[0]}..{hit.box[2]}]")
    return new_hits


def run_detection_pipeline(
    video_path: str,
    engine: str = DEFAULT_ENGINE,
    position: str = DEFAULT_POSITION,
    api_keys: list[str] | None = None,
    model: str = DEFAULT_MODEL,
    frames_per_round: int = DEFAULT_FRAMES_PER_ROUND,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    confirm_hits: int = DEFAULT_CONFIRM_HITS,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    resize_width: int = DEFAULT_RESIZE_WIDTH,
    template_cfg: Path = DEFAULT_CFG_TEMPLATE,
    output_cfg: Path | None = None,
    stop_event: threading.Event | None = None,
    log_fn: Callable[[str], None] = print,
    progress_fn: Callable[[float], None] | None = None,
    api_call_fn: Callable[[int], None] | None = None,
    grid_preview_fn: Callable[[Path], None] | None = None,
) -> dict | None:
    if not os.path.exists(video_path):
        log_fn(f"Error: File not found -> {video_path}")
        return None

    engine = engine.lower().strip()
    raw_pos = (position or DEFAULT_POSITION).lower().strip()
    mirror_top = raw_pos == "bottom+mirror"
    position = "bottom" if mirror_top else raw_pos
    key_pool: GeminiKeyPool | None = None
    if engine in ("hybrid", "gemini"):
        keys = api_keys if api_keys is not None else load_saved_gemini_keys()
        key_pool = GeminiKeyPool(keys, stop_event=stop_event)

    ocr_engine = get_rapid_ocr() if engine in ("rapidocr", "hybrid") else None

    if TEMP_DIR.exists():
        shutil.rmtree(TEMP_DIR)

    t0 = time.monotonic()
    duration, orig_w, orig_h = get_video_info(video_path)
    if output_cfg is None:
        output_cfg = PROJECT_DIR / f"{Path(video_path).stem}_general.cfg"

    log_fn(f"Video: {Path(video_path).name} ({orig_w}x{orig_h}, {duration:.1f}s)")
    if engine == "rapidocr":
        pos_desc = "BOTTOM + AUTO-MIRROR TOP" if mirror_top else position.upper()
        log_fn(
            f"Engine: RapidOCR (Local, 0 API) | Position: {pos_desc} | "
            f"2-Line Early Stop (with Smart 1-Line Auto-Expand fallback)"
        )
    elif engine == "hybrid":
        log_fn(f"Engine: Hybrid (RapidOCR + Gemini {model}) | Position: {position.upper()}")
    else:
        log_fn(f"Engine: Gemini 4x4 Grid ({model}, {key_pool.total_keys()} key(s)) | Position: {position.upper()}")

    two_line_hits: list[SubtitleHit] = []
    one_line_hits: list[SubtitleHit] = []
    confirmed_cluster: list[SubtitleHit] = []
    used_1line_fallback = False
    api_calls = 0
    local_scans = 0

    try:
        if position == "both":
            if ocr_engine is None:
                ocr_engine = get_rapid_ocr()
            bot_2line: list[SubtitleHit] = []
            bot_1line: list[SubtitleHit] = []
            top_2line: list[SubtitleHit] = []
            top_1line: list[SubtitleHit] = []
            bot_cluster: list[SubtitleHit] = []
            top_cluster: list[SubtitleHit] = []
            bot_1line_fb = False
            top_1line_fb = False

            for r in range(max_rounds):
                if stop_event and stop_event.is_set():
                    break
                t_ext = time.monotonic()
                log_fn(f"\n--- Round {r + 1}/{max_rounds}: Dual-Band (TOP + BOTTOM) extracting {frames_per_round} frames ---")
                frames = extract_frames(video_path, duration, r, frames_per_round, resize_width, middle_out=True)
                log_fn(f"  Extracted {len(frames)} frames in {time.monotonic() - t_ext:.1f}s (middle-out)")
                total_f = max(len(frames), 1)

                for idx, (frame_path, ts) in enumerate(frames, 1):
                    if stop_event and stop_event.is_set():
                        break
                    if progress_fn:
                        progress_fn((idx / total_f) * 100.0)
                    if is_blank_or_dark(frame_path):
                        continue

                    img_cv = cv2.imread(str(frame_path))
                    if img_cv is None:
                        continue
                    local_scans += 1

                    # Scan BOTTOM band if not yet confirmed
                    if not bot_cluster:
                        bres = _detect_band_with_rapidocr(img_cv, ocr_engine, 0.52, 1.0, "bottom")
                        if bres.get("found"):
                            blc = int(bres.get("line_count", 0))
                            bbox = bres.get("box")
                            bhit = SubtitleHit(
                                frame_path=frame_path, timestamp=ts, box=bbox,
                                line_count=blc, confidence=float(bres.get("confidence", 0.85)),
                                text_color_hint="", border_color_hint="", has_border=True,
                            )
                            if blc >= 2:
                                bot_2line.append(bhit)
                                log_fn(f"  [{idx:02d}/{total_f}] @{ts:6.1f}s -> BOTTOM MATCH! {blc}-line Y=[{bbox[0]}..{bbox[2]}]")
                                bot_cluster = find_consistent_cluster(bot_2line, confirm_hits)
                                if bot_cluster:
                                    log_fn(f"  ==> BOTTOM confirmed ({len(bot_cluster)} hits)! Focusing remaining scans on TOP...")
                            else:
                                bot_1line.append(bhit)
                                log_fn(f"  [{idx:02d}/{total_f}] @{ts:6.1f}s -> BOTTOM 1-line Y=[{bbox[0]}..{bbox[2]}]")

                    # Scan TOP band if not yet confirmed
                    if not top_cluster:
                        tres = _detect_band_with_rapidocr(img_cv, ocr_engine, 0.0, 0.48, "top")
                        if tres.get("found"):
                            tlc = int(tres.get("line_count", 0))
                            tbox = tres.get("box")
                            thit = SubtitleHit(
                                frame_path=frame_path, timestamp=ts, box=tbox,
                                line_count=tlc, confidence=float(tres.get("confidence", 0.85)),
                                text_color_hint="", border_color_hint="", has_border=True,
                            )
                            if tlc >= 2:
                                top_2line.append(thit)
                                log_fn(f"  [{idx:02d}/{total_f}] @{ts:6.1f}s -> TOP MATCH! {tlc}-line Y=[{tbox[0]}..{tbox[2]}]")
                                top_cluster = find_consistent_cluster(top_2line, confirm_hits)
                                if top_cluster:
                                    log_fn(f"  ==> TOP confirmed ({len(top_cluster)} hits)!")
                            else:
                                top_1line.append(thit)
                                log_fn(f"  [{idx:02d}/{total_f}] @{ts:6.1f}s -> TOP 1-line Y=[{tbox[0]}..{tbox[2]}]")

                    if bot_cluster and top_cluster:
                        log_fn(f"==> Early Stop! Both BOTTOM and TOP confirmed in {local_scans} scans.")
                        break

                if bot_cluster and top_cluster:
                    break

                # Smart 1-Line Early Stop after Round 2 for whichever side is 1-line dominant
                if r >= 1:
                    if not bot_cluster:
                        cb1 = find_consistent_cluster(bot_1line, 4)
                        if cb1:
                            bot_cluster, bot_1line_fb = cb1, True
                            log_fn(f"  ==> BOTTOM is 1-line dominant ({len(cb1)} hits) -> Smart Auto-Expand ready.")
                    if not top_cluster:
                        ct1 = find_consistent_cluster(top_1line, 4)
                        if ct1:
                            top_cluster, top_1line_fb = ct1, True
                            log_fn(f"  ==> TOP is 1-line dominant ({len(ct1)} hits) -> Smart Auto-Expand ready.")
                    if bot_cluster and top_cluster:
                        break

            # Final fallbacks for both sides
            if not bot_cluster:
                cb1 = find_consistent_cluster(bot_1line, 2)
                if cb1:
                    bot_cluster, bot_1line_fb = cb1, True
                elif len(bot_2line) == 1:
                    bot_cluster = bot_2line
            if not top_cluster:
                ct1 = find_consistent_cluster(top_1line, 2)
                if ct1:
                    top_cluster, top_1line_fb = ct1, True
                elif len(top_2line) == 1:
                    top_cluster = top_2line

            elapsed = time.monotonic() - t0
            log_fn("\n" + "=" * 60)
            log_fn(f"Total Time: {elapsed:.1f}s | Local Scans: {local_scans} | API Calls: {api_calls}")

            if not bot_cluster and not top_cluster:
                log_fn("Result: Could not confirm subtitle frames in either BOTTOM or TOP region.")
                return None

            bot_out = None
            top_out = None
            bot_prev = None
            top_prev = None

            if bot_cluster:
                bymin, bymax, _ = _resolve_band_bounds(
                    bot_cluster, bot_2line, bot_1line_fb, Y_TOP_PAD_RAPIDOCR, Y_BOT_PAD_RAPIDOCR, log_fn
                )
                bcolor = analyze_subtitle_colors(video_path, bot_cluster)
                bcfg = update_vsf_cfg(template_cfg, output_cfg, bymin, bymax, bcolor)
                bpx_y = int((bymin / 1000.0) * orig_h)
                bpx_h = int(((bymax - bymin) / 1000.0) * orig_h)
                bcrop = f"crop={orig_w}:{bpx_h}:0:{bpx_y}"
                bbest = max(bot_cluster, key=lambda h: h.confidence)
                bot_prev = (bbest.frame_path, bymin, bymax, bbest.box)
                bot_out = {
                    "crop": bcrop, "color_info": bcolor, "cfg_updates": bcfg, "output_cfg": output_cfg,
                }
                log_fn(f"[BOTTOM] Crop           : {bcrop}")
                log_fn(f"[BOTTOM] Text / Border  : {bcolor['use_filter_color']} | {bcolor['use_outline_filter_color']}")
                log_fn(f"[BOTTOM] VSF Y          : top={bcfg['top_video_image_percent_end']}, bottom={bcfg['bottom_video_image_percent_end']}")
                log_fn(f"[BOTTOM] Exported CFG   : {output_cfg}")
            else:
                log_fn("[BOTTOM] No subtitle detected.")

            if top_cluster:
                tymin, tymax, _ = _resolve_band_bounds(
                    top_cluster, top_2line, top_1line_fb, Y_TOP_PAD_RAPIDOCR, Y_BOT_PAD_RAPIDOCR, log_fn
                )
                tcolor = analyze_subtitle_colors(video_path, top_cluster)
                top_cfg_path = _derive_top_cfg_path(output_cfg)
                tcfg = update_vsf_cfg(template_cfg, top_cfg_path, tymin, tymax, tcolor)
                tpx_y = int((tymin / 1000.0) * orig_h)
                tpx_h = int(((tymax - tymin) / 1000.0) * orig_h)
                tcrop = f"crop={orig_w}:{tpx_h}:0:{tpx_y}"
                tbest = max(top_cluster, key=lambda h: h.confidence)
                top_prev = (tbest.frame_path, tymin, tymax, tbest.box)
                top_out = {
                    "crop": tcrop, "color_info": tcolor, "cfg_updates": tcfg, "output_cfg": top_cfg_path,
                }
                log_fn(f"[TOP]    Crop           : {tcrop}")
                log_fn(f"[TOP]    Text / Border  : {tcolor['use_filter_color']} | {tcolor['use_outline_filter_color']}")
                log_fn(f"[TOP]    VSF Y          : top={tcfg['top_video_image_percent_end']}, bottom={tcfg['bottom_video_image_percent_end']}")
                log_fn(f"[TOP]    Exported CFG   : {top_cfg_path}")
            else:
                log_fn("[TOP]    No subtitle detected.")

            save_dual_preview(bot_prev, top_prev, PREVIEW_PATH)
            log_fn("=" * 60)

            primary = bot_out or top_out
            return {
                "elapsed": elapsed,
                "api_calls": api_calls,
                "local_scans": local_scans,
                "region": "BOTH" if (bot_out and top_out) else ("BOTTOM" if bot_out else "TOP"),
                "crop": primary["crop"],
                "color_info": primary["color_info"],
                "cfg_updates": primary["cfg_updates"],
                "output_cfg": primary["output_cfg"],
                "top_result": top_out if bot_out else None,
                "preview": PREVIEW_PATH,
            }

        if engine in ("rapidocr", "hybrid"):
            pending_verify: list[tuple[Path, float]] = []
            for r in range(max_rounds):
                if stop_event and stop_event.is_set():
                    break
                t_ext = time.monotonic()
                log_fn(f"\n--- Round {r + 1}/{max_rounds}: Parallel extracting {frames_per_round} frames ---")
                frames = extract_frames(video_path, duration, r, frames_per_round, resize_width, middle_out=True)
                log_fn(f"  Extracted {len(frames)} frames in {time.monotonic() - t_ext:.1f}s (middle-out)")
                total_f = max(len(frames), 1)

                for idx, (frame_path, ts) in enumerate(frames, 1):
                    if stop_event and stop_event.is_set():
                        break
                    if progress_fn:
                        progress_fn((idx / total_f) * 100.0)
                    if is_blank_or_dark(frame_path):
                        continue

                    local_scans += 1
                    res = detect_2line_with_rapidocr(frame_path, ocr_engine=ocr_engine, position=position)
                    if not res.get("found"):
                        continue
                    lc = int(res.get("line_count", 0))
                    box = res.get("box")
                    reg = res.get("region", "top" if ((box[0] + box[2]) / 2.0) < 500 else "bottom")

                    if lc < 2:
                        hit1 = SubtitleHit(
                            frame_path=frame_path, timestamp=ts, box=box,
                            line_count=1, confidence=float(res.get("confidence", 0.78)),
                            text_color_hint="", border_color_hint="", has_border=True,
                        )
                        one_line_hits.append(hit1)
                        log_fn(f"  [{idx:02d}/{total_f}] @{ts:6.1f}s -> RapidOCR: 1-line ({reg}) Y=[{box[0]}..{box[2]}]")
                        continue

                    log_fn(f"  [{idx:02d}/{total_f}] @{ts:6.1f}s -> RapidOCR MATCH! {lc}-line ({reg}) Y=[{box[0]}..{box[2]}]")

                    if engine == "rapidocr":
                        hit = SubtitleHit(
                            frame_path=frame_path, timestamp=ts, box=box,
                            line_count=lc, confidence=float(res.get("confidence", 0.9)),
                            text_color_hint="", border_color_hint="", has_border=True,
                        )
                        two_line_hits.append(hit)
                        confirmed_cluster = find_consistent_cluster(two_line_hits, confirm_hits)
                        if confirmed_cluster:
                            log_fn(f"==> Early Stop! {len(confirmed_cluster)} consistent 2-line frames found locally in {local_scans} scans.")
                            break
                    else:
                        pending_verify.append((frame_path, ts))
                        needed = max(1, confirm_hits - len(two_line_hits))
                        if len(pending_verify) >= min(2, needed):
                            batch = pending_verify[:2]
                            pending_verify = pending_verify[2:]
                            api_calls += 1
                            if api_call_fn:
                                api_call_fn(api_calls)
                            ts_str = ", ".join(f"{t:.1f}s" for _, t in batch)
                            log_fn(f"  [Gemini Verify] Call #{api_calls} (confirming Burmese on {ts_str})...")
                            res_list = locate_burmese_frames(key_pool, model, batch, log_fn=log_fn)
                            two_line_hits.extend(process_locate_results(batch, res_list, min_confidence, log_fn))
                            confirmed_cluster = find_consistent_cluster(two_line_hits, confirm_hits)
                            if confirmed_cluster:
                                log_fn(f"==> Early Stop! {len(confirmed_cluster)} Burmese 2-line frames verified.")
                                break

                if confirmed_cluster:
                    break

                # Smart 1-Line Early Stop: if 2 rounds done and video is clearly 1-line dominant (>=4 consistent 1-line hits)
                if engine == "rapidocr" and r >= 1:
                    c1 = find_consistent_cluster(one_line_hits, 4)
                    if c1:
                        log_fn(
                            f"==> Video is 1-line dominant ({len(c1)} consistent 1-line frames, "
                            f"{len(two_line_hits)} 2-line hit(s)). Using Smart 1-Line + Auto-Expand!"
                        )
                        confirmed_cluster = c1
                        used_1line_fallback = True
                        break

        else:
            candidate_pool: list[tuple[Path, float]] = []
            one_line_pool: list[tuple[Path, float]] = []
            for r in range(max_rounds):
                if stop_event and stop_event.is_set():
                    break
                t_ext = time.monotonic()
                log_fn(f"\n--- Round {r + 1}/{max_rounds}: Parallel extracting 16 frames for 4x4 Grid ---")
                frames = extract_frames(video_path, duration, r, 16, resize_width, middle_out=False)
                if not frames:
                    continue
                grid_path = build_numbered_grid(frames, GRID_PREVIEW_PATH)
                log_fn(f"  Built 4x4 numbered grid ({len(frames)} frames) in {time.monotonic() - t_ext:.1f}s")
                if grid_preview_fn:
                    grid_preview_fn(grid_path)
                if progress_fn:
                    progress_fn(((r + 0.35) / max_rounds) * 100.0)

                api_calls += 1
                if api_call_fn:
                    api_call_fn(api_calls)
                log_fn(f"  [Stage 1 Scout] Gemini Call #{api_calls} (4x4 grid)...")
                two_cells, one_cells = scout_grid_for_burmese_2line(key_pool, model, grid_path, len(frames), log_fn=log_fn)
                log_fn(f"    -> 2-line Burmese cells: {two_cells} | 1-line: {one_cells}")
                for c_num in two_cells:
                    candidate_pool.append(frames[c_num - 1])
                for c_num in one_cells:
                    one_line_pool.append(frames[c_num - 1])

                needed = max(1, confirm_hits - len(two_line_hits))
                while len(candidate_pool) >= needed:
                    if stop_event and stop_event.is_set():
                        break
                    take = min(2, needed, len(candidate_pool))
                    batch = candidate_pool[:take]
                    candidate_pool = candidate_pool[take:]
                    api_calls += 1
                    if api_call_fn:
                        api_call_fn(api_calls)
                    ts_str = ", ".join(f"{t:.1f}s" for _, t in batch)
                    log_fn(f"  [Stage 2 Locate] Gemini Call #{api_calls} ({ts_str})...")
                    res_list = locate_burmese_frames(key_pool, model, batch, log_fn=log_fn)
                    two_line_hits.extend(process_locate_results(batch, res_list, min_confidence, log_fn))
                    confirmed_cluster = find_consistent_cluster(two_line_hits, confirm_hits)
                    if confirmed_cluster:
                        log_fn(f"==> Confident! {len(confirmed_cluster)} consistent 2-line frames confirmed.")
                        break
                    needed = max(1, confirm_hits - len(two_line_hits))
                if confirmed_cluster:
                    break

                # Fallback for Gemini mode on 1-line-only videos after Round 2
                if r >= 1 and not two_line_hits and len(one_line_pool) >= 2:
                    batch = one_line_pool[:2]
                    api_calls += 1
                    if api_call_fn:
                        api_call_fn(api_calls)
                    ts_str = ", ".join(f"{t:.1f}s" for _, t in batch)
                    log_fn(f"  [Stage 2 1-Line Fallback] Gemini Call #{api_calls} ({ts_str})...")
                    res_list = locate_burmese_frames(key_pool, model, batch, log_fn=log_fn)
                    for idx_b, item in enumerate(res_list):
                        if isinstance(item, dict) and item.get("found") and item.get("is_burmese"):
                            bx = item.get("box")
                            if isinstance(bx, list) and len(bx) == 4 and bx[2] > bx[0]:
                                fp, ts_b = batch[min(int(item.get("index", idx_b)), len(batch) - 1)]
                                one_line_hits.append(
                                    SubtitleHit(
                                        frame_path=fp, timestamp=ts_b, box=[int(v) for v in bx],
                                        line_count=max(1, int(item.get("line_count", 1) or 1)),
                                        confidence=float(item.get("confidence", 0.8) or 0.8),
                                        text_color_hint=str(item.get("text_color", "")),
                                        border_color_hint=str(item.get("border_color", "")),
                                        has_border=bool(item.get("has_border", True)),
                                    )
                                )
                    c1 = find_consistent_cluster(one_line_hits, 2)
                    if c1:
                        confirmed_cluster = c1
                        used_1line_fallback = True
                        break

        # Final fallback if max_rounds finished without 2 consistent 2-line hits
        if not confirmed_cluster and len(one_line_hits) >= 2:
            c1 = find_consistent_cluster(one_line_hits, 2)
            if c1:
                log_fn(f"==> No 2-line confirmed; using 1-line fallback ({len(c1)} consistent frames) + Auto-Expand to 2-line height.")
                confirmed_cluster = c1
                used_1line_fallback = True
        if not confirmed_cluster and len(two_line_hits) == 1:
            log_fn("==> Using single detected 2-line frame as fallback.")
            confirmed_cluster = two_line_hits
        if not confirmed_cluster and len(one_line_hits) >= 1:
            best_1 = max(one_line_hits, key=lambda h: h.confidence)
            log_fn("==> Using single 1-line frame + Auto-Expand to 2-line height.")
            confirmed_cluster = [best_1]
            used_1line_fallback = True

        elapsed = time.monotonic() - t0
        log_fn("\n" + "=" * 60)
        log_fn(f"Total Time: {elapsed:.1f}s | Local Scans: {local_scans} | API Calls: {api_calls}")

        if not confirmed_cluster:
            log_fn(f"Result: Could not confirm subtitle frames (2-line={len(two_line_hits)}, 1-line={len(one_line_hits)}).")
            return None

        top_pad = Y_TOP_PAD_RAPIDOCR if engine == "rapidocr" else Y_TOP_PAD_VLM
        bot_pad = Y_BOT_PAD_RAPIDOCR if engine == "rapidocr" else Y_BOT_PAD_VLM

        if used_1line_fallback:
            med_ymin = int(round(float(np.median([h.box[0] for h in confirmed_cluster]))))
            med_ymax = int(round(float(np.median([h.box[2] for h in confirmed_cluster]))))
            y_center = (med_ymin + med_ymax) / 2.0
            is_top_sub = y_center < 500.0
            region_label = "TOP" if is_top_sub else "BOTTOM"

            # Check if we also saw a single 2-line hit in the same half -> use its exact span!
            same_half_2line = [
                h for h in two_line_hits
                if (((h.box[0] + h.box[2]) / 2.0) < 500.0) == is_top_sub
            ]
            if same_half_2line:
                log_fn(f"  [Smart Merge] Combining 1-line cluster with 2-line hit in {region_label} region.")
                ymin_norm = max(0, min(med_ymin, min(h.box[0] for h in same_half_2line)) - top_pad)
                ymax_norm = min(1000, max(med_ymax, max(h.box[2] for h in same_half_2line)) + bot_pad)
            else:
                line_h = max(45, med_ymax - med_ymin)
                if is_top_sub:
                    # Top subtitles grow DOWNWARD when a 2nd line appears
                    ymin_norm = max(0, int(round(med_ymin - line_h * 0.15)) - top_pad)
                    ymax_norm = min(1000, int(round(med_ymax + line_h * 1.20)) + bot_pad)
                    log_fn(f"  [Auto-Expand TOP] 1-line height={line_h} -> expanded downward for occasional 2nd line.")
                else:
                    # Bottom subtitles grow UPWARD when a 2nd line appears
                    ymin_norm = max(0, int(round(med_ymin - line_h * 1.20)) - top_pad)
                    ymax_norm = min(1000, int(round(med_ymax + line_h * 0.15)) + bot_pad)
                    log_fn(f"  [Auto-Expand BOTTOM] 1-line height={line_h} -> expanded upward for occasional 2nd line.")
        else:
            med_ymin = int(round(float(np.median([h.box[0] for h in confirmed_cluster]))))
            med_ymax = int(round(float(np.median([h.box[2] for h in confirmed_cluster]))))
            region_label = "TOP" if ((med_ymin + med_ymax) / 2.0) < 500.0 else "BOTTOM"
            ymin_norm = max(0, med_ymin - top_pad)
            ymax_norm = min(1000, med_ymax + bot_pad)

        px_x, px_w = 0, orig_w
        px_y = int((ymin_norm / 1000.0) * orig_h)
        px_h = int(((ymax_norm - ymin_norm) / 1000.0) * orig_h)

        log_fn("Analyzing subtitle fill & border color at full resolution...")
        color_info = analyze_subtitle_colors(video_path, confirmed_cluster)
        cfg_updates = update_vsf_cfg(template_cfg, output_cfg, ymin_norm, ymax_norm, color_info)
        best_hit = max(confirmed_cluster, key=lambda h: h.confidence)

        top_result = None
        mirrored_band = None
        if mirror_top and region_label == "BOTTOM":
            tymin, tymax = compute_mirrored_top_band(ymin_norm, ymax_norm)
            mirrored_band = (tymin, tymax)
            top_cfg_path = _derive_top_cfg_path(output_cfg)
            tcfg_updates = update_vsf_cfg(template_cfg, top_cfg_path, tymin, tymax, color_info)
            tpx_y = int((tymin / 1000.0) * orig_h)
            tpx_h = int(((tymax - tymin) / 1000.0) * orig_h)
            top_result = {
                "crop": f"crop={orig_w}:{tpx_h}:0:{tpx_y}",
                "color_info": color_info,
                "cfg_updates": tcfg_updates,
                "output_cfg": top_cfg_path,
            }

        save_preview(best_hit.frame_path, ymin_norm, ymax_norm, best_hit.box, PREVIEW_PATH, mirrored_top_band=mirrored_band)

        crop_str = f"crop={px_w}:{px_h}:{px_x}:{px_y}"
        log_fn(f"Detected Region         : {region_label} (Y={ymin_norm}..{ymax_norm}, Full Width)")
        log_fn(f"FFmpeg Crop Filter      : {crop_str}")
        log_fn(f"Text Color (RGB -> Lab) : RGB{color_info['text_rgb']} -> {color_info['use_filter_color']}")
        log_fn(f"Border Color            : RGB{color_info['border_rgb']} -> {color_info['use_outline_filter_color']} (darker={color_info['border_is_darker']})")
        log_fn(f"VSF Y Percentages       : top={cfg_updates['top_video_image_percent_end']}, bottom={cfg_updates['bottom_video_image_percent_end']}, left=0, right=1")
        log_fn(f"Exported CFG            : {output_cfg}")
        if top_result is not None:
            tu = top_result["cfg_updates"]
            log_fn(f"[Auto-Mirror TOP] VSF Y : top={tu['top_video_image_percent_end']}, bottom={tu['bottom_video_image_percent_end']}, left=0, right=1")
            log_fn(f"[Auto-Mirror TOP] CFG   : {top_result['output_cfg']}")
        log_fn("=" * 60)
        return {
            "elapsed": elapsed, "api_calls": api_calls, "local_scans": local_scans,
            "region": "BOTTOM+MIRROR" if top_result else region_label,
            "crop": crop_str, "color_info": color_info,
            "cfg_updates": cfg_updates, "output_cfg": output_cfg,
            "top_result": top_result, "preview": PREVIEW_PATH,
        }
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SubBox ? RapidOCR (Local) / Hybrid / Gemini subtitle detector.")
    parser.add_argument("video", nargs="?", help="Input video file")
    parser.add_argument("--engine", choices=["rapidocr", "hybrid", "gemini"], default=DEFAULT_ENGINE)
    parser.add_argument("--position", choices=["bottom+mirror", "bottom", "auto", "both", "top"], default=DEFAULT_POSITION, help="Subtitle position (default: auto)")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--keys", default="")
    parser.add_argument("--frames", type=int, default=DEFAULT_FRAMES_PER_ROUND)
    parser.add_argument("--rounds", type=int, default=DEFAULT_MAX_ROUNDS)
    parser.add_argument("--hits", type=int, default=DEFAULT_CONFIRM_HITS)
    parser.add_argument("--conf", type=float, default=DEFAULT_MIN_CONFIDENCE)
    parser.add_argument("--width", type=int, default=DEFAULT_RESIZE_WIDTH)
    parser.add_argument("--template-cfg", type=Path, default=DEFAULT_CFG_TEMPLATE)
    parser.add_argument("--out-cfg", type=Path, default=None)
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    video_input = args.video if args.video else input("Video file path: ").strip().strip('"')
    cli_keys = parse_api_keys(args.keys) if args.keys else None
    run_detection_pipeline(
        video_input, engine=args.engine, position=args.position, api_keys=cli_keys, model=args.model,
        frames_per_round=args.frames, max_rounds=args.rounds,
        confirm_hits=args.hits, min_confidence=args.conf, resize_width=args.width,
        template_cfg=args.template_cfg, output_cfg=args.out_cfg,
    )

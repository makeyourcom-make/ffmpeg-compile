"""
Couverture d'un Reel tirée de la vidéo elle-même.

POST /cover { "video_url", "key", "niche", "handle", "gemini_key"?, "title"?, "lang"?, "context"?, "style"? }
 1. extrait 8 images du clip
 2. Gemini choisit la meilleure (et écrit le titre s'il n'est pas fourni) ; sinon la plus nette
 3. titre court posé sur l'image, 4 mises en page ("style" 0 à 3)
 4. upload R2 -> { url, key, title, style, frame }

Le texte reste dans la zone 3:4 centrale (y 240 à 1680), visible dans la grille Instagram.
"""

import base64
import json
import logging
import os
import re
import tempfile

import requests as http_requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageStat

import transform as tf

logger = logging.getLogger(__name__)
W, H = 1080, 1920
N_FRAMES = 8
STYLES = 4
YELLOW, RED, INK = (255, 214, 10), (225, 29, 42), (14, 14, 16)

PROMPT = """You pick the cover image for a short video of a {niche_desc} media account.
You see {n} frames of the same clip, numbered 0 to {n1} in order. Original caption: "{context}".
Return STRICT JSON:
1. "best": number of the frame that works best as a cover: main subject large, complete, sharp and well lit; avoid blur, transitions, near-black frames and frames with large burned-in text.
2. "title": cover title in {lang_name}, 2 to 4 words, specific to what is really visible (name the model only if you are sure), no emoji, no hashtag, no quotes."""


def _extract(video, tmp, dur):
    out = []
    for i in range(N_FRAMES):
        p = os.path.join(tmp, f"c{i}.jpg")
        t = dur * (0.04 + 0.9 * i / (N_FRAMES - 1))
        try:
            tf._run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", video, "-frames:v", "1",
                     "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}", "-q:v", "2", p], 60)
        except Exception as e:
            logger.warning(f"[cover] frame {i}: {str(e)[:120]}")
        if os.path.exists(p) and os.path.getsize(p):
            out.append(p)
    if not out:
        raise RuntimeError("no frame extracted")
    return out


def _score(path):
    """Netteté, pénalisée si l'image est presque noire ou brûlée."""
    g = Image.open(path).convert("L").resize((270, 480))
    light = ImageStat.Stat(g).mean[0]
    return ImageStat.Stat(g.filter(ImageFilter.FIND_EDGES)).var[0] * (1.0 if 45 <= light <= 205 else 0.4)


def _choose(frames, tmp, niche, context, lang, key):
    parts = [{"text": PROMPT.format(niche_desc=tf.NICHE_DESC.get(niche, niche), n=len(frames), n1=len(frames) - 1,
                                    context=(context or "")[:200].replace('"', "'"),
                                    lang_name="French" if lang == "fr" else "English")}]
    for i, f in enumerate(frames):
        small = os.path.join(tmp, f"s{i}.jpg")
        Image.open(f).resize((360, 640)).save(small, quality=75)
        parts += [{"text": f"Frame {i}"},
                  {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(open(small, "rb").read()).decode()}}]
    r = http_requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{tf.GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": key}, timeout=90,
        json={"contents": [{"parts": parts}], "generationConfig": {"temperature": 0.4, "responseMimeType": "application/json"}})
    r.raise_for_status()
    data = json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
    best = int(data["best"])
    if not 0 <= best < len(frames):
        raise RuntimeError("bad frame index")
    return best, str(data.get("title") or "")


def _clean(title):
    return " ".join(re.sub(r"[^\w\s&'’!?.,+\-/]", "", title or "").split()).upper()[:40]


def _grade(img):
    light = ImageStat.Stat(img.convert("L")).mean[0]
    if light < 85:  # clips de nuit : on relève les ombres sans brûler les phares
        g = max(0.62, light / 85)
        img = img.point([round(255 * (v / 255) ** g) for v in range(256)] * 3)
    return ImageEnhance.Contrast(ImageEnhance.Color(img).enhance(1.12)).enhance(1.05)


def _shade(img, top, bottom, strength, reverse=False):
    """Dégradé sombre entre deux hauteurs, pour que le titre reste lisible."""
    mask = Image.new("L", (1, H), 0)
    for y in range(H):
        k = min(1.0, max(0.0, (y - top) / (bottom - top)))
        mask.putpixel((0, y), int(strength * ((1 - k) if reverse else k)))
    img.paste(Image.new("RGB", (W, H), (0, 0, 0)), (0, 0), mask.resize((W, H)))


def render(frame, title, style, handle=""):
    img = _grade(Image.open(frame).convert("RGB"))
    style %= STYLES
    if title:
        lines, fs = tf._fit(title, 900, 132 if style != 1 else 112, 3, 48)
        font = ImageFont.truetype(tf.FONT_BOLD, fs)
        lh = int(fs * 1.14)
        block = lh * len(lines)
        wide = [font.getlength(l) for l in lines]
        if style == 0:      # titre blanc en haut, filet jaune
            _shade(img, 250, 1050, 225, reverse=True)
            d = ImageDraw.Draw(img)
            d.rectangle((90, 330, 250, 344), fill=YELLOW)
            for i, l in enumerate(lines):
                d.text((90, 372 + i * lh), l, font=font, fill="white")
        elif style == 1:    # étiquettes jaunes en bas
            d = ImageDraw.Draw(img)
            y = 1560 - len(lines) * (fs + 48)
            for l, w in zip(lines, wide):
                d.rectangle((70, y, 70 + w + 56, y + fs + 40), fill=YELLOW)
                d.text((98, y + 20 + fs / 2), l, font=font, fill=INK, anchor="lm")
                y += fs + 48
        elif style == 2:    # titre centré en bas, dernière ligne en jaune
            _shade(img, 850, 1650, 225)
            d = ImageDraw.Draw(img)
            for i, l in enumerate(lines):
                d.text((W / 2, 1540 - block + i * lh), l, font=font, anchor="ma",
                       fill=YELLOW if i == len(lines) - 1 and len(lines) > 1 else "white")
        else:               # bandeau rouge en haut, texte blanc
            d = ImageDraw.Draw(img)
            d.rectangle((0, 330, max(wide) + 150, 330 + block + 60), fill=RED)
            for i, l in enumerate(lines):
                d.text((80, 360 + i * lh), l, font=font, fill="white")
    return img


def cover(video_url, key, niche="car", handle="", gemini_key="", title="", lang="en", context="", style=0,
          upload_url=None, upload_secret=None, save_to=None):
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.mp4")
        with http_requests.get(video_url, stream=True, timeout=180, headers={"User-Agent": "Mozilla/5.0"}) as r:
            r.raise_for_status()
            with open(src, "wb") as f:
                for chunk in r.iter_content(65536):
                    f.write(chunk)
        frames = _extract(src, tmp, tf._duration(src))
        best, written = None, ""
        if gemini_key:
            try:
                best, written = _choose(frames, tmp, niche, context, lang, gemini_key)
            except Exception as e:
                logger.warning(f"[cover] Gemini indisponible, image la plus nette ({type(e).__name__})")
        if best is None:
            best = max(range(len(frames)), key=lambda i: _score(frames[i]))
        title = _clean(written) or _clean(title)
        style = int(style) % STYLES
        out = os.path.join(tmp, "cover.jpg")
        render(frames[best], title, style, handle).save(out, quality=90)
        result = {"key": key, "title": title, "style": style, "frame": best}
        if save_to:
            os.replace(out, save_to)
            return result
        with open(out, "rb") as f:
            r = http_requests.post(f"{upload_url}?key={key}", data=f, timeout=120,
                                   headers={"Authorization": f"Bearer {upload_secret}", "Content-Type": "image/jpeg"})
        r.raise_for_status()
        result["url"] = r.json()["url"]
        return result

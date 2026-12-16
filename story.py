"""
Story qui annonce un Reel : extrait du Reel en plein écran, grand patch "NEW REEL" au centre.

POST /story { "video_url", "key", "lang"?, "seconds"? } -> { url, key, duration, size_mb }
"""

import os
import tempfile

import requests as http_requests
from PIL import Image, ImageDraw, ImageFont

import transform as tf

W, H = 1080, 1920
PW = 900                             # largeur du patch
YELLOW, INK = (255, 214, 10), (14, 14, 16)
TEXTS = {"en": ("NEW", "REEL", "WATCH IT ON OUR PROFILE"), "fr": ("NOUVEAU", "REEL", "À VOIR SUR NOTRE PROFIL")}


def _font(text, width, start):
    """Plus grande taille qui tient dans la largeur."""
    fs = start
    while fs > 20 and ImageFont.truetype(tf.FONT_BOLD, fs).getlength(text) > width:
        fs -= 4
    return ImageFont.truetype(tf.FONT_BOLD, fs)


def patch(lang="en"):
    """Patch jaune sur deux lignes, bouton de lecture, bandeau noir d'invitation ; légèrement incliné."""
    l1, l2, invite = TEXTS.get(lang, TEXTS["en"])
    ph, band = 700, 130
    img = Image.new("RGBA", (PW + 40, ph + 40), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((18, 22, PW + 38, ph + 38), radius=56, fill=(0, 0, 0, 120))      # ombre
    d.rounded_rectangle((0, 0, PW, ph), radius=56, fill=INK)
    d.rounded_rectangle((12, 12, PW - 12, ph - band), radius=46, fill=YELLOW)
    f1, f2 = _font(l1, PW - 360, 220), _font(l2, PW - 130, 290)
    d.text((62, 165), l1, font=f1, fill=INK, anchor="lm")
    d.text((PW / 2, 415), l2, font=f2, fill=INK, anchor="mm")
    cx, cy, r = PW - 150, 160, 88
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=INK)
    d.polygon([(cx - 28, cy - 46), (cx - 28, cy + 46), (cx + 50, cy)], fill=YELLOW)
    d.text((PW / 2, ph - band / 2 - 2), invite, font=_font(invite, PW - 110, 54), fill="white", anchor="mm")
    return img.rotate(4, expand=True, resample=Image.BICUBIC)


def render(src, out, tmp, lang="en", seconds=7):
    dur = min(tf._duration(src), float(seconds))
    badge = os.path.join(tmp, "badge.png")
    patch(lang).save(badge)
    has_audio = bool(tf._run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                              "stream=codec_type", "-of", "csv=p=0", src], 30).stdout.strip())
    fc = (
        f"[0:v]fps=30,setsar=1,scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
        "eq=brightness=-0.06[bg];"
        "[bg][1:v]overlay=x=(W-w)/2:y='(H-h)/2+14*sin(2*PI*t/1.4)':eval=frame,format=yuv420p[out]"
    )
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src, "-i", badge]
    if not has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    cmd += ["-filter_complex", fc, "-map", "[out]", "-map", "0:a:0" if has_audio else "2:a",
            "-t", f"{dur:.2f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
            "-x264-params", "ref=1:bframes=0:rc-lookahead=10", "-filter_threads", "1", "-filter_complex_threads", "1",
            "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-movflags", "+faststart", "-threads", "2", out]
    tf._run(cmd, 600)
    return dur


def story(video_url, key, lang="en", seconds=7, upload_url=None, upload_secret=None):
    with tempfile.TemporaryDirectory() as tmp:
        src, out = os.path.join(tmp, "src.mp4"), os.path.join(tmp, "out.mp4")
        with http_requests.get(video_url, stream=True, timeout=180, headers={"User-Agent": "Mozilla/5.0"}) as r:
            r.raise_for_status()
            with open(src, "wb") as f:
                for chunk in r.iter_content(65536):
                    f.write(chunk)
        dur = render(src, out, tmp, lang, seconds)
        size = round(os.path.getsize(out) / 1e6, 1)
        with open(out, "rb") as f:
            r = http_requests.post(f"{upload_url}?key={key}", data=f, timeout=600,
                                   headers={"Authorization": f"Bearer {upload_secret}", "Content-Type": "video/mp4"})
        r.raise_for_status()
        return {"url": r.json()["url"], "key": key, "duration": round(dur, 1), "size_mb": size}

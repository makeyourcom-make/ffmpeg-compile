"""
Story qui annonce un Reel : extrait du Reel dans un cadre, patch "NEW REEL", invitation à aller le voir.

POST /story { "video_url", "key", "lang"?, "seconds"? } -> { url, key, duration, size_mb }
Les textes restent hors des zones couvertes par l'interface (250 px en haut et en bas).
"""

import os
import tempfile

import requests as http_requests
from PIL import Image, ImageDraw, ImageFont

import transform as tf

W, H = 1080, 1920
CW, CH, CY = 720, 1280, 320          # cadre de l'extrait
CX = (W - CW) // 2
YELLOW, INK = (255, 214, 10), (14, 14, 16)
TEXTS = {"en": ("NEW REEL", "WATCH IT ON OUR PROFILE"), "fr": ("NOUVEAU REEL", "À VOIR SUR NOTRE PROFIL")}


def _pill(text, fs, fill, ink, pad, icon, angle=0):
    """Étiquette arrondie avec un triangle de lecture, dessinée en double taille pour des bords nets."""
    s = 2
    font = ImageFont.truetype(tf.FONT_BOLD, fs * s)
    tri = int(fs * 0.8) * s if icon else 0
    gap = int(fs * 0.4) * s if icon else 0
    p = pad * s
    w, h = int(font.getlength(text)) + tri + gap + 2 * p, int(fs * 1.9) * s
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, w - 1, h - 1), radius=h // 4, fill=fill)
    if icon:
        d.polygon([(p, h / 2 - tri / 2), (p, h / 2 + tri / 2), (p + tri * 0.9, h / 2)], fill=ink)
    d.text((p + tri + gap, h / 2), text, font=font, fill=ink, anchor="lm")
    if angle:
        img = img.rotate(angle, expand=True, resample=Image.BICUBIC)
    return img.resize((img.width // s, img.height // s), Image.LANCZOS)


def render(src, out, tmp, lang="en", seconds=7):
    badge_txt, cta_txt = TEXTS.get(lang, TEXTS["en"])
    dur = min(tf._duration(src), float(seconds))
    badge, cta, mask, edge = (os.path.join(tmp, n) for n in ("badge.png", "cta.png", "mask.png", "edge.png"))
    _pill(badge_txt, 84, YELLOW, INK, 44, True, angle=4).save(badge)
    _pill(cta_txt, 42, (255, 255, 255), INK, 40, False).save(cta)
    m = Image.new("L", (CW * 2, CH * 2), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, CW * 2 - 1, CH * 2 - 1), radius=88, fill=255)
    m.resize((CW, CH), Image.LANCZOS).save(mask)
    e = Image.new("RGBA", ((CW + 12) * 2, (CH + 12) * 2), (0, 0, 0, 0))
    ImageDraw.Draw(e).rounded_rectangle((0, 0, e.width - 1, e.height - 1), radius=100, fill=(255, 255, 255, 255))
    e.resize((CW + 12, CH + 12), Image.LANCZOS).save(edge)

    has_audio = bool(tf._run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                              "stream=codec_type", "-of", "csv=p=0", src], 30).stdout.strip())
    fc = (
        "[0:v]fps=30,setsar=1,split=2[a][b];"
        # fond : flou calculé en petit pour ménager la mémoire
        "[a]scale=180:320:force_original_aspect_ratio=increase,crop=180:320,boxblur=8:2,"
        f"eq=brightness=-0.18,scale={W}:{H}:flags=bicubic[bg];"
        f"[b]scale={CW}:{CH}:force_original_aspect_ratio=increase,crop={CW}:{CH},format=yuva420p[v];"
        "[1:v]format=gray[m];[v][m]alphamerge[card];"
        f"[bg][2:v]overlay={CX - 6}:{CY - 6}[x0];[x0][card]overlay={CX}:{CY}[x1];"
        "[x1][3:v]overlay=x=(W-w)/2:y='262+9*sin(2*PI*t/1.4)':eval=frame[x2];"
        f"[x2][4:v]overlay=x=(W-w)/2:y='{CY + CH - 52}-6*sin(2*PI*t/1.4)':eval=frame,format=yuv420p[out]"
    )
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src]
    for p in (mask, edge, badge, cta):
        cmd += ["-loop", "1", "-framerate", "30", "-i", p]
    if not has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    cmd += ["-filter_complex", fc, "-map", "[out]", "-map", "0:a:0" if has_audio else "5:a",
            "-t", f"{dur:.2f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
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

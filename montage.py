"""
Montage rythmé de deux clips (style des comptes d'inspiration) : plans courts calés sur le moteur,
recadrages autour de la voiture, titre bref, vrai son de chaque clip, ni musique ajoutée ni sous-titres.

POST /montage { files: [{id, name}], gemini_key, key, source_key } (jusqu'à 8 candidats OneDrive)
 -> { url, key, source_url, used_ids, hook, caption, title, duration, shots }
Un plan = un encodage ; l'assemblage final est une simple copie (mémoire et processeur limités sur Render).
"""

import array
import base64
import json
import math
import os
import re
import tempfile
import subprocess

import requests as http_requests

import transform as tf

W, H, FPS = 1080, 1920, 30
MAX_SRC = 16.0                       # secondes regardées par clip
STEP = 0.5                           # une image analysée toutes les 0,5 s
# (clip, durée, cadrage) : A = clip principal, B = second
DUO = [("A", .9, "left"), ("A", 1.1, "wide"), ("B", .7, "left"), ("B", .8, "wide"), ("A", .9, "right"),
       ("A", .8, "mid"), ("B", .7, "right"), ("A", .85, "wide"), ("A", .9, "left"), ("B", 2.2, "mid")]

PICK = """You edit a car-culture short-video account. Below are {n} short clips (index, 4 frames, soundtrack).
Pick the TWO best clips for a fast "engine vs engine" edit that uses only their real sound.
A clip is usable ONLY if: a real engine/exhaust is clearly heard, no music, no dominant talking, no large text burned
into the picture, one main car clearly visible. Prefer two clearly different cars. If fewer than two are usable, return the usable ones only.
Return STRICT JSON:
{{"usable": [indexes of every usable clip], "pick": [best index, second index],
"cars": [{{"name": "MAKE MODEL", "engine": "V12|V8|V10|I6|... or empty", "sure": true/false}} for each pick, same order],
"hook": "on-screen question, max 4 words, uppercase, no emoji (examples: V12 OR V8? / WHICH ONE WINS? / PICK YOUR SOUND)",
"caption": "line 1 naming the duel, then ONE question, then 5 hashtags; max 220 characters",
"title": "3-5 words title case"}}
"sure" is true only if badge, shape or well-known design make model AND engine certain. If not sure for both cars, the hook,
caption and title must not name any model or engine. Never invent facts."""

HEAR = """Listen carefully to this short car video soundtrack. Return STRICT JSON, one object:
{"voice_at": [[start, end], ...] seconds where someone clearly talks, shouts or sings near the microphone (ignore faint bystanders; [] if none),
"engine": 0-10 how loud and clear a real engine/exhaust is, "music": 0-10 how present music is}"""
SEE = """These are 4 frames of ONE car clip. Return STRICT JSON, one single object for the whole clip:
{"big_text": true if large text, a ranking or captions are burned into the picture (ignore plates, signs, badges, tiny watermarks)}"""
MAX_FILES, ENOUGH = 8, 3               # clips examinés au plus ; on s'arrête dès que 3 conviennent

BOX = """These images are consecutive frames of one clip. For EVERY image give the bounding box of the main car as
[ymin, xmin, ymax, xmax] on a 0-1000 scale, or null if the car is tiny, cut off, or partly hidden
behind a pole, a person or another vehicle. Return STRICT JSON: a list of exactly {n} entries."""


def _ask(parts, key):
    r = http_requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{tf.GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": key}, timeout=150,
        json={"contents": [{"parts": parts}], "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}})
    if not r.ok:
        raise RuntimeError(f"Gemini {r.status_code}")
    return json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])


def _usable(clip, audio, key):
    """Vrai moteur net sans musique, pas de gros texte, voiture visible assez longtemps hors des passages où l'on parle."""
    if min(clip["w"], clip["h"] * 9 / 16) < 600:       # plein écran vertical : trop flou en dessous
        return "définition"
    h = _ask([{"text": HEAR}, _b64(audio, "audio/mp3")], key)
    voice = [(float(v[0]), float(v[1])) for v in h.get("voice_at") or [] if isinstance(v, list) and len(v) == 2]
    if float(h.get("engine", 0)) < 7 or float(h.get("music", 10)) > 3:
        return "son"
    if sum(max(0, b - a) for a, b in voice) > .4 * clip["dur"]:
        return "voix"
    v = _ask([{"text": SEE}] + [_b64(f, "image/jpeg") for f in _four(clip)], key)
    if isinstance(v, list):
        v = {"big_text": any(x.get("big_text") is not False for x in v)}
    if v.get("big_text") is not False:
        return "texte"
    clip["boxes"] = _boxes(clip, key)
    clip["voice"] = [(a - .3, b + .3) for a, b in voice]
    return None if _windows(clip, [2.2, .8, .7, .7]) else "voiture peu visible"


def _four(clip):
    fr = clip["frames"]
    return [fr[int((len(fr) - 1) * q)] for q in (.05, .35, .65, .95)]


def _b64(path, mime):
    return {"inline_data": {"mime_type": mime, "data": base64.b64encode(open(path, "rb").read()).decode()}}


def _envelope(src):
    """Volume en dB, une valeur par 0,1 s."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-t", str(MAX_SRC), "-i", src, "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                         capture_output=True, timeout=120).stdout
    a = array.array("h", raw[:len(raw) // 2 * 2])
    n = 800
    return [20 * math.log10(max(1.0, math.sqrt(sum(x * x for x in a[i:i + n]) / n)) / 32768) for i in range(0, len(a) - n, n)]


def _prepare(src, tmp, i):
    """Images régulières + dimensions affichées."""
    from PIL import Image
    d = os.path.join(tmp, f"f{i}")
    os.makedirs(d)
    tf._run(["ffmpeg", "-y", "-v", "error", "-threads", "1", "-t", str(MAX_SRC), "-i", src, "-an",
             "-vf", f"fps={1 / STEP},scale=360:-2", "-q:v", "6", os.path.join(d, "%03d.jpg")], 240)
    frames = [os.path.join(d, f) for f in sorted(os.listdir(d))]
    if len(frames) < 6:
        raise RuntimeError("clip trop court")
    with Image.open(frames[0]) as im:
        ratio = im.width / im.height
    w, h = [int(x) for x in re.findall(r"\d+", tf._run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", src], 30).stdout)[:2]]
    if (w / h - 1) * (ratio - 1) < 0:      # vidéo tournée par métadonnée
        w, h = h, w
    return {"frames": frames, "w": w, "h": h, "dur": min(tf._duration(src), MAX_SRC), "env": _envelope(src)}


def _boxes(clip, key):
    fr = clip["frames"]
    parts = [{"text": BOX.format(n=len(fr))}] + [_b64(f, "image/jpeg") for f in fr]
    raw = _ask(parts, key)
    if not isinstance(raw, list):
        raise RuntimeError("cadres illisibles")
    out = []
    for b in raw[:len(fr)]:
        if isinstance(b, dict):
            b = b.get("box_2d") or b.get("box")
        ok = isinstance(b, list) and len(b) == 4 and all(isinstance(v, (int, float)) and 0 <= v <= 1000 for v in b)
        if ok and b[2] > b[0] and b[3] > b[1] and (b[3] - b[1]) >= 180:
            out.append([v / 1000 for v in b])
        else:
            out.append(None)
    return out + [None] * (len(fr) - len(out))


def _box_at(clip, t):
    i = min(len(clip["boxes"]) - 1, max(0, int(round(t / STEP))))
    return clip["boxes"][i]


def _windows(clip, lengths):
    """Place chaque durée sur un passage fort, en commençant sur un coup d'accélérateur, sans réutiliser une image."""
    env, used, res = clip["env"], [], []
    for k in sorted(range(len(lengths)), key=lambda k: -lengths[k]):
        d, best = lengths[k], None
        for s in range(0, int((clip["dur"] - d - .1) * 10) + 1):
            t = s / 10
            if any(t < b and a < t + d for a, b in used + clip.get("voice", [])):
                continue
            if not (_box_at(clip, t + .1) and _box_at(clip, t + d / 2)):
                continue
            seg = env[s:s + max(1, round(d * 10))]
            if not seg:
                continue
            before = env[max(0, s - 3):s] or seg[:1]
            attack = max(0, min(12, sum(seg[:3]) / len(seg[:3]) - sum(before) / len(before)))
            score = sum(seg) / len(seg) + .5 * attack
            if best is None or score > best[0]:
                best = (score, t)
        if best is None:
            return None
        used.append((best[1], best[1] + d))
        res.append((best[1], d, best[0]))
    return res


def _plan(a, b):
    """Liste de plans (clip, début, durée, cadrage) ; repli sur moins de plans si un clip est court."""
    clips = {"A": a, "B": b}
    pattern = DUO if b else [("A", d, c) for _, d, c in DUO[:8]]
    while len(pattern) >= 6:
        placed = {}
        for name in ("A", "B"):
            ls = [d for c, d, _ in pattern if c == name]
            if ls:
                placed[name] = _windows(clips[name], ls)
        if all(placed.values()):
            for name in placed:
                placed[name] = sorted(placed[name])
            # le premier plan de la vidéo = le passage court le plus fort du clip A
            first = max((w for w in placed["A"] if abs(w[1] - pattern[0][1]) < .25), key=lambda w: w[2], default=placed["A"][0])
            placed["A"].remove(first)
            placed["A"].insert(0, first)
            # le long plan final reste à la fin
            if b and pattern[-1][0] == "B":
                placed["B"].sort(key=lambda w: (w[1] > 1.5, w[0]))
            return [(c, *placed[c].pop(0)[:2], crop) for c, _, crop in pattern]
        mid = len(pattern) // 2
        pattern = pattern[:mid] + pattern[mid + 1:]
    raise RuntimeError("pas assez de passages exploitables")


def _crop(clip, t, d, mode):
    """Fenêtre 9:16 (x, y, l, h en pixels source) autour de la voiture."""
    seen = [b for b in (_box_at(clip, t + .1), _box_at(clip, t + d / 2), _box_at(clip, t + d - .1)) if b]
    if mode in ("wide", "mid"):                        # toute la trajectoire de la voiture pendant le plan
        y0, x0, y1, x1 = (min(b[0] for b in seen), min(b[1] for b in seen), max(b[2] for b in seen), max(b[3] for b in seen))
    else:
        y0, x0, y1, x1 = seen[len(seen) // 2]
    w, h = clip["w"], clip["h"]
    full = min(w, h * 9 / 16)                          # largeur 9:16 maximale
    car = (x1 - x0) * w
    zmax = max(1.0, min(2.2, full / 490))              # on n'agrandit pas au point de flouter
    width = {"wide": car * 1.35, "mid": car * 1.1}.get(mode, car * .72)
    width = min(full, max(full / zmax, width))
    cx = {"left": x0 * w + width * .42, "right": x1 * w - width * .42}.get(mode, (x0 + x1) / 2 * w)
    cy = (y0 + y1) / 2 * h
    ch = width * 16 / 9
    x = min(max(0, cx - width / 2), w - width)
    y = min(max(0, cy - ch * .52), h - ch)
    return [int(v) // 2 * 2 for v in (x, y, width, ch)]


def _text(text, y, size, width, lines=2):
    font = f"fontfile='{tf.FONT_BOLD.replace(':', chr(92) + ':')}':"
    ls, fs = tf._fit(text, width, size, lines)
    return [f"drawtext={font}text='{tf._ff_escape(l)}':fontsize={fs}:fontcolor=white:borderw=6:bordercolor=black:"
            f"x=(w-text_w)/2:y={y + i * (fs + 18)}" for i, l in enumerate(ls)]


def render(plan, clips, hook, labels, tmp, out):
    parts, t, seen = [], 0.0, {}
    for i, (name, start, d, mode) in enumerate(plan):
        c, n = clips[name], round(d * FPS)
        x, y, w, h = _crop(c, start, d, mode)
        vf = [f"crop={w}:{h}:{x}:{y}", f"fps={FPS}",
              # poussée lente : la fenêtre recadrée grossit de 6 % pendant le plan
              f"scale=w='2*trunc({W}*(1+0.06*t/{d:.2f})/2)':h='2*trunc({H}*(1+0.06*t/{d:.2f})/2)':eval=frame",
              f"crop={W}:{H}", "setsar=1", "eq=contrast=1.06:saturation=1.12"]
        if i < 2:
            vf += _text(hook, 330, 130, 940)
        seen[name] = seen.get(name, 0) + 1
        if labels.get(name) and seen[name] <= 2:
            vf += _text(labels[name], 1420, 54, 940, 1)
        p = os.path.join(tmp, f"p{i}.mp4")
        tf._run(["ffmpeg", "-y", "-v", "error", "-threads", "1", "-ss", f"{start:.2f}", "-i", c["src"], "-an", "-vf", ",".join(vf + ["format=yuv420p"]),
                 "-frames:v", str(n), "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                 "-x264-params", "ref=1:bframes=0:rc-lookahead=10", "-filter_threads", "1", "-threads", "2", "-video_track_timescale", "15360", p], 300)
        parts.append(p)
        t += n / FPS
    lst = os.path.join(tmp, "l.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{p.replace(chr(92), '/')}'\n" for p in parts)
    # son : les mêmes passages, dans le même ordre, niveau égalisé entre les deux clips
    ins, fc, lab = [], [], ""
    for i, (name, start, d, _) in enumerate(plan):
        d = round(d * FPS) / FPS
        e = clips[name]["env"]
        seg = sorted(e)[int(len(e) * .5):]
        gain = max(-8, min(12, -16 - sum(seg) / len(seg)))
        ins += ["-ss", f"{start:.2f}", "-t", f"{d + .05:.3f}", "-vn", "-i", clips[name]["src"]]
        fc.append(f"[{i}:a]aresample=44100,aformat=channel_layouts=stereo,volume={gain:.1f}dB,afade=t=in:d=0.02,"
                  f"afade=t=out:st={d - .03:.3f}:d=0.03,apad,atrim=duration={d:.4f},asetpts=PTS-STARTPTS[a{i}]")
        lab += f"[a{i}]"
    fc.append(f"{lab}concat=n={len(plan)}:v=0:a=1,loudnorm=I=-14:TP=-1.5:LRA=11,aresample=44100[a]")
    snd = os.path.join(tmp, "s.m4a")
    tf._run(["ffmpeg", "-y", "-v", "error", *ins, "-filter_complex", ";".join(fc), "-map", "[a]", "-c:a", "aac", "-b:a", "192k", snd], 200)
    tf._run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst, "-i", snd, "-map", "0:v", "-map", "1:a",
             "-c", "copy", "-movflags", "+faststart", out], 120)
    return t


def build(srcs, gemini_key, tmp, out):
    """srcs : chemins locaux, ou fonctions qui téléchargent et rendent le chemin. Retourne les métadonnées ; pick = index des clips utilisés."""
    clips, parts = {}, []
    for i, s in enumerate(srcs[:MAX_FILES]):
        if len(clips) >= ENOUGH:
            break
        try:
            s = s() if callable(s) else s
            audio_dir = os.path.join(tmp, f"a{i}")
            os.makedirs(audio_dir)
            audio = tf._audio(s, audio_dir)
            c = _prepare(s, tmp, i)
            why = _usable(c, audio, gemini_key) if audio else "muet"
            if why:
                tf.logger.info(f"[montage] clip {i} écarté : {why}")
                os.remove(s) if s.startswith(tmp) else None
                continue
        except Exception as e:
            tf.logger.warning(f"[montage] clip {i} écarté : {str(e)[:120]}")
            continue
        c["src"] = s
        clips[i] = c
        parts += [{"text": f"CLIP {i}"}] + [_b64(f, "image/jpeg") for f in _four(c)] + [_b64(audio, "audio/mp3")]
    if len(clips) < 2:
        raise RuntimeError("moins de deux clips avec un vrai son moteur")
    m = _ask([{"text": PICK.format(n=len(clips))}] + parts, gemini_key)
    usable = [i for i in m.get("usable", []) if i in clips]
    pick = [i for i in dict.fromkeys(m.get("pick", [])) if i in usable][:2]
    if len(pick) < 2:
        raise RuntimeError("moins de deux clips avec un vrai son moteur")
    for k in ("hook", "caption", "title"):
        if not isinstance(m.get(k), str) or not m[k].strip():
            raise RuntimeError(f"Gemini: {k} manquant")
    cars = [c if isinstance(c, dict) else {} for c in (m.get("cars") or [])][:2]
    sure = len(cars) == 2 and all(c.get("sure") is True and c.get("name") for c in cars)
    info = dict(zip(pick, cars)) if sure else {}
    order = sorted(pick, key=lambda i: -sum(bool(b) for b in clips[i]["boxes"]))   # le clip A fournit plus de plans
    ab = {"A": clips[order[0]], "B": clips[order[1]]}
    labels = {n: " | ".join(x for x in (str(info[i]["name"]), str(info[i].get("engine") or "")) if x).upper()[:34]
              for n, i in zip("AB", order) if i in info}
    plan = _plan(ab["A"], ab["B"])
    hook = re.sub(r"[\"'#*]", "", m["hook"]).strip().upper()[:32]
    if not hook.endswith("?") and re.match(r"(WHICH|WHO|WHAT)\b|.*\bOR\b", hook):
        hook += "?"
    dur = render(plan, ab, hook, labels, tmp, out)
    return {"pick": order, "hook": hook, "caption": m["caption"].strip()[:300], "title": m["title"].strip()[:60],
            "labels": labels, "duration": round(dur, 1), "shots": len(plan), "plan": [(n, round(s, 1), d, c) for n, s, d, c in plan]}


def _put(path, key, url, secret):
    with open(path, "rb") as f:
        r = http_requests.post(f"{url}?key={key}", data=f, timeout=600,
                               headers={"Authorization": f"Bearer {secret}", "Content-Type": "video/mp4"})
    r.raise_for_status()
    return r.json()["url"]


def montage(files, gemini_key, key, source_key, token, upload_url, upload_secret):
    with tempfile.TemporaryDirectory() as tmp:
        def fetch(i, f):
            def go():
                p = os.path.join(tmp, f"src{i}.mp4")
                with http_requests.get(f"https://graph.microsoft.com/v1.0/me/drive/items/{f['id']}/content",
                                       headers={"Authorization": f"Bearer {token}"}, stream=True, timeout=120) as r:
                    r.raise_for_status()
                    with open(p, "wb") as o:
                        for chunk in r.iter_content(65536):
                            o.write(chunk)
                return p
            return go
        out = os.path.join(tmp, "out.mp4")
        m = build([fetch(i, f) for i, f in enumerate(files)], gemini_key, tmp, out)
        pick = m.pop("pick")
        m["source_url"] = _put(os.path.join(tmp, f"src{pick[0]}.mp4"), source_key, upload_url, upload_secret)   # clip sans texte, pour la couverture
        m["url"] = _put(out, key, upload_url, upload_secret)
        m.update(key=key, used_ids=[files[i]["id"] for i in pick], used=[files[i].get("name", "") for i in pick],
                 size_mb=round(os.path.getsize(out) / 1e6, 1))
        return m

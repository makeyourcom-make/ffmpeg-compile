"""
Duel de deux moteurs : chaque voiture joue un passage CONTINU qui contient toute la montée en régime
(avant la montée -> fin du rugissement, 4 à 11 s), son jamais coupé. Seule l'image change
de cadrage, en restant synchronisée. Titre bref, vrai son de chaque clip, ni musique ajoutée ni sous-titres.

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
import threading
import subprocess

import requests as http_requests

import transform as tf

W, H, FPS = 1080, 1920, 30
MAX_SRC = 16.0                       # secondes regardées par clip
STEP = 0.5                           # une image analysée toutes les 0,5 s
SOLO_MIN, SOLO_MAX = 4.0, 11.0        # durée du passage moteur de chaque voiture
MODES = ("wide", "left", "wide", "right", "mid")
# Formats du soir (le son reste continu dans tous) : nombre de voitures, clips à réunir
FORMATS = {"duel": (2, 3), "solo": (1, 2), "details": (1, 3), "trio": (3, 4)}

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

STYLE = {
    "solo": """ONE car, one long immersive take of a full acceleration. Pick the clip with the most impressive, cinematic pull.
"hook": 2-4 words that make people turn the sound on and wait, uppercase (examples: SOUND ON / WAIT FOR IT / THAT V10 THOUGH).
"caption": line 1 about this car or its sound, then ONE question, then 5 hashtags; max 220 characters""",
    "details": """ONE car shown in fast detail cuts (lights, wheels, rear, stance) before it pulls away. Pick the best looking, sharpest car.
"hook": empty string "" (this format has no headline).
"caption": line 1 presenting the car and what stands out in its look, then ONE question, then 5 hashtags; max 220 characters""",
    "trio": """THREE different cars, one after the other, viewers vote for 1, 2 or 3. Pick the three most different sounds.
"hook": 2-4 words inviting to vote, uppercase (examples: 1, 2 OR 3? / RANK THESE / PICK YOUR SOUND).
"caption": line 1 asking to vote 1, 2 or 3 by sound, then one short line, then 5 hashtags; max 220 characters"""}
PICK_STYLE = """You edit a car-culture short-video account that uses only real engine sound. Below are {n} short clips (index, 4 frames, soundtrack).
Tonight's format: {style}.
Return STRICT JSON:
{{"usable": [indexes of clips with a clear engine, no music, no dominant talking, one main car visible], "pick": [exactly {k} index(es), best first],
"cars": [{{"name": "MAKE MODEL", "engine": "V12|V8|V10|I6|... or empty", "sure": true/false}} for each pick, same order],
"hook": "...", "caption": "...", "title": "3-5 words title case"}}
"sure" is true only if badge, shape or well-known design make model AND engine certain. If not sure, the hook, caption and
title must not name any model or engine. Never invent facts or figures. No emoji in the hook."""
HEAR = """Listen carefully to this short car video soundtrack. Return STRICT JSON, one object:
{"voice_at": [[start, end], ...] seconds where someone clearly talks, shouts or sings near the microphone (ignore faint bystanders; [] if none),
"engine": 0-10 how loud and clear a real engine/exhaust is, "music": 0-10 how present music is}"""
PASSAGE = """Listen to this short passage, meant to showcase one car's engine. Return STRICT JSON, one object:
{"human": 0-10 how noticeable human voices are (talking, shouting, cheering, whooping, laughing),
"engine": 0-10 how loud, clear and enjoyable the engine/exhaust is}"""
EVENTS = """Listen to this car clip soundtrack. List every distinct engine event in order. Return STRICT JSON:
{"events": [{"start": s, "peak": s, "end": s, "what": "acceleration" | "rev" | "pass-by" | "idle" | "decel"}]}
start = when the revs begin to climb, end = when the roar has completely finished (lift-off or faded away in the distance).
Seconds with one decimal."""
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
    for _ in range(3):                                 # une écoute isolée se trompe parfois : on réessaie
        ev = _ask([{"text": EVENTS}, _b64(audio, "audio/mp3")], key)
        clip["solo"] = _solo(clip, (ev.get("events") if isinstance(ev, dict) else ev) or [])
        if clip["solo"]:
            break
    if not clip["solo"]:
        return "pas d'accélération entière avec la voiture visible"
    t, d, _ = clip["solo"]
    part = audio + ".part.mp3"
    tf._run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-t", f"{d:.2f}", "-i", audio, "-ac", "1", "-b:a", "64k", part], 60)
    p = _ask([{"text": PASSAGE}, _b64(part, "audio/mp3")], key)
    tf.logger.info(f"[montage] passage {t:.1f}+{d:.1f} : {p}")
    return None if float(p.get("human", 10)) <= 5 and float(p.get("engine", 0)) >= 7 else "passage : voix ou moteur faible"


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


def _solo(clip, events):
    """Passage continu couvrant des accélérations ENTIÈRES : un peu avant la montée, jusqu'à la fin du rugissement. (début, durée, note)"""
    env, best = clip["env"], None
    stop = min(clip["dur"], len(env) / 10) - .1
    level = lambda t: sum(env[max(0, int(t * 10) - 3):int(t * 10) + 3] or [-60]) / len(env[max(0, int(t * 10) - 3):int(t * 10) + 3] or [-60])
    ev = []
    for e in events:
        try:
            a, p, b = float(e["start"]), float(e["peak"]), float(e["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if e.get("what") in ("acceleration", "rev", "pass-by") and 0 <= a <= p <= b and a < stop:
            ev.append((a, min(p, stop), min(b, stop)))
    if not ev:
        return None
    top = max(level(p) for _, p, _ in ev)
    for i in range(len(ev)):
        for j in range(i, len(ev)):
            a, b = max(0, ev[i][0] - .6), ev[j][2]
            while b < stop and level(b) > top - 13 and (j + 1 == len(ev) or b < ev[j + 1][0]):   # ça rugit encore : on continue
                b = min(stop, b + .1)
            if b - a > SOLO_MAX:
                if j > i:
                    continue
                a = b - SOLO_MAX                       # trop long : on raccourcit l'attente, jamais la fin
            d = b - a
            peak = max((level(p), p) for _, p, _ in ev[i:j + 1])[1]
            if d < SOLO_MIN or a > peak - .8 or level(peak) < top - 4:
                continue
            climb = [_box_at(clip, a + x * STEP) for x in range(int((peak - a) / STEP) + 1)]
            seen = [_box_at(clip, a + x * STEP) for x in range(int(d / STEP) + 1)]
            if sum(map(bool, climb)) < .5 * len(climb) or sum(map(bool, seen)) < .4 * len(seen):
                continue
            seg = env[int(a * 10):int(b * 10)]
            score = sum(max(v, top - 25) for v in seg) / len(seg) - top + .4 * d - 10 * (1 - sum(map(bool, climb)) / len(climb))
            if best is None or score > best[2]:
                best = (round(a, 2), round(d, 2), score)
    return best


def _shots(name, clip):
    """Cadrages du passage : changement toutes les 1,6 à 2,6 s, posé sur un coup d'accélérateur. Le temps reste continu."""
    start, d, _ = clip["solo"]
    env, out, t, k = clip["env"], [], start, 0
    end = start + d
    while end - t > 3.2:
        def attack(x):
            i = int(round(x * 10))
            a, b = env[i:i + 3], env[max(0, i - 3):i]
            return sum(a) / len(a) - sum(b) / len(b) if a and b else 0
        nxt = max((t + 1.6 + i / 10 for i in range(11) if end - (t + 1.6 + i / 10) >= 1.4), key=attack)
        out.append((name, t, nxt - t, MODES[k % len(MODES)]))
        t, k = nxt, k + 1
    out.append((name, t, end - t, MODES[k % len(MODES)]))
    return out


def _details(name, clip):
    """Coupes rapides sur les détails de LA voiture, puis l'accélération en image réelle. Le son, lui, est continu : celui du passage."""
    start, d, _ = clip["solo"]
    end, env = start + d, clip["env"]
    peak = max(range(int(start * 10), max(int(start * 10) + 1, int(end * 10))), key=lambda i: env[i] if i < len(env) else -90) / 10
    cut = min(end - 2.0, max(start + 2.4, min(peak - .4, start + 5)))      # fin des coupes : juste avant le plein régime
    good = [x * STEP for x, b in enumerate(clip["boxes"]) if b and x * STEP + .7 < clip["dur"]]
    if len(good) < 4:
        return _shots(name, clip)
    n = max(3, round((cut - start) / .62))
    each, out = (cut - start) / n, []
    for k in range(n):                                                      # instants répartis, cadrage différent à chaque coupe
        t = good[(k * max(1, len(good) // 4) + k // 4) % len(good)] + .2 * (k // 4)
        out.append((name, min(t, clip["dur"] - each - .1), each, ("close-left", "wide", "close-right", "left", "wide", "right")[k % 6]))
    rest = {**clip, "solo": (cut, end - cut, 0)}
    return out + _shots(name, rest)


def _crop(clip, t, d, mode):
    """Fenêtre 9:16 (x, y, l, h en pixels source) autour de la voiture."""
    at = [_box_at(clip, t + x * d / 4) for x in range(5)]
    seen = [b for b in at if b]
    if len(seen) < 4:                                  # voiture perdue un instant : plan large
        mode = "wide"
    if not seen:
        i = int(round((t + d / 2) / STEP))
        seen = [min(((abs(j - i), b) for j, b in enumerate(clip["boxes"]) if b), key=lambda v: v[0])[1]]
    if mode in ("wide", "mid"):                        # toute la trajectoire de la voiture pendant le plan
        y0, x0, y1, x1 = (min(b[0] for b in seen), min(b[1] for b in seen), max(b[2] for b in seen), max(b[3] for b in seen))
    else:
        y0, x0, y1, x1 = seen[len(seen) // 2]
    w, h = clip["w"], clip["h"]
    full = min(w, h * 9 / 16)                          # largeur 9:16 maximale
    car = (x1 - x0) * w
    zmax = max(1.0, min(2.2, full / 490))              # on n'agrandit pas au point de flouter
    width = {"wide": car * 1.35, "mid": car * 1.1, "close-left": car * .48, "close-right": car * .48}.get(mode, car * .72)
    width = min(full, max(full / zmax, width))
    if len(seen) < 3:                                  # voiture trop peu repérée : on garde toute l'image
        width = full
    cx = {"left": x0 * w + width * .42, "right": x1 * w - width * .42}.get(mode.replace("close-", ""), (x0 + x1) / 2 * w)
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


def render(plan, clips, hook, labels, tmp, out, keep_labels=False):
    parts, t, seen = [], 0.0, {}
    for i, (name, start, d, mode) in enumerate(plan):
        c, n = clips[name], round(d * FPS)
        x, y, w, h = _crop(c, start, d, mode)
        vf = [f"crop={w}:{h}:{x}:{y}", f"fps={FPS}",
              # poussée lente : la fenêtre recadrée grossit de 6 % pendant le plan
              f"scale=w='2*trunc({W}*(1+0.06*t/{d:.2f})/2)':h='2*trunc({H}*(1+0.06*t/{d:.2f})/2)':eval=frame",
              f"crop={W}:{H}", "setsar=1", "eq=contrast=1.06:saturation=1.12"]
        if i == 0 and hook:
            vf += [x + ":enable='lt(t,2)'" for x in _text(hook, 330, 130, 940)]
        if labels.get(name) and keep_labels:
            vf += _text(labels[name], 1420, 60, 940, 1)
        elif labels.get(name) and seen.get(name, 0) < 2.4:      # nom de la voiture : les 2,5 premières secondes
            vf += [x + f":enable='lt(t,{2.5 - seen.get(name, 0):.2f})'" for x in _text(labels[name], 1420, 54, 940, 1)]
        seen[name] = seen.get(name, 0) + d
        p = os.path.join(tmp, f"p{i}.mp4")
        tf._run(["ffmpeg", "-y", "-v", "error", "-threads", "1", "-ss", f"{start:.2f}", "-i", c["src"], "-an", "-vf", ",".join(vf + ["format=yuv420p"]),
                 "-frames:v", str(n), "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                 "-x264-params", "ref=1:bframes=0:rc-lookahead=10", "-filter_threads", "1", "-threads", "2", "-video_track_timescale", "15360", p], 300)
        parts.append(p)
        t += n / FPS
    lst = os.path.join(tmp, "l.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{p.replace(chr(92), '/')}'\n" for p in parts)
    # son : un seul morceau par voiture, jamais coupé ; volume fixe pour garder la montée en régime
    ins, fc, lab = [], [], ""
    for i, name in enumerate(dict.fromkeys(p[0] for p in plan)):
        mine = [p for p in plan if p[0] == name]
        start, d = clips[name]["solo"][0], sum(round(p[2] * FPS) for p in mine) / FPS
        e = clips[name]["env"][int(start * 10):int((start + d) * 10)]
        top = sorted(e)[int(len(e) * .6):]
        gain = max(-8, min(14, -12 - sum(top) / len(top)))
        ins += ["-ss", f"{start:.2f}", "-t", f"{d + .05:.3f}", "-vn", "-i", clips[name]["src"]]
        fc.append(f"[{i}:a]aresample=44100,aformat=channel_layouts=stereo,volume={gain:.1f}dB,afade=t=in:d=0.04,"
                  f"afade=t=out:st={d - .3:.3f}:d=0.3,apad,atrim=duration={d:.4f},asetpts=PTS-STARTPTS[a{i}]")
        lab += f"[a{i}]"
    fc.append(f"{lab}concat=n={len(ins) // 7}:v=0:a=1,alimiter=limit=0.84:attack=5:release=80:level=false,aresample=44100[a]")
    snd = os.path.join(tmp, "s.m4a")
    tf._run(["ffmpeg", "-y", "-v", "error", *ins, "-filter_complex", ";".join(fc), "-map", "[a]", "-c:a", "aac", "-b:a", "192k", snd], 200)
    tf._run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst, "-i", snd, "-map", "0:v", "-map", "1:a",
             "-c", "copy", "-movflags", "+faststart", out], 120)
    return t


def build(srcs, gemini_key, tmp, out, fmt="duel"):
    """srcs : chemins locaux, ou fonctions qui téléchargent et rendent le chemin. Retourne les métadonnées ; pick = index des clips utilisés."""
    clips, parts = {}, []
    cars_n, enough = FORMATS[fmt]
    for i, s in enumerate(srcs[:MAX_FILES]):
        if len(clips) >= enough:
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
    if fmt != "solo" and 0 < len(clips) < cars_n:      # pas assez de voitures ce soir : format plus simple
        fmt = "duel" if len(clips) >= 2 else "solo"
        cars_n = FORMATS[fmt][0]
    if len(clips) < cars_n:
        raise RuntimeError(f"{fmt} : {len(clips)} clip(s) valable(s) sur {cars_n}")
    long = [i for i in clips if clips[i]["solo"][1] >= 7]
    if fmt == "solo" and long and len(long) < len(clips):            # une voiture seule : il faut un long passage
        keep, parts2 = long, []
        for q in range(0, len(parts), len(parts) // len(clips)):
            if list(clips)[q // (len(parts) // len(clips))] in keep:
                parts2 += parts[q:q + len(parts) // len(clips)]
        clips, parts = {i: clips[i] for i in keep}, parts2
    ask = PICK.format(n=len(clips)) if fmt == "duel" else PICK_STYLE.format(n=len(clips), k=cars_n, style=STYLE[fmt])
    m = _ask([{"text": ask}] + parts, gemini_key)
    usable = [i for i in m.get("usable", []) if i in clips]
    pick = [i for i in dict.fromkeys(m.get("pick", [])) if i in usable][:cars_n]
    if len(pick) < cars_n:
        raise RuntimeError(f"{fmt} : choix incomplet")
    for k in ("hook", "caption", "title"):
        if not isinstance(m.get(k), str) or not (m[k].strip() or (k == "hook" and fmt == "details")):
            raise RuntimeError(f"Gemini: {k} manquant")
    cars = [c if isinstance(c, dict) else {} for c in (m.get("cars") or [])][:cars_n]
    sure = len(cars) == cars_n and all(c.get("sure") is True and c.get("name") for c in cars)
    info = dict(zip(pick, cars)) if sure else {}
    order = sorted(pick, key=lambda i: -clips[i]["solo"][2])                       # le meilleur moteur ouvre la vidéo
    if fmt == "trio":
        order = order[1:] + order[:1]                  # le meilleur son en dernier : on reste jusqu'au bout
    ab = dict(zip("ABC", (clips[i] for i in order)))
    labels = {n: " | ".join(x for x in (str(info[i]["name"]), str(info[i].get("engine") or "")) if x).upper()[:34]
              for n, i in zip("ABC", order) if i in info}
    if fmt == "trio":
        labels = {n: f"{k + 1}" + (f" | {labels[n]}" if n in labels else "") for k, n in enumerate(ab)}
    if fmt == "details":
        plan = _details("A", ab["A"])
    elif fmt == "solo":                                # plans longs : un seul changement de cadrage au plus
        t, d, _ = ab["A"]["solo"]
        plan = [("A", t, d, "wide")]
    else:
        plan = [p for n in ab for p in _shots(n, ab[n])]
    hook = re.sub(r"[\"'#*]", "", m["hook"]).strip().upper()[:32]
    if not hook.endswith("?") and re.match(r"(WHICH|WHO|WHAT)\b|.*\bOR\b", hook):
        hook += "?"
    dur = render(plan, ab, hook, labels, tmp, out, fmt == "trio")
    return {"format": fmt, "pick": order, "hook": hook, "caption": m["caption"].strip()[:300], "title": m["title"].strip()[:60],
            "labels": labels, "duration": round(dur, 1), "shots": len(plan), "plan": [(n, round(s, 1), d, c) for n, s, d, c in plan]}


def _put(path, key, url, secret):
    with open(path, "rb") as f:
        r = http_requests.post(f"{url}?key={key}", data=f, timeout=600,
                               headers={"Authorization": f"Bearer {secret}", "Content-Type": "video/mp4"})
    r.raise_for_status()
    return r.json()["url"]


_ONE = threading.Lock()


def qualify(video_url, gemini_key):
    """Le clip convient-il à un duel ? Mêmes contrôles que le montage du soir -> { ok, why }."""
    if not _ONE.acquire(blocking=False):               # serveur à 512 Mo : un seul contrôle à la fois
        return {"ok": False, "why": "occupé"}
    try:
        return _qualify(video_url, gemini_key)
    finally:
        _ONE.release()


def _qualify(video_url, gemini_key):
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.mp4")
        with http_requests.get(video_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}, stream=True, timeout=90) as r:
            r.raise_for_status()
            size = 0
            with open(src, "wb") as o:
                for chunk in r.iter_content(65536):
                    size += len(chunk)
                    if size > 60e6:
                        return {"ok": False, "why": "trop lourd"}
                    o.write(chunk)
        dims = sorted(int(x) for x in re.findall(r"\d+", tf._run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                                                  "stream=width,height", "-of", "csv=p=0", src], 30).stdout)[:2])
        if len(dims) < 2 or dims[0] < 600 or dims[1] > 2000:   # avant tout décodage
            return {"ok": False, "why": f"définition {dims}"}
        audio = tf._audio(src, tmp)
        if not audio:
            return {"ok": False, "why": "muet"}
        clip = _prepare(src, tmp, 0)
        why = _usable(clip, audio, gemini_key)
        return {"ok": not why, "why": why or "", "passage": list(clip.get("solo") or [])[:2]}


def montage(files, gemini_key, key, source_key, token, upload_url, upload_secret, fmt="duel"):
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
        m = build([fetch(i, f) for i, f in enumerate(files)], gemini_key, tmp, out, fmt)
        pick = m.pop("pick")
        m["source_url"] = _put(os.path.join(tmp, f"src{pick[0]}.mp4"), source_key, upload_url, upload_secret)   # clip sans texte, pour la couverture
        m["url"] = _put(out, key, upload_url, upload_secret)
        m.update(key=key, used_ids=[files[i]["id"] for i in pick], used=[files[i].get("name", "") for i in pick],
                 size_mb=round(os.path.getsize(out) / 1e6, 1))
        return m

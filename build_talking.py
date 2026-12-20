#!/usr/bin/env python3
"""語り手がスクリーンの横で解説する形式の動画を作る。

    python3 build_talking.py script.json -o out_talk/ \\
        --presenter assets_video/presenter.png --layout assets_video/presenter.json

- 声は build_video.py と同じく VOICEVOX で1行ずつ合成し、実測の長さで並べる
- 口は音声の大きさに合わせて開閉する（1枚絵の口の位置に口の形を描く）
- まばたきは不規則な間隔で入れる
- カメラはほぼ固定で、ごくわずかに寄り引きする
- 各シーンの heading / bullets を、絵の中のスクリーンに映す
- lines を字幕として画面下に焼き込む（video.srt も出す）。読みを開いた語は、台本の
  "caption_replace"（例: {"イーピーエー": "EPA"}）で字幕だけ元の表記に戻せる

layout（JSON）には絵の中の位置を 1920×1080 基準のピクセルで書く:
    {"screen": [x0, y0, x1, y1],
     "mouth": {"cx": .., "cy": .., "w": .., "angle": ..},   # 口の中心は唇の合わせ目
     "eyes": [{"cx": .., "cy": .., "w": .., "h": .., "angle": .., "skin": [x, y]}, ...]}
angle は顔の傾き（度・反時計回り）。skin はまぶたの色を取る頬の位置。

これは AI の動画生成ではない。layout に "motion" があれば、presenter_motion.py で体の揺れ・呼吸・
首のかしげ・うなずき・場面の変わり目の身の乗り出しを付ける（手振りはない）。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from build_video import (GAP_AFTER_LINE, GAP_AFTER_SCENE, ffmpeg_bin, find_font,
                         speaker_credit, synth, wav_duration, wrap, write_silence,
                         write_srt)

W, H = 1920, 1080
FPS = 30
SCREEN_BG = (250, 250, 248)
INK = (31, 28, 26)
ACCENT = (27, 54, 93)       # 紺（スーツに合わせる）


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as w:
        rate = w.getframerate()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        if w.getnchannels() > 1:
            data = data.reshape(-1, w.getnchannels()).mean(axis=1)
    return data.astype(np.float32) / 32768.0, rate


def mouth_levels(samples: np.ndarray, rate: int, n_frames: int) -> np.ndarray:
    """フレームごとの口の開き（0〜1）。音量の包絡線を正規化し、少しなめらかにする。"""
    hop = rate / FPS
    rms = np.zeros(n_frames, dtype=np.float32)
    for i in range(n_frames):
        seg = samples[int(i * hop):int((i + 1) * hop)]
        if seg.size:
            rms[i] = math.sqrt(float(np.mean(seg * seg)))
    voiced = rms[rms > 0.01]
    ref = float(np.percentile(voiced, 90)) if voiced.size else 1.0
    level = np.clip((rms - 0.012) / max(ref - 0.012, 1e-6), 0.0, 1.0)
    # 開きっぱなしに見えないよう、母音の粒ごとに少し揺らす
    out = np.zeros_like(level)
    prev = 0.0
    for i, v in enumerate(level):
        prev = prev * 0.35 + v * 0.65
        out[i] = prev
    return out


def blink_schedule(n_frames: int, seed: int = 7) -> dict[int, float]:
    """フレーム番号 → まぶたの閉じ具合（0〜1）。2.5〜5.5秒おきに約0.15秒のまばたき。"""
    rng = random.Random(seed)
    shape = [0.55, 0.95, 0.95, 0.55]
    sched: dict[int, float] = {}
    t = rng.uniform(1.0, 2.5)
    while True:
        start = int(t * FPS)
        if start + len(shape) >= n_frames:
            return sched
        for k, v in enumerate(shape):
            sched[start + k] = v
        t += rng.uniform(2.5, 5.5)


def render_screen(scene: dict, size: tuple[int, int], font_path: str) -> Image.Image:
    """スクリーンに映すスライド。見出しと箇条書きだけの簡素なもの。
    入りきらないときは、文字を少しずつ小さくして収める（全サイト紹介の長い箇条書きで下が切れたため）。"""
    sw, sh = size
    pad = int(sw * 0.07)
    img = d = None
    for k in range(9):
        scale = 1.0 - 0.05 * k
        img = Image.new("RGB", size, SCREEN_BG)
        d = ImageDraw.Draw(img)
        hf = ImageFont.truetype(font_path, max(14, int(sh * 0.12 * scale)))
        bf = ImageFont.truetype(font_path, max(12, int(sh * 0.085 * scale)))
        d.rectangle([0, 0, sw, int(sh * 0.025)], fill=ACCENT)
        y = int(sh * 0.12 * scale)
        for line in wrap_ja(d, scene["heading"], hf, sw - pad * 2)[:3]:
            d.text((pad, y), line, font=hf, fill=INK)
            y += int(hf.size * 1.35)
        d.rectangle([pad, y + 4, pad + int(sw * 0.1), y + 8], fill=ACCENT)
        y += int(sh * 0.08 * scale)
        for b in scene.get("bullets", [])[:5]:
            rows = wrap_ja(d, b, bf, sw - pad * 2 - int(bf.size * 1.2))
            r = bf.size * 0.22
            cy = y + bf.size * 0.6
            d.ellipse([pad, cy - r, pad + 2 * r, cy + r], fill=ACCENT)
            for row in rows[:3]:
                d.text((pad + int(bf.size * 1.2), y), row, font=bf, fill=INK)
                y += int(bf.size * 1.4)
            y += int(bf.size * 0.45)
        if y <= sh - int(sh * 0.03):
            break
    return img


NO_LINE_START = "、。，．・：；？！」』）】〕ー々ぁぃぅぇぉっゃゅょァィゥェォッャュョ"


def wrap_ja(d: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont,
            max_w: int) -> list[str]:
    """wrap() の結果に行頭禁則をかける（句読点や小書き文字を前の行へ送る）。"""
    rows = wrap(d, text, font, max_w)
    for i in range(1, len(rows)):
        while rows[i] and rows[i][0] in NO_LINE_START:
            rows[i - 1] += rows[i][0]
            rows[i] = rows[i][1:]
    return [r for r in rows if r]


def split_caption(text: str, font_path: str) -> list[str]:
    """字幕が2行に入りきらない文を、読点や句点のところで2行以内の切れに分ける。"""
    d = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
    f = ImageFont.truetype(font_path, 50)
    fits = lambda t: len(wrap_ja(d, t, f, W - 360)) <= 2
    if fits(text):
        return [text]
    parts = [p for p in re.split(r"(?<=[、。！？])", text) if p]
    out, cur = [], ""
    for p in parts:
        if cur and not fits(cur + p):
            out.append(cur)
            cur = p
        else:
            cur += p
    if cur:
        out.append(cur)
    # 読点のない長い切れは、2行ぶんずつ切る
    res = []
    for c in out:
        while not fits(c):
            rows = wrap_ja(d, c, f, W - 360)
            head = rows[0] + rows[1]
            res.append(head)
            c = c[len(head):]
        if c:
            res.append(c)
    return res


def render_caption(text: str, font_path: str) -> Image.Image:
    """字幕レイヤー（RGBA）。画面下に半透明の帯を敷いて白文字で出す。"""
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    f = ImageFont.truetype(font_path, 50)
    rows = wrap_ja(d, text, f, W - 360)[:2]
    lh = 66
    band_h = lh * len(rows) + 44
    top = H - band_h - 36
    d.rounded_rectangle([140, top, W - 140, top + band_h], radius=18, fill=(15, 18, 28, 170))
    y = top + 22
    for row in rows:
        tw = d.textlength(row, font=f)
        d.text(((W - tw) / 2, y), row, font=f, fill=(255, 255, 255, 255))
        y += lh
    return layer


class Face:
    """1枚絵の口とまぶたを描き替える。顔の傾き（angle, 度・反時計回り）に合わせて描く。"""

    def __init__(self, base: Image.Image, layout: dict):
        self.mouth = layout.get("mouth")
        self.eyes = layout.get("eyes", [])
        px = base.load()

        def sample(x: int, y: int) -> tuple[int, int, int]:
            # 前髪やまつげの暗い画素を除いて、明るい肌だけを平均する
            vals = [px[x + dx, y + dy] for dx in range(-4, 5) for dy in range(-4, 5)]
            light = [v for v in vals if sum(v) / 3 > 170] or vals
            return tuple(sum(v[i] for v in light) // len(light) for i in range(3))

        # まぶたの色は、目のすぐ上（まぶた）の肌から取る。頬は赤みが入るので使わない
        self.lid = [sample(*e["skin"]) for e in self.eyes]
        self.inner = (104, 40, 46)
        self.tongue = (206, 112, 112)
        self.lash = (52, 34, 32)

    @staticmethod
    def _paste_rotated(img: Image.Image, patch: Image.Image, cx: float, cy: float,
                       angle: float) -> None:
        patch = patch.rotate(angle, resample=Image.BICUBIC, expand=True)
        patch = patch.filter(ImageFilter.GaussianBlur(0.8))
        img.paste(patch, (round(cx - patch.width / 2), round(cy - patch.height / 2)), patch)

    def draw(self, img: Image.Image, mouth: float, blink: float) -> None:
        m = self.mouth
        if m and mouth > 0.08:
            mw = m["w"]
            w = mw * (0.42 + 0.16 * mouth)
            h = mw * (0.05 + 0.22 * mouth)
            size = int(mw * 1.6)
            patch = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            d = ImageDraw.Draw(patch)
            c = size / 2
            # 唇の線を上端にして、下へ開く
            box = [c - w / 2, c - h * 0.3, c + w / 2, c + h * 0.7]
            d.ellipse(box, fill=self.inner + (255,))
            if mouth > 0.5:
                d.ellipse([c - w * 0.26, box[1] + h * 0.6, c + w * 0.26, box[3]],
                          fill=self.tongue + (255,))
            self._paste_rotated(img, patch, m["cx"], m["cy"], m.get("angle", 0))
        if blink > 0:
            for e in self.eyes:
                self._blink(img, e, blink)

    @staticmethod
    def _blink(img: Image.Image, e: dict, amount: float) -> None:
        """目を下まぶたに向かって押しつぶし、上のまぶたの肌を引き伸ばして埋める。

        上下のまつげが重なって閉じた目の線になり、元の絵の陰影もそのまま残る。
        傾いた目は、いったん水平に戻してから処理する。
        """
        cx, cy, w, h, ang = e["cx"], e["cy"], e["w"], e["h"], e.get("angle", 0)
        side = int(max(w, h) * 1.8)
        x0, y0 = round(cx - side / 2), round(cy - side / 2)
        patch = img.crop((x0, y0, x0 + side, y0 + side)).rotate(-ang, resample=Image.BICUBIC)
        c = side / 2
        left, right = int(c - w / 2 - 4), int(c + w / 2 + 4)
        top, bottom = int(c - h / 2), int(c + h / 2)
        lid_top = int(top - h * 0.3)
        eye_h = max(2, round((bottom - top) * (1 - amount)))
        cols = right - left
        skin = patch.crop((left, lid_top, right, top)).resize(
            (cols, bottom - eye_h - lid_top), Image.BICUBIC)
        eye = patch.crop((left, top, right, bottom)).resize((cols, eye_h), Image.BICUBIC)
        work = patch.copy()
        work.paste(skin, (left, lid_top))
        work.paste(eye, (left, bottom - eye_h))
        mask = Image.new("L", (side, side), 0)
        ImageDraw.Draw(mask).ellipse([left + 2, lid_top + 2, right - 2, bottom + 2], fill=255)
        mask = mask.filter(ImageFilter.GaussianBlur(3))
        work = work.rotate(ang, resample=Image.BICUBIC)
        mask = mask.rotate(ang, resample=Image.BICUBIC)
        img.paste(work, (x0, y0), mask)


FALLBACK_SPEAKER = 9   # Gemini が使えないときの声（VOICEVOX:波音リツ ノーマル。narration.md の既定）


def ensure_voicevox(host: str) -> None:
    """VOICEVOX ENGINE が動いていなければ、クラウドの準備スクリプトで起動する。"""
    import urllib.request
    try:
        urllib.request.urlopen(f"{host}/version", timeout=5).read()
        return
    except Exception:
        pass
    here = Path(__file__).resolve().parent
    r = subprocess.run(["bash", str(here / "cloud" / "setup.sh")], cwd=here)
    if r.returncode:
        sys.exit("VOICEVOX を起動できませんでした")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("script", nargs="?", default="script.json")
    ap.add_argument("-o", "--outdir", default="out_talk")
    ap.add_argument("--presenter", default="assets_video/presenter.png")
    ap.add_argument("--layout", default="assets_video/presenter.json")
    ap.add_argument("--room", default="assets_video/room_blur.png",
                    help="語り手のいない同じ部屋の絵。layout に motion があれば、体と首を動かすのに使う")
    ap.add_argument("--still", action="store_true", help="体と首を動かさない（口とまばたきだけ）")
    ap.add_argument("--poses", default="assets_video/poses_anime/poses.json",
                    help="ポーズの絵の一覧。あれば、場面に合わせてスライドを手で示すなどのポーズに切り替える")
    ap.add_argument("--host", default="http://127.0.0.1:50021")
    ap.add_argument("--speaker", type=int, default=None)
    ap.add_argument("--font", default=None)
    ap.add_argument("--workers", type=int, default=0,
                    help="フレームを作る処理の数（0 なら10分を超える動画だけ CPU の数まで使う）")
    ap.add_argument("--bgm", action="store_true",
                    help="雑学動画の BGM（Escort）を声の下に敷く（全サイト紹介動画など。記事動画には使わない）")
    ap.add_argument("--preview", type=float, default=None, metavar="秒",
                    help="この秒数のフレームを1枚だけ PNG で書き出して終わる（音声合成あり）")
    ap.add_argument("--no-fallback", action="store_true",
                    help="Gemini が使えないとき VOICEVOX に切り替えず止める（作りかけの Gemini の音声を消さない）")
    args = ap.parse_args()

    script = json.loads(Path(args.script).read_text(encoding="utf-8"))
    speaker = args.speaker if args.speaker is not None else script.get("speaker", 9)
    # 声は "voice" で選ぶ。{"engine": "gemini", "name": "Leda", "style": "..."} なら Gemini、
    # 無ければ従来どおり VOICEVOX（speaker）
    voice = script.get("voice", {"engine": "voicevox", "speaker": speaker})
    if voice.get("engine") == "voicevox":
        # 2026-12-18 オーナー指示: 声は VOICEVOX の後鬼（人間ver.・27）。voice に speaker があればそれを使い、エンジンを起動しておく
        if args.speaker is None and "speaker" in voice:
            speaker = int(voice["speaker"])
        ensure_voicevox(args.host)
    if voice.get("engine") == "gemini":
        import tts_gemini
        if not tts_gemini.available(voice.get("name", "Leda")):
            if args.no_fallback:
                sys.exit("Gemini の声が使えません（前払いの残高切れなど）。--no-fallback のため止めます")
            # 2026-10-16 オーナー指示: Gemini の残高を足せない間は、できるもの（VOICEVOX）で作る。
            # 既に作った Gemini の音声があっても、声が混ざらないよう全文を VOICEVOX で作り直す
            # 台本の voice に "fallback_speaker" / "fallback_pitch" があればそれを使う（動画ごとに声を選べる）
            speaker = int(voice.get("fallback_speaker", FALLBACK_SPEAKER))
            voice = {"engine": "voicevox", "speaker": speaker, "pitch": float(voice.get("fallback_pitch", 0.0))}
            print(f"Gemini の声が使えないため（前払いの残高切れなど）、VOICEVOX（話者 {speaker}）で作ります", flush=True)
            ensure_voicevox(args.host)
            for old in (Path(args.outdir) / "audio").glob("*.wav"):
                old.unlink()
    scenes = script["scenes"]
    layout = json.loads(Path(args.layout).read_text(encoding="utf-8"))
    font_path = find_font(args.font)

    base = Image.open(args.presenter).convert("RGB").resize((W, H), Image.LANCZOS)
    x0, y0, x1, y1 = layout["screen"]
    screens = [render_screen(s, (x1 - x0, y1 - y0), font_path) for s in scenes]

    outdir = Path(args.outdir)
    audio_dir = outdir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)

    # 1. 音声（build_video.py と同じ並べ方）
    if voice.get("engine") == "gemini":
        import tts_gemini
        # 数場面ずつまとめて生成する（1日の回数制限対策）。既にある文は作り直さない
        # 字幕で英字に戻す語の一覧も渡す（音声の照合で、英字の書き起こしと比べるため）
        tts_gemini.synth_script(scenes, audio_dir, {**voice, "caption_replace": script.get("caption_replace", {})})
        credit = tts_gemini.CREDIT
    else:
        credit = None
    timeline: list[Path] = []
    subtitles: list[tuple[float, float, str]] = []
    caps: list[tuple[float, float, str]] = []  # 字幕（長い文は2行以内の切れに分けたもの）
    scene_spans: list[tuple[float, float]] = []
    clock, n, first_wav = 0.0, 0, None
    # 字幕の置き換えは長い語から1回だけ（「研究ノート」の「ノート」を note にしないため）
    cap_map = script.get("caption_replace", {})
    cap_re = re.compile("|".join(re.escape(k) for k in sorted(cap_map, key=len, reverse=True))) if cap_map else None
    silence: dict[float, Path] = {}
    for si, scene in enumerate(scenes):
        start = clock
        for li, line in enumerate(scene["lines"]):
            n += 1
            wav = audio_dir / f"{n:04d}.wav"
            if not wav.exists():
                synth(line, speaker, args.host, wav, voice.get("pitch", 0.0), voice.get("speed"))
            first_wav = first_wav or wav
            dur = wav_duration(wav)
            timeline.append(wav)
            shown = cap_re.sub(lambda m: cap_map[m.group()], line) if cap_map else line
            subtitles.append((clock, clock + dur, shown))
            pieces = split_caption(shown, font_path)
            total_chars = sum(len(x) for x in pieces)
            c0 = clock
            for x in pieces:
                c1 = c0 + dur * len(x) / total_chars
                caps.append((c0, c1, x))
                c0 = c1
            clock += dur
            gap = GAP_AFTER_SCENE if li == len(scene["lines"]) - 1 else GAP_AFTER_LINE
            if gap not in silence:
                silence[gap] = audio_dir / f"sil_{int(gap * 1000)}.wav"
                write_silence(silence[gap], gap, first_wav)
            timeline.append(silence[gap])
            clock += gap
        scene_spans.append((start, clock))
        print(f"  [{si + 1}/{len(scenes)}] {scene['heading']} — {clock - start:.1f}s")
    total = clock

    parts, rate = [], 24000
    for p in timeline:
        s, rate = read_wav(p)
        parts.append(s)
    samples = np.concatenate(parts)
    audio_path = outdir / "narration.wav"
    with wave.open(str(audio_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())

    n_frames = int(math.ceil(total * FPS))
    mouth = mouth_levels(samples, rate, n_frames)
    blinks = blink_schedule(n_frames)
    face = Face(base, layout)
    motion = None
    poses: dict[str, tuple] = {}
    if layout.get("motion") and not args.still and Path(args.room).exists():
        import presenter_motion
        nods = presenter_motion.nod_curve([a for a, _, _ in subtitles], n_frames, FPS)
        leans = presenter_motion.lean_curve([a for a, _ in scene_spans], n_frames, FPS)
        if Path(args.poses).exists():
            # ポーズの絵（透明つきの切り抜き）: 名前 → (絵, 口とまぶた, 動き)
            pcfg = json.loads(Path(args.poses).read_text(encoding="utf-8"))
            for name, pc in pcfg["poses"].items():
                rgba = Image.open(pc["image"]).convert("RGBA").resize((W, H), Image.LANCZOS)
                rgb = rgba.convert("RGB")
                flay = layout if pc.get("face") == "layout" else dict(pc)
                if flay.get("eyes") == "layout":
                    flay["eyes"] = layout["eyes"]
                alpha = np.asarray(rgba.getchannel("A")).astype(np.float32) / 255.0
                poses[name] = (rgb, Face(rgb, flay), presenter_motion.Motion(alpha, layout["motion"], FPS))
            motion = poses["base"][2]
            motion.clean = Image.open(pcfg["background"]).convert("RGB").resize((W, H), Image.LANCZOS)
            line_starts = [a for a, _, _ in subtitles]
            timeline_poses = presenter_motion.pose_timeline(scenes, scene_spans, line_starts, n_frames,
                                                            FPS, set(poses), pcfg.get("groups"),
                                                            seed=script.get("title", ""))
        else:
            motion = presenter_motion.Motion.from_room(base, Image.open(args.room).convert("RGB"),
                                                       layout["motion"], FPS)

    # シーンごとの背景（スクリーンにスライドを映した状態）。体を動かすときは人物を消した背景
    backgrounds = []
    for scr in screens:
        bg = (motion.clean if motion else base).copy()
        bg.paste(scr, (x0, y0))
        backgrounds.append(bg)
    captions: dict[int, Image.Image] = {}

    def frame_at(i: int) -> Image.Image:
        t = i / FPS
        si = next((k for k, (a, b) in enumerate(scene_spans) if a <= t < b), len(scenes) - 1)
        level = float(mouth[i]) if i < len(mouth) else 0.0
        if poses:
            cur, prev, wcur = presenter_motion.fade_at(timeline_poses, i, FPS)

            def render(name: str) -> Image.Image:
                rgb, pface, pmo = poses[name]
                char = rgb.copy()
                pface.draw(char, level, blinks.get(i, 0.0))
                return pmo.frame(char, backgrounds[si], t, level, float(nods[i]), float(leans[i]))
            img = render(cur)
            if wcur < 1.0:
                img = Image.blend(render(prev), img, wcur)
        elif motion:
            char = base.copy()
            face.draw(char, level, blinks.get(i, 0.0))
            img = motion.frame(char, backgrounds[si], t, level, float(nods[i]), float(leans[i]))
        else:
            img = backgrounds[si].copy()
            face.draw(img, level, blinks.get(i, 0.0))
        # ごくわずかな寄り引き（約9秒周期で最大1%）
        z = 1.005 + 0.005 * math.sin(2 * math.pi * t / 9.0)
        cw, ch = W / z, H / z
        ox = (W - cw) / 2 + 4 * math.sin(2 * math.pi * t / 13.0)
        oy = (H - ch) / 2
        # 出力の点 (x, y) → 元の点 (x·cw/W + ox, y·ch/H + oy)。OpenCV のほうが PIL より数倍速い
        import cv2
        img = Image.fromarray(cv2.warpAffine(
            np.asarray(img), np.float32([[cw / W, 0, ox], [0, ch / H, oy]]), (W, H),
            flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE))
        ci = next((k for k, (a, b, _) in enumerate(caps) if a <= t < b), None)
        if ci is not None:
            if ci not in captions:
                captions[ci] = render_caption(caps[ci][2], font_path)
            img.paste(captions[ci], (0, 0), captions[ci])
        return img

    if args.preview is not None:
        p = outdir / "preview.png"
        frame_at(min(int(args.preview * FPS), n_frames - 1)).save(p)
        print(f"プレビュー: {p}")
        return

    # 2. フレームを ffmpeg に直接流し込む。長い動画は、フレームの範囲を分けて複数の処理で同時に作り、
    #    あとでつなぐ（30分以上の雑学動画で、1本の処理だと2時間を超えるため）
    mp4 = outdir / "video.mp4"
    workers = args.workers or (min(4, os.cpu_count() or 1) if total > 600 else 1)

    def encode(a: int, b: int, out_path: Path, show: bool) -> None:
        cmd = [ffmpeg_bin(), "-y", "-loglevel", "error",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
               "-c:v", "libx264", "-preset", "medium" if workers == 1 else "veryfast", "-crf", "20",
               "-pix_fmt", "yuv420p", "-threads", "1" if workers > 1 else "0", str(out_path)]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        for i in range(a, b):
            proc.stdin.write(frame_at(i).tobytes())
            if show and (i - a) % (FPS * 20) == 0:
                print(f"\r書き出し {(i - a) / max(1, b - a):5.0%}", end="", flush=True)
        proc.stdin.close()
        if proc.wait() != 0:
            raise RuntimeError("ffmpeg が失敗しました")

    bounds = [n_frames * k // workers for k in range(workers + 1)]
    parts = [outdir / f"part{k}.mp4" for k in range(workers)]
    if workers == 1:
        encode(0, n_frames, parts[0], True)
    else:
        pids = []
        for k in range(workers):
            pid = os.fork()
            if pid == 0:
                try:
                    encode(bounds[k], bounds[k + 1], parts[k], k == 0)
                    os._exit(0)
                except Exception as e:  # noqa: BLE001
                    print(f"書き出しの分担 {k} が失敗: {e}", flush=True)
                    os._exit(1)
            pids.append(pid)
        if any(os.waitpid(pid, 0)[1] != 0 for pid in pids):
            sys.exit("ffmpeg が失敗しました")
    lst = outdir / "parts.txt"
    lst.write_text("".join(f"file '{p.resolve()}'\n" for p in parts), encoding="utf-8")
    r = subprocess.run([ffmpeg_bin(), "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                        "-i", str(audio_path), "-map", "0:v", "-map", "1:a", "-c:v", "copy",
                        "-c:a", "aac", "-b:a", "192k", "-t", f"{total:.3f}", str(mp4)])
    if r.returncode:
        sys.exit("ffmpeg が失敗しました")
    for p in parts + [lst]:
        p.unlink(missing_ok=True)

    if args.bgm:
        # 雑学動画と同じ BGM・音量・つなぎ方（zatsugaku/build_zatsugaku.py）
        sys.path.insert(0, str(Path(__file__).resolve().parent / "zatsugaku"))
        from build_zatsugaku import BGM_VOLUME, make_bgm_bed
        bed = outdir / "bgm_bed.wav"
        make_bgm_bed(total, bed)
        mixed = outdir / "video_bgm.mp4"
        subprocess.run([
            ffmpeg_bin(), "-y", "-loglevel", "error", "-i", str(mp4), "-i", str(bed), "-filter_complex",
            f"[1:a]volume={BGM_VOLUME},atrim=0:{total:.3f},afade=t=out:st={max(0, total - 2):.3f}:d=2[bgm];"
            f"[0:a]aresample=48000[nar];[nar][bgm]amix=inputs=2:duration=first:normalize=0[a]",
            "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", str(mixed)], check=True)
        mixed.replace(mp4)
        bed.unlink(missing_ok=True)
        print("BGM: 「Escort」もっぴーさうんど（フリーBGM OpenTracks 旧DOVA-SYNDROME）")

    write_srt(caps, outdir / "video.srt")
    credit = credit or speaker_credit(speaker, args.host)
    (outdir / "credits.txt").write_text(credit + "\n", encoding="utf-8")
    chapters = []
    for scene, (a, _) in zip(scenes, scene_spans):
        m, s = divmod(int(a), 60)
        chapters.append(f"{m:02d}:{s:02d} {scene['heading']}")
    (outdir / "chapters.txt").write_text("\n".join(chapters) + "\n", encoding="utf-8")

    mins, secs = divmod(total, 60)
    print(f"\r完成: {mp4}")
    print(f"クレジット: {credit}")
    print(f"尺: {int(mins)}分{secs:04.1f}秒 / シーン {len(scenes)}")


if __name__ == "__main__":
    main()

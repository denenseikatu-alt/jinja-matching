#!/usr/bin/env python3
"""雑学動画の台本検査と台帳（重複防止・二重投稿防止）。

台帳 state.json は GitHub の zatsugaku-state ブランチに置き、Mac とクラウドで共有する。
書き込みは「取得→書き換え→push」を push が通るまで繰り返す（同時に書いても片方が負けて読み直す）。

    python3 zatsugaku_state.py pull                      # 台帳を手元の state.json に取ってくる
    python3 zatsugaku_state.py claim --by mac            # 今日の担当を取る（終了コード 3 = 今日は不要）
    python3 zatsugaku_state.py theme                     # 今日のテーマを表示する
    python3 zatsugaku_state.py skip-theme                # 今日のテーマでネタがそろわないとき、次のテーマに切り替える
    python3 zatsugaku_state.py release --by mac          # 失敗したとき担当を手放す（もう一方が作れるように）
    python3 zatsugaku_state.py check scripts/<日付>.json
    python3 zatsugaku_state.py done  scripts/<日付>.json --url https://youtu.be/...
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = HERE / "state.json"
BRANCH = "zatsugaku-state"
JST = timezone(timedelta(hours=9))
CLAIM_HOURS = 3  # 担当を取ってからこの時間を過ぎたら、作成に失敗したとみなしてもう一方が作ってよい

BANNED = re.compile(r"[A-Z]{2,}")  # 英語の略語（RCT・LDL など）。kg・mg は小文字なので通る
ALLOWED_CAPS = ["NISA", "SNS", "AI"]  # 制度の正式名称と、日本語として定着した語だけ許す
BANNED_WORDS = ["メタ解析", "コホート", "エビデンス", "バイアス", "治る", "効く", "若返る",
                "必ず儲", "必ず増え", "損しない", "買うべき", "おすすめの銘柄",
                "ファイナンシャルプランナー", "マネーセミナー"]
# 1本の動画は1テーマ。毎日この順に1つずつ進む（健康と暮らし・人間関係がなるべく交互になる並び。28日で一巡）
# キーは画面と題名に出す短い呼び名（導入の画面に「〇〇の雑学」と入るので短くする）。値はテーマの範囲の説明で、
# 台本を書く Claude に渡す（オーナーの指示の言葉そのまま）。
THEME_SCOPE = {
    # 2026-10-11 オーナー判断: 筋トレ・栄養・体づくりに絞る（以前の28テーマは再生が伸びなかった）。
    # 1日2本で順に回すので、似たテーマ（筋トレと筋肥大など）が同じ日に並ばない順番にしてある
    "筋トレ": "筋トレ。毎回、体の部位を1つに絞る（今回の部位は最後に書く）。鍛え方・回数・頻度・休み方・年代別の注意",
    "栄養": "体づくりのための栄養（食事・食べる時間・食材）",
    "持久力": "持久系の運動（有酸素運動・心肺の力・歩く・走る・自転車・泳ぐ）",
    "プロテイン": "たんぱく質（量・とり方・食品との違い）",
    "筋肥大": "筋肉が発達する仕組み（高重量と軽い重さ・回復・睡眠）",
    "健康長寿": "運動と生活習慣で健康を保ち、長生きにつながること（体力と寿命・転ばない体・姿勢）",
    "筋トレで変わる体": "筋トレで体の中に起こる良い変化（骨・血管・脳・代謝・ホルモン・血糖）",
    "ビタミン": "ビタミン・ミネラル（不足と取りすぎ・サプリの研究）",
}
# 筋トレの回は、体の部位を順に回す（台帳の筋トレの投稿数で決まるので Mac とクラウドで一致する）
BODY_PARTS = ["脚（太もも）", "お尻", "背中", "胸", "肩", "腕", "お腹（体幹）", "ふくらはぎ"]
# ネタがそろわず飛ばしたテーマは、この日数のあいだ順番から外す（毎回調べ直して飛ばす無駄をなくす）
SKIP_REST_DAYS = 7
# 全部のテーマを飛ばした日に使う予備のテーマ（順番には入れない）
RESERVE_SCOPE = {"暮らし": "暮らし（体と健康にかかわる日々の習慣）"}
# 毎日の2本目（追加の回）は、犬と猫を中心にしたペットの雑学を順に回す（2026-10-12 オーナー指示。
# 再生の9割以上が手撮りの猫の動画なので、ペットの雑学を毎日1本にする。体づくりは毎日の1本目）
PET_SCOPE = {
    "猫の気持ち": "猫の行動と気持ち（鳴き声・しっぽ・ゴロゴロ・飼い主との関係）",
    "犬の体": "犬の体のしくみ（鼻・耳・目・味覚・体温・寿命）",
    "猫の体": "猫の体のしくみ（ひげ・目・舌・ジャンプ力・睡眠・体温）",
    "犬の気持ち": "犬の行動と気持ち（しっぽ・表情・飼い主の言葉や表情の読み取り）",
    "ペットと健康": "犬や猫と暮らすことと、飼い主の健康（心臓・血圧・ストレス・運動量・子どものアレルギー）",
    "ペットの長生き": "犬や猫の長生きにかかわること（食事・体重・運動・歯・年齢による変化）",
}
PET_THEMES = list(PET_SCOPE)
PET_RESERVE = {"ペットの暮らし": "犬や猫との暮らしの雑学（種類・歴史・世界の飼い方）"}
# 部位を数え始める日（この日より前の筋トレの回は数えない）
PARTS_FROM = "2026-10-12"
THEMES = list(THEME_SCOPE)


# 2026-10-17 から、雑学は1日1本・30分以上（オーナー指示 10/16）。体づくりの日とペットの日を交互にする。
# 1本の中を、テーマごとの章に分ける（体づくりの日は8テーマ、ペットの日は6テーマ）
LONG_FROM = "2026-10-17"
LONG_MIN_ITEMS = 0           # 2026-12-18 オーナー指示: 長さ（時間）は決めない。以前は96個（約31〜34分）
LONG_CHARS = (0, 16000)      # 読み上げの合計字数。下限なし・上限はGemini Leda の1日の回数（約600字で1回・2モデル×100回・日本時間16時に戻る）に、同じ日の記事動画と合わせて収める上限
LONG_MIN_PER_CHAPTER = 10
LONG_BODY_CHAPTERS = 8       # 体づくりの日の章の数
# 体づくりの日の章は、この中から順に8つずつ回す（2026-10-16 オーナー指示: 食べ物の栄養素と健康効果、
# denenseikatu.com の記事のカテゴリー〈ボディメイク・フィットネス・健康維持・アンチエイジング・美容・アウトドア〉から選ぶ）
LONG_BODY_SCOPE = {
    "筋トレ": THEME_SCOPE["筋トレ"],
    "野菜と果物": "野菜と果物の栄養素と健康効果（食材ごとの成分・食べ方・研究の結果）",
    "ボディメイク": "ボディメイク（体脂肪を減らす・筋肉をつける・体組成・食事と運動の組み合わせ）",
    "魚・肉・卵・大豆": "魚・肉・卵・大豆の栄養素と健康効果（たんぱく質・脂質・食べ方・研究の結果）",
    "フィットネス": "フィットネス（有酸素運動・持久力・心肺の力・歩く・走る・自転車・泳ぐ）",
    "穀物・発酵食品・ナッツ": "穀物・発酵食品・ナッツの栄養素と健康効果（食物繊維・腸内環境・研究の結果）",
    "健康維持": "健康維持（血圧・血糖・睡眠・疲れ・体重・毎日の習慣）",
    "飲み物": "飲み物の栄養と健康効果（お茶・コーヒー・牛乳・水分のとり方）",
    "アンチエイジング": "アンチエイジング（老化と運動・食事・骨・脳・健康寿命）",
    "たんぱく質": "たんぱく質（量・とり方・プロテインと食品の違い）",
    "美容": "美容（肌・髪・爪と食事・運動・睡眠の研究）",
    "ビタミンとミネラル": "ビタミン・ミネラルの働きと健康効果（不足と取りすぎ・食品からのとり方・サプリの研究）",
    "アウトドア": "アウトドアと健康（自然の中で歩く・日光・森林浴・キャンプ・登山の研究）",
    "筋トレで変わる体": THEME_SCOPE["筋トレで変わる体"],
}


def long_kind(day: str) -> str:
    """その日の長い雑学動画の種類（体づくり / ペット）。LONG_FROM から1日おきに交互。"""
    return "体づくり" if (date.fromisoformat(day) - date.fromisoformat(LONG_FROM)).days % 2 == 0 else "ペット"


def long_part(st: dict, day: str) -> str:
    """長い動画の筋トレの章で扱う部位（短い回の筋トレの数と、前日までの体づくりの日の数で順に回す）。"""
    n = sum(1 for d, v in st.get("done", {}).items() if v.get("theme") == "筋トレ" and d >= PARTS_FROM)
    n += sum(1 for d, v in st.get("done", {}).items() if v.get("format") == "long" and v.get("theme") == "体づくり"
             and d < day)
    return BODY_PARTS[n % len(BODY_PARTS)]


def long_plan(st: dict, day: str) -> list[tuple[str, str, int]]:
    """長い動画の章（テーマ・範囲・最低の個数）。ネタがそろわない章は予備のテーマに替えてよい。"""
    if long_kind(day) == "体づくり":
        # 前日までの体づくりの日の数で、14テーマを8つずつ順に回す（全部のテーマが順に出る）
        n = sum(1 for d, v in st.get("done", {}).items()
                if v.get("format") == "long" and v.get("theme") == "体づくり" and d < day)
        keys = list(LONG_BODY_SCOPE)
        pick = [keys[(n * LONG_BODY_CHAPTERS + i) % len(keys)] for i in range(LONG_BODY_CHAPTERS)]
        per = -(-LONG_MIN_ITEMS // LONG_BODY_CHAPTERS)
        out = []
        for th in pick:
            sc = LONG_BODY_SCOPE[th]
            if th == "筋トレ":
                part = long_part(st, day)
                sc = f"{sc}。今回の部位: {part}（雑学の文にも「{part_word(part)}」を出す）"
            out.append((th, sc, per))
        return out
    per = -(-LONG_MIN_ITEMS // len(PET_THEMES))
    return [(th, PET_SCOPE[th], per) for th in PET_THEMES]


def check_long(sc: dict, st: dict) -> list[str]:
    """長い動画（format: long）の検査。1つずつの雑学の決まりは短い回と同じ。"""
    errs = []
    day = today()
    kind = long_kind(day)
    if sc.get("theme") != kind:
        errs.append(f"theme は今日の種類「{kind}」にする: {sc.get('theme')}")
    allowed = {th for th, _, _ in long_plan(st, day)} | set(RESERVE_SCOPE if kind == "体づくり" else PET_RESERVE)
    body = sc.get("items", [])[1:-1]
    if len(body) < LONG_MIN_ITEMS:
        errs.append(f"雑学が{len(body)}個です（{LONG_MIN_ITEMS}個以上にする）")
    seen, order = {}, []
    for it in body:
        c = it.get("category")
        if c not in allowed:
            errs.append(f"今日の章のテーマ以外の雑学があります: {c}（{it.get('topic')}）")
        if c not in seen:
            order.append(c)
        seen[c] = seen.get(c, 0) + 1
    if len(order) != len(set(order)):
        errs.append("同じ章の雑学はまとめて並べる（章ごとに続けて書く）")
    for c, n in seen.items():
        if n < LONG_MIN_PER_CHAPTER:
            errs.append(f"章「{c}」の雑学が{n}個です（1章{LONG_MIN_PER_CHAPTER}個以上）")
    if "筋トレ" in seen:
        part = part_word(long_part(st, day))
        tr = [it for it in body if it.get("category") == "筋トレ"]
        if not any(part in "".join(ln.get("caption", "") + ln.get("say", "") for ln in it["lines"]) for it in tr):
            errs.append(f"筋トレの章は今回の部位「{part}」に絞る（雑学の文にも部位を出す）")
    topics = [it.get("topic") for it in body]
    dup = {x for x in topics if topics.count(x) > 1}
    if dup:
        errs.append(f"同じ話題が2回あります: {sorted(dup)}")
    pm = [str(it["pmid"]) for it in body if it.get("pmid")]
    dupp = {x for x in pm if pm.count(x) > 1}
    if dupp:
        errs.append(f"同じ出典（PMID）を2回使っています: {sorted(dupp)}")
    return errs


def today() -> str:
    return datetime.now(JST).date().isoformat()


def resting(st: dict, day: str) -> set[str]:
    """ネタがそろわず飛ばしてから SKIP_REST_DAYS 日たっていないテーマ（その日に飛ばした分も含む）。"""
    d0 = date.fromisoformat(day)
    out = set()
    for d, ts in st.get("theme_skips", {}).items():
        try:
            age = (d0 - date.fromisoformat(d)).days
        except ValueError:
            continue
        if 0 <= age < SKIP_REST_DAYS:
            out |= set(ts)
    return out


def _rotate(st: dict, before: str | None, skips: set[str], themes: list[str] | None = None,
            reserve: dict | None = None) -> str:
    """順番どおりに選んだ回（固定した日を除く）の最後のテーマの次。使えるテーマがなければ予備のテーマ。"""
    themes = themes or THEMES
    reserve = RESERVE_SCOPE if reserve is None else reserve
    past = sorted((d, v["theme"]) for d, v in st.get("done", {}).items()
                  if (before is None or d < before) and v.get("theme") in themes and not v.get("fixed"))
    i = (themes.index(past[-1][1]) + 1) % len(themes) if past else 0
    for k in range(len(themes)):
        t = themes[(i + k) % len(themes)]
        if t not in skips:
            return t
    for t in reserve:
        if t not in skips:
            return t
    sys.exit("使えるテーマが残っていません（予備のテーマも使えません）")


def theme_for(st: dict, day: str) -> str:
    """その日のテーマ。前日までに投稿した最後のテーマの次（固定した日はそのテーマ）。
    台帳だけで決まるので Mac とクラウドで一致する。固定した日のあとは、最後に投稿したテーマの次から続く。"""
    if day in st.get("done", {}) and st["done"][day].get("theme"):
        return st["done"][day]["theme"]
    # ネタがそろわず飛ばしたテーマ（台帳の theme_skips）は、しばらく順番から外す
    skips = resting(st, day)
    # オーナーの指示で日付ごとにテーマを固定した日（台帳の theme_overrides）。順番より優先する
    fixed = st.get("theme_overrides", {}).get(day)
    if fixed in THEMES and fixed not in skips:
        return fixed
    # 追加で作った回（キーが「日付-extraN」）も順番を進める
    return _rotate(st, day, skips)


def next_theme(st: dict, skips: set[str] = frozenset()) -> str:
    """毎日の2本目（追加の回）のテーマ。ペットのテーマの順番で、最後に投稿したペットのテーマの次。
    体づくりのテーマ（毎日の1本目）の順番には影響しない。"""
    return _rotate(st, None, set(skips) | resting(st, today()), PET_THEMES, PET_RESERVE)


def scope_for(st: dict, theme: str) -> str:
    """台本を書く人に渡すテーマの範囲。筋トレの回は、今回の部位を付け足す。"""
    scope = (THEME_SCOPE.get(theme) or PET_SCOPE.get(theme) or RESERVE_SCOPE.get(theme)
             or PET_RESERVE.get(theme, theme))
    part = body_part(st, theme)
    return f"{scope}。今回の部位: {part}（導入の画面にも「{part_word(part)}」を出す）" if part else scope


def body_part(st: dict, theme: str) -> str | None:
    if theme != "筋トレ":
        return None
    n = sum(1 for d, v in st.get("done", {}).items() if v.get("theme") == "筋トレ" and d >= PARTS_FROM)
    return BODY_PARTS[n % len(BODY_PARTS)]


def part_word(part: str) -> str:
    return part.split("（")[0]


def next_extra_key(st: dict, day: str) -> str:
    n = 1
    while f"{day}-extra{n}" in st.get("done", {}):
        n += 1
    return f"{day}-extra{n}"


def empty_state() -> dict:
    return {"used_topics": [], "used_sources": [], "done": {}, "claims": {}}


# --- 共有台帳（git ブランチ） ----------------------------------------------

def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def _origin() -> str:
    r = _git("remote", "get-url", "origin", cwd=HERE)
    if r.returncode:
        sys.exit("git の origin が分かりません")
    return r.stdout.strip()


def _checkout(tmp: Path) -> Path:
    r = _git("clone", "-q", "--depth", "1", "-b", BRANCH, _origin(), str(tmp / "s"), cwd=tmp)
    repo = tmp / "s"
    if r.returncode:  # ブランチがまだ無い
        repo.mkdir()
        _git("init", "-q", cwd=repo)
        _git("checkout", "-q", "-b", BRANCH, cwd=repo)
        _git("remote", "add", "origin", _origin(), cwd=repo)
    return repo


def read_shared() -> dict:
    with tempfile.TemporaryDirectory() as t:
        f = _checkout(Path(t)) / "state.json"
        if f.exists():
            return json.loads(f.read_text(encoding="utf-8"))
    # 初回だけ、手元の台帳を種にする
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else empty_state()


def update_shared(change, message: str) -> dict:
    """change(state) を当てて push する。push が拒否されたら読み直してやり直す。"""
    for _ in range(5):
        with tempfile.TemporaryDirectory() as t:
            repo = _checkout(Path(t))
            f = repo / "state.json"
            if f.exists():
                st = json.loads(f.read_text(encoding="utf-8"))
            else:
                st = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else empty_state()
            st.setdefault("claims", {})
            result = change(st)
            f.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            _git("add", "state.json", cwd=repo)
            _git("-c", "user.name=denen-zatsugaku", "-c", "user.email=noreply@anthropic.com",
                 "commit", "-q", "-m", message, cwd=repo)
            if _git("push", "-q", "origin", BRANCH, cwd=repo).returncode == 0:
                STATE.write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
                return result if result is not None else st
    sys.exit("台帳を書き込めませんでした（push が通りません）")


# --- コマンド -------------------------------------------------------------

def cmd_pull() -> None:
    st = read_shared()
    st.setdefault("claims", {})
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"台帳を取得しました（使用済みの話題 {len(st['used_topics'])}件・投稿 {len(st['done'])}本）")


WEEKLY_FROM = "2026-11-05"   # この日から、聞き流しの雑学動画は週1回・土曜日だけ（2026-11-04 オーナー指示）


def cmd_claim(by: str) -> None:
    day = today()
    if day >= WEEKLY_FROM and date.fromisoformat(day).weekday() != 5:
        print(f"聞き流しの雑学動画は週1回、土曜日だけ作ります（今日 {day} は作りません）")
        sys.exit(3)

    def change(st):
        if day in st["done"]:
            return f"DONE {st['done'][day].get('url', '')}"
        c = st["claims"].get(day)
        if c and c["by"] != by:
            age = datetime.now(JST) - datetime.fromisoformat(c["at"])
            if age < timedelta(hours=CLAIM_HOURS):
                return f"BUSY {c['by']}（{int(age.total_seconds() // 60)}分前から作成中）"
        st["claims"][day] = {"by": by, "at": datetime.now(JST).isoformat(timespec="seconds"),
                             "theme": theme_for(st, day)}
        return "OK " + st["claims"][day]["theme"]

    r = update_shared(change, f"{day} の担当: {by}")
    if r.startswith("DONE"):
        print(f"今日（{day}）の雑学動画は投稿済みです: {r[5:]}")
        sys.exit(3)
    if r.startswith("BUSY"):
        print(f"今日（{day}）の雑学動画は {r[5:]}。こちらでは作りません")
        sys.exit(3)
    print(f"今日（{day}）の担当を取りました: {by}")
    print(f"THEME: {r[3:]}")


def cmd_release(by: str, reason: str = "") -> None:
    day = today()

    def change(st):
        if st["claims"].get(day, {}).get("by") == by:
            del st["claims"][day]
        if reason:
            # 失敗の理由を台帳に残す（Mac のログは外から見られないため、クラウドが読んで報告する）
            st.setdefault("failures", {})[f"{day}-{by}"] = {
                "reason": reason[:300], "at": datetime.now(JST).isoformat(timespec="seconds")}
    update_shared(change, f"{day} の担当を手放す: {by}" + (f"（{reason[:60]}）" if reason else ""))
    print(f"今日の担当を手放しました: {by}")


def cmd_why() -> None:
    """今日、ほかの担当が失敗した理由を表示する（なければ何も出さない）。"""
    st = read_shared()
    day = today()
    for key, v in st.get("failures", {}).items():
        if key.startswith(day):
            print(f"{key}: {v.get('reason')}（{v.get('at')}）")


def cmd_skip_theme() -> None:
    """今日のテーマでは確かめられた別のネタが10個そろわないとき、順番で次のテーマに切り替える。"""
    day = today()

    def change(st):
        cur = theme_for(st, day)
        st.setdefault("theme_skips", {}).setdefault(day, []).append(cur)
        new = theme_for(st, day)
        if day in st["claims"]:
            st["claims"][day]["theme"] = new
        return cur, new, scope_for(st, new)
    cur, new, scope = update_shared(change, f"{day} のテーマを切り替え（ネタが10個そろわない）")
    print(f"「{cur}」は別のネタが10個そろわないため、今日のテーマを「{new}」に切り替えました"
          f"（「{cur}」は{SKIP_REST_DAYS}日間お休み）")
    print(f"THEME: {new}")
    print(f"範囲: {scope}")


def check(path: Path, theme: str | None = None) -> None:
    sc = json.loads(path.read_text(encoding="utf-8"))
    st = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else empty_state()
    errs = []
    long_mode = sc.get("format") == "long"
    if long_mode:
        errs += check_long(sc, st)
        theme = sc.get("theme")
    else:
        theme = theme or theme_for(st, today())
    if not long_mode and sc.get("theme") != theme:
        errs.append(f"theme が今日のテーマと違います（今日は「{theme}」）: {sc.get('theme')}")
    items = sc.get("items", [])
    body = items[1:-1]
    if not long_mode and len(body) != 10:
        errs.append(f"雑学が{len(body)}個です（10個にする）")
    total = 0
    for it in items:
        for ln in it.get("lines", []):
            cap, say = ln.get("caption", ""), ln.get("say", "")
            total += len(say)
            rows = cap.split("\n")
            if len(rows) > 2 or any(len(r) > 16 for r in rows):
                errs.append(f"画面の文字が長すぎます: {cap!r}")
            if len(say) > 70:
                errs.append(f"読み上げの1文が長すぎます（{len(say)}字）: {say[:20]}…")
            for t in (cap, say):
                if BANNED.search(re.sub("|".join(ALLOWED_CAPS), "", t)):
                    errs.append(f"英語の略語があります: {t!r}")
                for w in BANNED_WORDS:
                    if w in t:
                        errs.append(f"使わない言葉「{w}」があります: {t!r}")
    for it in body:
        if not it.get("source") or not (it.get("pmid") or it.get("url")):
            errs.append(f"出典がありません: {it.get('topic')}")
        if it.get("pmid") and str(it["pmid"]) in st["used_sources"]:
            errs.append(f"過去に使った出典です: PMID {it['pmid']}（{it.get('topic')}）")
        if it.get("topic") in st["used_topics"]:
            errs.append(f"過去に使った話題です: {it.get('topic')}")
        if not (it.get("image") or it.get("image_query")):
            errs.append(f"絵の指定がありません: {it.get('topic')}")
    off = [] if long_mode else [it.get("topic") for it in body if it.get("category") != theme]
    if off:
        errs.append(f"今日のテーマ「{theme}」以外の雑学があります（category を確認）: {off}")
    intro_cap = "".join(ln.get("caption", "") for ln in items[0].get("lines", []))
    if long_mode:
        if ("犬" not in intro_cap and "猫" not in intro_cap) if theme == "ペット" else (theme not in intro_cap):
            errs.append(f"導入の画面に今日の種類（{'犬・猫' if theme == 'ペット' else theme}）が出ていません")
    elif theme not in intro_cap:
        errs.append(f"導入の画面にテーマ「{theme}」が出ていません")
    part = None if long_mode else body_part(st, theme)
    if part and part_word(part) not in "".join(ln.get("caption", "") for ln in items[0].get("lines", [])):
        errs.append(f"筋トレの回は今回の部位「{part_word(part)}」に絞り、導入の画面にも出してください")
    if long_mode:
        if not LONG_CHARS[0] <= total <= LONG_CHARS[1]:
            errs.append(f"読み上げの合計が{total}字です（{LONG_CHARS[0]:,}〜{LONG_CHARS[1]:,}字まで。Gemini Leda の1日の回数に収めるため）")
    elif not 1100 <= total <= 1450:
        errs.append(f"読み上げの合計が{total}字です（1,150〜1,350字が目安）")
    if not sc.get("youtube", {}).get("title"):
        errs.append("youtube.title がありません")
    if errs:
        print("台本の検査で不合格:\n  " + "\n  ".join(errs))
        sys.exit(1)
    print(f"台本 OK: 雑学{len(body)}個・読み上げ{total}字")


def cmd_done(path: Path, url: str, by: str, key: str | None = None, keep_order: bool = False) -> None:
    sc = json.loads(path.read_text(encoding="utf-8"))
    body = sc["items"][1:-1]
    day = key or today()

    def change(st):
        st["used_topics"] += [it["topic"] for it in body if it.get("topic")]
        st["used_sources"] += [str(it["pmid"]) for it in body if it.get("pmid")]
        st["done"][day] = {"url": url, "by": by, "title": sc.get("youtube", {}).get("title"),
                           "theme": sc.get("theme"),
                           "format": sc.get("format", "short"),
                           # 週1回のふりかえり動画の材料（Mac が作った回の台本は Mac にしか残らないため）
                           "items": [{"topic": it.get("topic"), "source": it.get("source"),
                                      "pmid": it.get("pmid"), "url": it.get("url"),
                                      "say": "".join(ln.get("say", "") for ln in it.get("lines", []))}
                                     for it in body],
                           "fixed": keep_order or st.get("theme_overrides", {}).get(day) == sc.get("theme")}
        st["claims"].pop(day, None)
    st = update_shared(change, f"{day} 投稿: {url}")
    print(f"記録しました: {day} → {url}（使用済みの話題 {len(st['used_topics'])}件）")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["pull", "claim", "release", "check", "done", "theme", "skip-theme",
                                    "extra", "why", "long"])
    ap.add_argument("--reason", default="", help="release と一緒に使う。手放した理由（台帳に残す）")
    ap.add_argument("--skip", default="", help="extra と一緒に使う。ネタがそろわず外すテーマ（カンマ区切り）")
    ap.add_argument("script", nargs="?")
    ap.add_argument("--url", default="")
    ap.add_argument("--by", default="mac", choices=["mac", "cloud"])
    ap.add_argument("--scope", action="store_true", help="theme と一緒に使う。テーマの範囲の説明も出す")
    ap.add_argument("--theme", help="check と一緒に使う。今日のテーマの代わりにこのテーマで検査する（追加の回）")
    ap.add_argument("--key", help="done と一緒に使う。台帳の記録先（追加の回は「日付-extraN」）")
    ap.add_argument("--keep-order", action="store_true",
                    help="done と一緒に使う。毎日の回のテーマの順番を進めない（ルーティンとは別に作った回）")
    a = ap.parse_args()
    if a.cmd == "pull":
        cmd_pull()
    elif a.cmd == "skip-theme":
        cmd_skip_theme()
    elif a.cmd == "theme":
        st = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else read_shared()
        t = theme_for(st, today())
        print(f"{t}（範囲: {scope_for(st, t)}）" if a.scope else t)
    elif a.cmd == "extra":
        # 毎日の2本目: 記録先のキーとテーマを1行ずつ出す（台帳は共有のものを読む）
        skips = {x for x in a.skip.split(",") if x}
        if skips:
            # 2本目で飛ばしたテーマも台帳に残し、しばらく順番から外す
            def change(st):
                lst = st.setdefault("theme_skips", {}).setdefault(today(), [])
                lst += [x for x in sorted(skips) if x not in lst]
            st = update_shared(change, f"{today()} の2本目でテーマを外す: {','.join(sorted(skips))}")
        else:
            st = read_shared()
        t = next_theme(st, skips)
        print(next_extra_key(st, today()))
        print(f"{t}（範囲: {scope_for(st, t)}）" if a.scope else t)
    elif a.cmd == "long":
        # 今日の長い雑学動画の種類と章（テーマ・範囲・最低の個数）を出す
        st = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else read_shared()
        print(long_kind(today()))
        for th, scope, n in long_plan(st, today()):
            print(f"{th}\t{n}\t{scope}")
    elif a.cmd == "claim":
        cmd_claim(a.by)
    elif a.cmd == "release":
        cmd_release(a.by, a.reason)
    elif a.cmd == "why":
        cmd_why()
    elif a.cmd == "check":
        check(Path(a.script), a.theme)
    else:
        cmd_done(Path(a.script), a.url, a.by, a.key, a.keep_order)


if __name__ == "__main__":
    main()

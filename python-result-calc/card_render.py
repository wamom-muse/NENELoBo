"""リザルト認識結果の画像カード描画（1人 / チーム / メドレー）。

bot / bot-mini から POST /render-card 経由で呼ばれる。
デザインは見本カード（濃紺背景・判定色・グラデーションバー）に合わせる。
PERFECT のラベル文字だけ、左シアン→右ピンクのグラデーションで描く
（文字マスクにグラデーション画像を合成する）。

payload 形式:
    {
      "type": "single" | "team" | "medley",
      "rate_mode": "100" | "101",        # 省略時は "100"
      "players": [
        {
          "name": "Player_1",            # team のみ（省略可）
          "song_title": "曲名" | null,
          "song_difficulty": "APPEND" | null,
          "song_level": 31 | null,
          "perfect": 1486, "great": 4, "good": 0, "bad": 0, "miss": 5,
          "score": 4466                  # 省略時は判定から計算
        }, ...
      ]
    }

不正な payload は ValueError を投げる（呼び出し側で 400 にする）。
"""

import os
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

# フォント候補（上から順に探す）。コンテナには fonts-ipaexfont-gothic を
# 入れる想定で、開発環境の Noto Sans CJK でも同じ見た目になるよう並べる。
_FONT_CANDIDATES = {
    False: [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/ipaexfont-gothic/ipaexg.ttf",
        "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ],
    True: [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        # IPAexゴシックに太字ウェイトは無いので通常ウェイトで代用し、
        # その場合は stroke で太らせて見た目を寄せる（_font 参照）
        "/usr/share/fonts/opentype/ipaexfont-gothic/ipaexg.ttf",
        "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ],
}
_font_path_cache = {}


def _font_path(bold):
    if bold not in _font_path_cache:
        _font_path_cache[bold] = next(
            (p for p in _FONT_CANDIDATES[bold] if os.path.exists(p)), None
        )
    return _font_path_cache[bold]


def _font(size, bold=False):
    """(フォント, stroke_width) を返す。太字フォントが無い環境では
    通常ウェイト＋stroke で太字らしく見せる。"""
    path = _font_path(bold)
    if path is None:
        return ImageFont.load_default(), 0
    # Noto Sans CJK の TTC は index 0 が JP
    font = ImageFont.truetype(path, size, index=0)
    stroke = 1 if bold and path == _font_path(False) else 0
    return font, stroke


BG = (27, 32, 54)
CARD = (43, 49, 79)
TRACK = (72, 78, 108)
TEXT = (240, 242, 250)
MUTED = (168, 175, 205)
GOLD = (250, 215, 90)
COLORS = {
    "PERFECT": (110, 220, 235),
    "GREAT": (245, 130, 200),
    "GOOD": (90, 170, 240),
    "BAD": (110, 220, 170),
    "MISS": (190, 195, 215),
}
# PERFECT ラベルと割合バーのグラデーション（左シアン→右ピンク）
GRADIENT_FROM = (110, 220, 235)
GRADIENT_TO = (245, 150, 205)
WEIGHTS = {"perfect": 1.0, "great": 0.8, "good": 0.5, "bad": 0.2, "miss": 0.0}
# 最大101%表示の重み: ((P*100)+(G*75)+(Go*50))/(合計*100)*101 と等価
WEIGHTS_101 = {"perfect": 1.01, "great": 0.7575, "good": 0.505, "bad": 0.0, "miss": 0.0}
POINTS = {"perfect": 3, "great": 2, "good": 1, "bad": 0, "miss": 0}
KEYS = ["perfect", "great", "good", "bad", "miss"]
LABELS = [k.upper() for k in KEYS]

WIDTH = 920
LEFT = 56
RIGHT = WIDTH - 56
MAX_PLAYERS = 10


def _count(player, key):
    value = player.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")
    if value < 0:
        raise ValueError(f"{key} must not be negative")
    return int(value)


def rate_from_counts(counts, rate_mode="100"):
    """判定カウントから達成率(%)を計算する。

    100: P1.0/G0.8/Go0.5/B0.2/M0（最大100%）
    101: ((P*100)+(G*75)+(Go*50))/(合計*100)*101（APで101.0000%）
    """
    total = sum(counts.get(k, 0) for k in KEYS)
    if not total:
        return 0.0
    if rate_mode == "101":
        return (
            (counts.get("perfect", 0) * 100 + counts.get("great", 0) * 75
             + counts.get("good", 0) * 50)
            / (total * 100) * 101
        )
    return sum(counts.get(k, 0) * WEIGHTS[k] for k in KEYS) / total * 100


def format_rate(rate, rate_mode="100"):
    return f"{rate:.4f}%" if rate_mode == "101" else f"{rate:.2f}%"


def _rate_max(rate_mode):
    return 101.0 if rate_mode == "101" else 100.0


def _stats(player, rate_mode="100"):
    counts = {k: _count(player, k) for k in KEYS}
    total = sum(counts.values())
    score = player.get("score")
    if score is None:
        score = sum(counts[k] * POINTS[k] for k in KEYS)
    elif isinstance(score, bool) or not isinstance(score, (int, float)):
        raise ValueError("score must be a number")
    return counts, total, int(score), rate_from_counts(counts, rate_mode)


def _difficulty_text(player):
    difficulty = player.get("song_difficulty")
    if not difficulty:
        return "難易度不明"
    difficulty = str(difficulty).upper()
    level = player.get("song_level")
    if level is None or str(level).strip() == "":
        return difficulty
    # APPEND はゲーム内表記に合わせて Lv.31+ のように「+」を付ける
    plus = "+" if difficulty == "APPEND" and "+" not in str(level) else ""
    return f"{difficulty} Lv.{level}{plus}"


def _song_text(player):
    title = player.get("song_title") or "曲名不明"
    return f"{title} ・ {_difficulty_text(player)}"


def _text_width(draw, text, font, stroke=0):
    box = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
    return box[2] - box[0]


def _fit_font(draw, text, size, max_width, bold=False, min_size=18):
    """max_width に収まるまでフォントを縮める。(font, stroke, text) を返す。
    最小サイズでも収まらなければ末尾を「…」で省略する。"""
    while size > min_size:
        font, stroke = _font(size, bold)
        if _text_width(draw, text, font, stroke) <= max_width:
            return font, stroke, text
        size -= 2
    font, stroke = _font(min_size, bold)
    while text and _text_width(draw, text + "…", font, stroke) > max_width:
        text = text[:-1]
    return font, stroke, (text + "…" if text else "…")


def _draw_text(draw, xy, text, size, fill, bold=False, anchor=None, max_width=None):
    if max_width is not None:
        font, stroke, text = _fit_font(draw, text, size, max_width, bold)
    else:
        font, stroke = _font(size, bold)
    draw.text(xy, text, font=font, fill=fill, anchor=anchor, stroke_width=stroke)
    return text


def _gradient_image(width, height, c1=GRADIENT_FROM, c2=GRADIENT_TO):
    bar = Image.new("RGB", (max(width, 1), max(height, 1)))
    bd = ImageDraw.Draw(bar)
    for i in range(bar.width):
        t = i / max(bar.width - 1, 1)
        bd.line(
            [(i, 0), (i, bar.height)],
            fill=tuple(int(c1[j] + (c2[j] - c1[j]) * t) for j in range(3)),
        )
    return bar


def _gradient_text(img, xy, text, size, bold=True):
    """文字マスクに左シアン→右ピンクのグラデーションを合成して描く。"""
    font, stroke = _font(size, bold)
    probe = ImageDraw.Draw(img)
    box = probe.textbbox(xy, text, font=font, stroke_width=stroke)
    width = max(box[2] - box[0], 1)
    height = max(box[3] - box[1], 1)
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).text(
        (xy[0] - box[0], xy[1] - box[1]),
        text,
        font=font,
        fill=255,
        stroke_width=stroke,
    )
    img.paste(_gradient_image(width, height), (box[0], box[1]), mask)


def _gradient_bar(img, x, y, w, h, frac):
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([x, y, x + w, y + h], h // 2, fill=TRACK)
    fw = max(int(w * min(frac, 1.0)), h if frac > 0 else 0)
    if fw <= 0:
        return
    mask = Image.new("L", (fw, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, fw, h], h // 2, fill=255)
    img.paste(_gradient_image(fw, h), (x, y), mask)


def _stacked_bar(img, x, y, w, h, counts):
    total = sum(counts.values()) or 1
    bar = Image.new("RGB", (w, h), TRACK)
    bd = ImageDraw.Draw(bar)
    cx = 0
    for key, label in zip(KEYS, LABELS):
        seg = int(w * counts[key] / total)
        if seg <= 0:
            continue
        bd.rectangle([cx, 0, cx + seg, h], fill=COLORS[label])
        cx += seg
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w, h], h // 2, fill=255)
    img.paste(bar, (x, y), mask)


def _base(height, title, subtitle):
    img = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([24, 24, WIDTH - 24, height - 24], 24, fill=CARD)
    _draw_text(draw, (LEFT, 48), title, 40, TEXT, bold=True,
               max_width=RIGHT - LEFT)
    _draw_text(draw, (LEFT, 108), subtitle, 28, MUTED,
               max_width=RIGHT - LEFT)
    return img, draw


def _render_single(player, rate_mode="100"):
    counts, total, score, rate = _stats(player, rate_mode)
    img, draw = _base(760, "スコア・達成率", _song_text(player))
    y = 180
    for key, label in zip(KEYS, LABELS):
        if label == "PERFECT":
            _gradient_text(img, (LEFT, y), label, 30)
            draw = ImageDraw.Draw(img)
        else:
            _draw_text(draw, (LEFT, y), label, 30, COLORS[label], bold=True)
        _draw_text(draw, (330, y - 6), f"{counts[key]:,}", 40, TEXT,
                   bold=True, anchor="ra")
        pct = counts[key] / total * 100 if total else 0.0
        _draw_text(draw, (360, y + 2), f"{pct:.1f}%", 26, MUTED)
        _gradient_bar(img, 520, y + 6, 344, 16,
                      counts[key] / total if total else 0)
        draw = ImageDraw.Draw(img)
        y += 62
    draw.line([(LEFT, y + 6), (RIGHT, y + 6)], fill=TRACK, width=2)
    y += 36
    max_score = total * 3
    _draw_text(draw, (LEFT, y), "SCORE", 28, MUTED, bold=True)
    _draw_text(draw, (230, y - 8), f"{score:,}", 44, TEXT, bold=True)
    score_pct = score / max_score * 100 if max_score else 0.0
    _draw_text(draw, (RIGHT, y + 4), f"/ {max_score:,} ({score_pct:.2f}%)",
               26, MUTED, anchor="ra")
    y += 72
    _draw_text(draw, (LEFT, y), "RATE", 28, MUTED, bold=True)
    _draw_text(draw, (230, y - 8), format_rate(rate, rate_mode), 44, GOLD,
               bold=True)
    _draw_text(draw, (RIGHT, y + 4), f"最大 {int(_rate_max(rate_mode))}%",
               26, MUTED, anchor="ra")
    y += 72
    _gradient_bar(img, LEFT, y, RIGHT - LEFT, 18, rate / _rate_max(rate_mode))
    draw = ImageDraw.Draw(img)
    _draw_text(draw, (RIGHT, y + 30), f"NOTES {total:,}", 24, MUTED,
               bold=True, anchor="ra")
    return img


def _ranked(players, rate_mode="100"):
    """result-embed.js と同じ順位付け: スコア優先、同点は精度の重み、
    完全同点は同順位。[(順位, 同率か, player, counts, total, score, rate)]"""
    entries = []
    for i, player in enumerate(players):
        counts, total, score, rate = _stats(player, rate_mode)
        weight = (
            counts["perfect"] * 1000 + counts["great"] * 10
            + counts["good"] * 5 - counts["bad"] * 100 - counts["miss"] * 500
        )
        name = player.get("name") or f"Player_{i + 1}"
        entries.append((name, player, counts, total, score, rate, weight))
    entries.sort(key=lambda e: (-e[4], -e[6]))
    ranked = []
    rank = 1
    for i, entry in enumerate(entries):
        tied = (
            i > 0
            and entry[4] == entries[i - 1][4]
            and entry[6] == entries[i - 1][6]
        )
        if not tied:
            rank = i + 1
        ranked.append((rank, tied) + entry[:6])
    return ranked


def _render_team(players, rate_mode="100"):
    ranked = _ranked(players, rate_mode)
    songs = {
        (p.get("song_title") or "", p.get("song_difficulty") or "")
        for p in players
    }
    subtitle = _song_text(players[0]) if len(songs) == 1 else "複数曲"
    height = 176 + len(ranked) * 110 + 154
    img, draw = _base(height, "スコア・達成率（チーム）", subtitle)
    y = 176
    for idx, (rank, tied, name, _player, counts, _total, score, rate) in enumerate(ranked):
        score_text = f"{score:,}  /  {format_rate(rate, rate_mode)}"
        score_font, score_stroke = _font(32, bold=True)
        score_width = _text_width(draw, score_text, score_font, score_stroke)
        label = f"{rank}位  {name}" + ("（同率）" if tied else "")
        _draw_text(draw, (LEFT, y), label, 32, TEXT, bold=True,
                   max_width=RIGHT - LEFT - score_width - 24)
        _draw_text(draw, (RIGHT, y), score_text, 32, GOLD, bold=True,
                   anchor="ra")
        y += 48
        _draw_text(draw, (LEFT, y),
                   " - ".join(str(counts[k]) for k in KEYS), 26, MUTED)
        _stacked_bar(img, 420, y + 6, RIGHT - 420, 14, counts)
        draw = ImageDraw.Draw(img)
        y += 62
        if idx < len(ranked) - 1:
            draw.line([(LEFT, y - 14), (RIGHT, y - 14)], fill=TRACK, width=2)
    _draw_text(draw, (LEFT, y + 6),
               "左から PERFECT / GREAT / GOOD / BAD / MISS の割合",
               24, MUTED, max_width=RIGHT - LEFT)
    return img


def _render_medley(players, rate_mode="100"):
    total_counts = {k: 0 for k in KEYS}
    for player in players:
        counts, _t, _s, _r = _stats(player)
        for key in KEYS:
            total_counts[key] += counts[key]
    total = sum(total_counts.values())
    score = sum(total_counts[k] * POINTS[k] for k in KEYS)
    rate = rate_from_counts(total_counts, rate_mode)
    height = 316 + len(players) * 112 + 168
    img, draw = _base(height, f"{len(players)}曲メドレースコア",
                      "合計スコアと達成率（総ノーツ加重）")
    _draw_text(draw, (LEFT, 168), f"{score:,}", 64, TEXT, bold=True)
    _draw_text(draw, (RIGHT, 190), f"RATE {format_rate(rate, rate_mode)}", 36, GOLD,
               bold=True, anchor="ra")
    _gradient_bar(img, LEFT, 256, RIGHT - LEFT, 18, rate / _rate_max(rate_mode))
    draw = ImageDraw.Draw(img)
    y = 316
    for i, player in enumerate(players, 1):
        counts, _total, song_score, song_rate = _stats(player, rate_mode)
        diff_text = _difficulty_text(player)
        diff_font, diff_stroke = _font(24)
        diff_width = _text_width(draw, diff_text, diff_font, diff_stroke)
        title = player.get("song_title") or "曲名不明"
        _draw_text(draw, (LEFT, y), f"{i}曲目  {title}", 30, TEXT,
                   bold=True, max_width=RIGHT - LEFT - diff_width - 24)
        _draw_text(draw, (RIGHT, y + 4), diff_text, 24, MUTED, anchor="ra")
        y += 46
        _draw_text(
            draw, (LEFT, y),
            f"{song_score:,}  /  {format_rate(song_rate, rate_mode)}   "
            + " - ".join(str(counts[k]) for k in KEYS),
            26, MUTED, max_width=540 - LEFT,
        )
        _stacked_bar(img, 560, y + 6, RIGHT - 560, 14, counts)
        draw = ImageDraw.Draw(img)
        y += 66
        if i < len(players):
            draw.line([(LEFT, y - 16), (RIGHT, y - 16)], fill=TRACK, width=2)
    return img


def render_card(payload):
    """payload を検証して PNG バイト列を返す。不正なら ValueError。"""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    card_type = payload.get("type")
    players = payload.get("players")
    if card_type not in ("single", "team", "medley"):
        raise ValueError("type must be single, team or medley")
    if not isinstance(players, list) or not players:
        raise ValueError("players must be a non-empty list")
    if len(players) > MAX_PLAYERS:
        raise ValueError(f"players must be at most {MAX_PLAYERS}")
    if any(not isinstance(p, dict) for p in players):
        raise ValueError("each player must be an object")
    rate_mode = payload.get("rate_mode", "100")
    if rate_mode not in ("100", "101"):
        raise ValueError('rate_mode must be "100" or "101"')
    if card_type == "single":
        if len(players) != 1:
            raise ValueError("single card needs exactly one player")
        img = _render_single(players[0], rate_mode)
    elif card_type == "team":
        img = _render_team(players, rate_mode)
    else:
        img = _render_medley(players, rate_mode)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()

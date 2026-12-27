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
          "song_difficulty": "APPEND" | null,  # プレイヤーごと（切断等は null）
          "perfect": 1486, "great": 4, "good": 0, "bad": 0, "miss": 5,
          "score": 4466                  # 省略時は判定から計算
        }, ...
      ]
    }

レベルは payload に含めない。描画時に曲名×難易度からマスターデータ
（/app/assets、環境変数 RESULT_CALC_ASSETS_DIR で差し替え可）で引いて
表示し、引けなければ難易度のみ表示する。旧 payload の song_level が
あっても無視する。

曲名の横には first_phrase（song-pronu の search_phrases 先頭）を
薄い文字で表示する。これも描画時に曲名から引くので payload には
含めなくてよい。player に "first_phrase" 文字列があればそれを優先し、
空文字列なら表示しない（公開 API 利用者向けの上書き口）。

新曲ランキングボードは type="ranking-board" で、songs に開催中の曲
（曲名・期限ラベル・参加者数・全AP達成者数・ジャケットの
assetbundleName・上位行）を持つ。ジャケットは assets/jackets 配下から
読む。表示名は呼び出し側（bot）が解決して渡す。

不正な payload は ValueError を投げる（呼び出し側で 400 にする）。
"""

import os
import re
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from difficulty_resolve import assets_dir, load_first_phrase_map, load_level_map

# フォント候補（上から順に探す）。本番コンテナには M PLUS 1 の
# 可変フォント（wght 100-900）を Dockerfile で取得して入れる。
# 通常=Medium(500)、太字=Bold(700) を variation で指定する。
# 開発環境など M PLUS 1 が無い場合は Noto Sans CJK 等で代用する。
_MPLUS1_PATH = "/usr/share/fonts/truetype/mplus1/MPLUS1-wght.ttf"
_FONT_CANDIDATES = {
    False: [
        _MPLUS1_PATH,
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/ipaexfont-gothic/ipaexg.ttf",
        "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ],
    True: [
        _MPLUS1_PATH,
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/ipaexfont-gothic/ipaexg.ttf",
        "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ],
}
# M PLUS 1 のウェイト指定（通常=Medium、太字=Bold）
_FONT_WEIGHTS = {False: 500, True: 700}
_font_path_cache = {}


def _font_path(bold):
    # CARD_FONT_PATH で明示指定できる（ローカル確認用）
    override = os.environ.get("CARD_FONT_PATH")
    if override and os.path.exists(override):
        return override
    if bold not in _font_path_cache:
        _font_path_cache[bold] = next(
            (p for p in _FONT_CANDIDATES[bold] if os.path.exists(p)), None
        )
    return _font_path_cache[bold]


def _font(size, bold=False):
    """(フォント, stroke_width) を返す。

    M PLUS 1 のような可変フォントでは wght を Medium/Bold に指定する
    （既定値が Thin(100) なので指定は必須）。可変フォントでない
    代用フォントでは variation 指定をスキップし、太字ファイルが無く
    通常ウェイトで代用する場合だけ stroke で太らせて見た目を寄せる。
    """
    path = _font_path(bold)
    if path is None:
        return ImageFont.load_default(), 0
    # Noto Sans CJK の TTC は index 0 が JP
    font = ImageFont.truetype(path, size, index=0)
    try:
        font.set_variation_by_axes([_FONT_WEIGHTS[bold]])
        return font, 0
    except (OSError, AttributeError):
        pass
    stroke = 1 if bold and path == _font_path(False) else 0
    return font, stroke


BG = (27, 32, 54)
CARD = (43, 49, 79)
TRACK = (72, 78, 108)
TEXT = (240, 242, 250)
MUTED = (168, 175, 205)
# 曲名横のフレーズ用。MUTED よりさらに薄くして曲名を邪魔しない
PHRASE = (118, 126, 158)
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

WIDTH = 1280
HEIGHT = 720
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
    """「MASTER Lv.32」形式の表示文字列。レベルはマスターデータから引く。

    難易度が null（切断・逆引き不能）なら「難易度不明」。レベルが
    引けなければ難易度のみ。payload の song_level は見ない（旧形式互換
    のため残っていても無視）。
    """
    difficulty = player.get("song_difficulty")
    if not difficulty:
        return "難易度不明"
    difficulty = str(difficulty).upper()
    level = load_level_map().get((player.get("song_title"), difficulty))
    if level is None:
        return difficulty
    # APPEND はゲーム内表記に合わせて Lv.31+ のように「+」を付ける
    plus = "+" if difficulty == "APPEND" else ""
    return f"{difficulty} Lv.{level}{plus}"


def _first_phrase(player):
    """曲名横に出すフレーズ。無ければ None。

    payload の first_phrase（文字列）があれば優先し、空文字列は
    「表示しない」の指定として扱う。無ければ song-pronu の
    search_phrases 先頭を曲名から引く。曲名未確定・表に無い曲は None。
    """
    override = player.get("first_phrase")
    if isinstance(override, str):
        return override or None
    title = player.get("song_title")
    if not title:
        return None
    return load_first_phrase_map().get(title)


def _team_subtitle(players):
    """チームカードの見出し。曲名のみ（難易度はプレイヤー行に出す）。"""
    titles = {p.get("song_title") or "" for p in players}
    if len(titles) != 1:
        return "複数曲"
    return players[0].get("song_title") or "曲名不明"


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


def _draw_phrase_after(draw, x, y, phrase, title_size, max_x):
    """曲名の右横（x, y は曲名の描画位置）にフレーズを薄く描く。

    曲名を優先し、フレーズは余った幅に入る場合だけ描く。入らなければ
    フォントを少し縮め、それでも入らなければ描かない（省略記号で
    切れたフレーズは意味が無いため）。描けたら True。
    """
    if not phrase:
        return False
    gap = 18
    size = max(title_size - 6, 18)
    while size >= 18:
        font, stroke = _font(size)
        if x + gap + _text_width(draw, phrase, font, stroke) <= max_x:
            # 小さい文字を曲名のベースラインに寄せる
            draw.text(
                (x + gap, y + (title_size - size) - 2),
                phrase, font=font, fill=PHRASE, stroke_width=stroke,
            )
            return True
        size -= 2
    return False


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


def _base(height, title, subtitle=None, subtitle_phrase=None):
    img = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([24, 24, WIDTH - 24, height - 24], 24, fill=CARD)
    _draw_text(draw, (LEFT, 44), title, 40, TEXT, bold=True,
               max_width=RIGHT - LEFT)
    if subtitle:
        font, stroke, fitted = _fit_font(
            draw, subtitle, 27, RIGHT - LEFT)
        draw.text((LEFT, 100), fitted, font=font, fill=MUTED,
                  stroke_width=stroke)
        if fitted == subtitle:
            _draw_phrase_after(
                draw, LEFT + _text_width(draw, fitted, font, stroke),
                100, subtitle_phrase, 27, RIGHT)
    return img, draw


def _wrap_lines(draw, text, size, max_width, bold=False, max_lines=2):
    """text を max_width で折り返す。(font, stroke, [行]) を返す。
    max_lines に収まらなければフォントを縮め、それでも駄目なら省略する。"""
    while size >= 20:
        font, stroke = _font(size, bold)
        lines, line = [], ""
        for ch in text:
            if line and _text_width(draw, line + ch, font, stroke) > max_width:
                lines.append(line)
                line = ch
            else:
                line += ch
        if line:
            lines.append(line)
        if len(lines) <= max_lines:
            return font, stroke, lines
        size -= 2
    font, stroke, fitted = _fit_font(draw, text, 20, max_width, bold)
    return font, stroke, [fitted]


def _render_single(player, rate_mode="100"):
    counts, total, score, rate = _stats(player, rate_mode)
    img, draw = _base(HEIGHT, "スコア・達成率")
    # 左カラム: 曲名・難易度・SCORE・RATE
    title = player.get("song_title") or "曲名不明"
    font, stroke, lines = _wrap_lines(draw, title, 30, 508, bold=True)
    y = 104
    for line in lines:
        draw.text((LEFT, y), line, font=font, fill=TEXT, stroke_width=stroke)
        y += 42
    # フレーズは曲名の最終行の右横へ。曲名が省略されていたら出さない
    if lines and "…" not in lines[-1]:
        _draw_phrase_after(
            draw, LEFT + _text_width(draw, lines[-1], font, stroke),
            y - 42, _first_phrase(player),
            getattr(font, "size", 30), LEFT + 508)
    _draw_text(draw, (LEFT, y + 8), _difficulty_text(player), 27, MUTED,
               max_width=508)
    draw.line([(620, 56), (620, HEIGHT - 56)], fill=TRACK, width=2)
    _draw_text(draw, (LEFT, 300), "SCORE", 26, MUTED, bold=True)
    _draw_text(draw, (LEFT, 336), f"{score:,}", 64, TEXT, bold=True,
               max_width=508)
    max_score = total * 3
    score_pct = score / max_score * 100 if max_score else 0.0
    _draw_text(draw, (LEFT, 416), f"/ {max_score:,} ({score_pct:.2f}%)",
               26, MUTED)
    _draw_text(draw, (LEFT, 486), "RATE", 26, MUTED, bold=True)
    _draw_text(draw, (LEFT, 522), format_rate(rate, rate_mode), 64, GOLD,
               bold=True, max_width=380)
    _draw_text(draw, (564, 548), f"最大 {int(_rate_max(rate_mode))}%",
               24, MUTED, anchor="ra")
    _gradient_bar(img, LEFT, 612, 508, 16, rate / _rate_max(rate_mode))
    draw = ImageDraw.Draw(img)
    _draw_text(draw, (564, 640), f"NOTES {total:,}", 23, MUTED,
               bold=True, anchor="ra")
    # 右カラム: 判定内訳
    y = 64
    for key, label in zip(KEYS, LABELS):
        if label == "PERFECT":
            _gradient_text(img, (664, y), label, 30)
            draw = ImageDraw.Draw(img)
        else:
            _draw_text(draw, (664, y), label, 30, COLORS[label], bold=True)
        _draw_text(draw, (1010, y - 8), f"{counts[key]:,}", 42, TEXT,
                   bold=True, anchor="ra")
        pct = counts[key] / total * 100 if total else 0.0
        _draw_text(draw, (RIGHT, y + 2), f"{pct:.1f}%", 26, MUTED,
                   anchor="ra")
        _gradient_bar(img, 664, y + 52, RIGHT - 664, 14,
                      counts[key] / total if total else 0)
        draw = ImageDraw.Draw(img)
        y += 122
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
    # 見出しは曲名のみ。難易度はプレイヤーごとに違うので各行に出す
    subtitle = _team_subtitle(players)
    # 全員同じ曲のときだけ、見出しの曲名横にフレーズを出す
    subtitle_phrase = (
        _first_phrase(players[0])
        if subtitle not in ("複数曲", "曲名不明") else None
    )
    n = len(ranked)
    if n <= 5:
        height = HEIGHT
        row_h = min(140, (HEIGHT - 156 - 56) // n)
    else:
        row_h = 98
        height = 156 + n * row_h + 56
    img, draw = _base(height, "スコア・達成率（チーム）", subtitle,
                      subtitle_phrase)
    y = 156
    for rank, tied, name, player, counts, _total, score, rate in ranked:
        label = f"{rank}位  {name}" + ("（同率）" if tied else "")
        _draw_text(draw, (LEFT, y), label, 30, TEXT, bold=True,
                   max_width=600)
        _draw_text(draw, (760, y - 4), f"{score:,}", 34, TEXT, bold=True,
                   anchor="ra")
        _draw_text(draw, (960, y), format_rate(rate, rate_mode), 28, GOLD,
                   bold=True, anchor="ra")
        _draw_text(draw, (RIGHT, y + 4),
                   " - ".join(str(counts[k]) for k in KEYS), 25, MUTED,
                   anchor="ra")
        # 難易度（＋マスター由来レベル）は名前の下に。切断等は難易度不明
        _draw_text(draw, (LEFT, y + 42), _difficulty_text(player), 23,
                   MUTED, max_width=600)
        _stacked_bar(img, LEFT, y + 74, RIGHT - LEFT, 13, counts)
        draw = ImageDraw.Draw(img)
        y += row_h
    _draw_text(draw, (LEFT, y + 2),
               "左から PERFECT / GREAT / GOOD / BAD / MISS の割合",
               23, MUTED, max_width=RIGHT - LEFT)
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
    n = len(players)
    if n <= 5:
        height = HEIGHT
        row_h = min(196, (HEIGHT - 72 - 40) // n)
    else:
        row_h = 121
        height = 72 + n * row_h + 40
    img, draw = _base(height, f"{n}曲メドレースコア")
    _draw_text(draw, (LEFT, 110), "合計スコアと達成率", 26, MUTED)
    _draw_text(draw, (LEFT, 146), "（総ノーツ加重）", 26, MUTED)
    draw.line([(540, 56), (540, height - 56)], fill=TRACK, width=2)
    # 左カラム: 合計（高さが伸びた場合は中央寄せ）
    score_y = max(300, height // 2 - 60)
    _draw_text(draw, (LEFT, score_y), "SCORE", 26, MUTED, bold=True)
    _draw_text(draw, (LEFT, score_y + 36), f"{score:,}", 64, TEXT,
               bold=True, max_width=428)
    _draw_text(draw, (LEFT, score_y + 186), "RATE", 26, MUTED, bold=True)
    _draw_text(draw, (LEFT, score_y + 222), format_rate(rate, rate_mode),
               64, GOLD, bold=True, max_width=428)
    _gradient_bar(img, LEFT, score_y + 312, 428, 16,
                  rate / _rate_max(rate_mode))
    draw = ImageDraw.Draw(img)
    _draw_text(draw, (484, score_y + 340), f"NOTES {total:,}", 23, MUTED,
               bold=True, anchor="ra")
    # 右カラム: 曲別リスト
    compact = row_h < 170
    y = 72
    for i, player in enumerate(players, 1):
        counts, _total, song_score, song_rate = _stats(player, rate_mode)
        diff_text = _difficulty_text(player)
        title = player.get("song_title") or "曲名不明"
        title_size = 26 if compact else 29
        title_text = f"{i}曲目  {title}"
        font, stroke, fitted = _fit_font(
            draw, title_text, title_size, RIGHT - 584, bold=True)
        draw.text((584, y), fitted, font=font, fill=TEXT,
                  stroke_width=stroke)
        if fitted == title_text:
            _draw_phrase_after(
                draw, 584 + _text_width(draw, fitted, font, stroke),
                y, _first_phrase(player),
                getattr(font, "size", title_size), RIGHT)
        counts_text = " - ".join(str(counts[k]) for k in KEYS)
        if compact:
            _draw_text(
                draw, (584, y + 40),
                f"{song_score:,}  /  {format_rate(song_rate, rate_mode)}",
                26, GOLD, bold=True)
            _draw_text(draw, (RIGHT, y + 44), diff_text, 23, MUTED,
                       anchor="ra")
            _draw_text(draw, (584, y + 82), counts_text, 24, MUTED)
            _stacked_bar(img, 900, y + 88, RIGHT - 900, 13, counts)
        else:
            _draw_text(draw, (RIGHT, y + 42), diff_text, 24, MUTED,
                       anchor="ra")
            _draw_text(
                draw, (584, y + 48),
                f"{song_score:,}  /  {format_rate(song_rate, rate_mode)}",
                28, GOLD, bold=True)
            _draw_text(draw, (584, y + 96), counts_text, 25, MUTED)
            _stacked_bar(img, 900, y + 102, RIGHT - 900, 13, counts)
        draw = ImageDraw.Draw(img)
        y += row_h
        if i < n:
            draw.line([(584, y - 28 if not compact else y - 14),
                       (RIGHT, y - 28 if not compact else y - 14)],
                      fill=TRACK, width=2)
    return img


# ---- 新曲ランキングボード -------------------------------------------------

MAX_BOARD_SONGS = 8
MAX_BOARD_ROWS = 10
_JACKET_BUNDLE_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _board_number(value, field, minimum=0):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number")
    if value < minimum:
        raise ValueError(f"{field} must not be less than {minimum}")
    return value


def _board_text(value, field, max_length=200):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    return value[:max_length]


def _validate_board_payload(payload):
    songs = payload.get("songs")
    if not isinstance(songs, list):
        raise ValueError("songs must be a list")
    if len(songs) > MAX_BOARD_SONGS:
        raise ValueError(f"songs must be at most {MAX_BOARD_SONGS}")
    omitted = payload.get("omitted_songs", 0)
    _board_number(omitted, "omitted_songs")
    normalized = []
    for song in songs:
        if not isinstance(song, dict):
            raise ValueError("each song must be an object")
        rows = song.get("rows", [])
        if not isinstance(rows, list) or len(rows) > MAX_BOARD_ROWS:
            raise ValueError(f"rows must be a list of at most {MAX_BOARD_ROWS}")
        normalized_rows = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("each row must be an object")
            normalized_rows.append({
                "rank": int(_board_number(row.get("rank"), "rank", 1)),
                "name": _board_text(row.get("name"), "name", 100) or "参加者",
                "points": float(_board_number(row.get("points"), "points")),
                "ap_count": int(_board_number(row.get("ap_count", 0), "ap_count")),
                "fc_count": int(_board_number(row.get("fc_count", 0), "fc_count")),
                "breakdown": _board_text(row.get("breakdown"), "breakdown", 120),
            })
        jacket = song.get("jacket")
        if jacket is not None and not isinstance(jacket, str):
            raise ValueError("jacket must be a string or null")
        normalized.append({
            "title": _board_text(song.get("title"), "title") or "曲名不明",
            "deadline": _board_text(song.get("deadline"), "deadline", 80),
            "participants": int(_board_number(
                song.get("participants", 0), "participants")),
            "all_ap_count": int(_board_number(
                song.get("all_ap_count", 0), "all_ap_count")),
            "max_points": float(_board_number(
                song.get("max_points", 0), "max_points")),
            "jacket": jacket,
            "rows": normalized_rows,
        })
    return normalized, int(omitted)


def _load_jacket(bundle, size):
    """assets/jackets/<bundle>.png を正方形に切り抜いて返す。無ければ None。"""
    if not bundle or not _JACKET_BUNDLE_RE.match(bundle):
        return None
    path = os.path.join(assets_dir(), "jackets", f"{bundle}.png")
    try:
        with Image.open(path) as source:
            img = source.convert("RGB")
    except (OSError, ValueError):
        return None
    side = min(img.size)
    left = (img.width - side) // 2
    top = (img.height - side) // 2
    img = img.crop((left, top, left + side, top + side))
    img = img.resize((size, size), Image.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, size, size], max(8, size // 10), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def _paste_jacket(img, draw, bundle, x, y, size):
    jacket = _load_jacket(bundle, size)
    if jacket is None:
        draw.rounded_rectangle(
            [x, y, x + size, y + size], max(8, size // 10), fill=TRACK)
        _draw_text(draw, (x + size // 2, y + size // 2), "♪",
                   max(24, size // 2), MUTED, bold=True, anchor="mm")
        return
    img.paste(jacket, (x, y), jacket)


def _board_row(draw, x, y, width, row, compact=False):
    rank_color = GOLD if row["rank"] == 1 else TEXT
    _draw_text(draw, (x, y), f"{row['rank']}位", 24 if compact else 27,
               rank_color, bold=True)
    name_x = x + (72 if compact else 84)
    points_text = f"{row['points']:.2f}点"
    detail_text = f"AP×{row['ap_count']} FC×{row['fc_count']}"
    right_width = 250 if compact else 300
    name_width = width - (name_x - x) - right_width
    if row["breakdown"] and not compact:
        name_width = min(name_width, 330)
    _draw_text(draw, (name_x, y), row["name"], 24 if compact else 27,
               TEXT, bold=True, max_width=name_width)
    _draw_text(draw, (x + width, y), f"{points_text}  {detail_text}",
               23 if compact else 25, GOLD if row["rank"] == 1 else MUTED,
               bold=True, anchor="ra")
    if row["breakdown"] and not compact:
        _draw_text(draw, (name_x + 348, y + 5), row["breakdown"], 21,
                   PHRASE, max_width=width - (name_x - x) - 348 - right_width)


def _render_ranking_board(payload):
    songs, omitted = _validate_board_payload(payload)
    if not songs:
        img, draw = _base(420, "新曲ランキングボード")
        _draw_text(draw, (LEFT, 150), "開催中のランキングはないよ。",
                   34, TEXT, bold=True)
        _draw_text(draw, (LEFT, 214),
                   "新曲が追加されたら、このチャンネルへリザルトを投稿しよう！",
                   27, MUTED, max_width=RIGHT - LEFT)
        _draw_text(draw, (LEFT, 286),
                   "ソロ・メドレー内のソロ・対戦リザルトが対象だよ。",
                   25, PHRASE, max_width=RIGHT - LEFT)
        return img

    if len(songs) == 1:
        song = songs[0]
        img, draw = _base(780, "新曲ランキングボード")
        _paste_jacket(img, draw, song["jacket"], LEFT, 104, 132)
        draw = ImageDraw.Draw(img)
        text_x = LEFT + 156
        _draw_text(draw, (text_x, 104), song["title"], 36, TEXT, bold=True,
                   max_width=RIGHT - text_x)
        meta = []
        if song["deadline"]:
            meta.append(f"期限 {song['deadline']}")
        meta.append(f"参加者 {song['participants']}人")
        meta.append(f"全AP {song['all_ap_count']}人")
        if song["max_points"]:
            meta.append(f"{song['max_points']:.0f}点満点")
        _draw_text(draw, (text_x, 156), "　".join(meta), 25, MUTED,
                   max_width=RIGHT - text_x)
        _draw_text(
            draw, (text_x, 198),
            "あとこれを投稿しよう！ 難易度ごとの自己ベストで競うよ。",
            24, PHRASE, max_width=RIGHT - text_x)
        draw.line([(LEFT, 258), (RIGHT, 258)], fill=TRACK, width=2)
        y = 278
        if not song["rows"]:
            _draw_text(draw, (LEFT, y + 20),
                       "まだエントリーがないよ。最初の投稿を待ってるね。",
                       30, TEXT, bold=True, max_width=RIGHT - LEFT)
        for row in song["rows"][:10]:
            _board_row(draw, LEFT, y, RIGHT - LEFT, row)
            y += 42
        if song["participants"] > len(song["rows"]):
            _draw_text(
                draw, (LEFT, 716),
                f"ほか{song['participants'] - len(song['rows'])}人"
                "（自分の順位はボードのボタンで確認できるよ）",
                23, MUTED, max_width=RIGHT - LEFT)
        return img

    columns = 2
    card_w = (RIGHT - LEFT - 20) // columns
    card_h = 238
    card_rows = (len(songs) + columns - 1) // columns
    height = 140 + card_rows * (card_h + 18) + 44
    img, draw = _base(height, "新曲ランキングボード")
    _draw_text(
        draw, (LEFT, 96),
        f"開催中 {len(songs) + omitted}曲　あとこれを投稿しよう！",
        26, MUTED, max_width=RIGHT - LEFT)
    for index, song in enumerate(songs):
        x = LEFT + (index % columns) * (card_w + 20)
        y = 140 + (index // columns) * (card_h + 18)
        draw.rounded_rectangle(
            [x, y, x + card_w, y + card_h], 18, fill=BG)
        _paste_jacket(img, draw, song["jacket"], x + 18, y + 18, 76)
        draw = ImageDraw.Draw(img)
        text_x = x + 110
        _draw_text(draw, (text_x, y + 18), song["title"], 27, TEXT,
                   bold=True, max_width=x + card_w - text_x - 18)
        meta = []
        if song["deadline"]:
            meta.append(f"期限 {song['deadline']}")
        meta.append(f"参加者 {song['participants']}人")
        meta.append(f"全AP {song['all_ap_count']}人")
        _draw_text(draw, (text_x, y + 58), "　".join(meta), 22, MUTED,
                   max_width=x + card_w - text_x - 18)
        row_y = y + 112
        if not song["rows"]:
            _draw_text(draw, (x + 18, row_y),
                       "まだエントリーがないよ", 24, MUTED,
                       max_width=card_w - 36)
        for row in song["rows"][:3]:
            _board_row(draw, x + 18, row_y, card_w - 36, row, compact=True)
            row_y += 40
    if omitted:
        _draw_text(draw, (LEFT, height - 38), f"ほか{omitted}曲開催中",
                   23, MUTED)
    return img


def render_card(payload):
    """payload を検証して PNG バイト列を返す。不正なら ValueError。"""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    card_type = payload.get("type")
    if card_type == "ranking-board":
        img = _render_ranking_board(payload)
        buf = BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    players = payload.get("players")
    if card_type not in ("single", "team", "medley"):
        raise ValueError("type must be single, team, medley or ranking-board")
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

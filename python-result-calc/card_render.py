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

新曲チャレンジのボードは type="ranking-board" で、songs に開催中の曲
（曲名・期限ラベル・残り表示・phase・参加者数・全AP達成者数・
ジャケットの assetbundleName・上位行）を持つ。曲ブロックを縦積みし、
開催中は外枠＋「開催中」バッジ、1〜3位は難易度別カラーの
積み上げ横棒グラフ付き大きい行、4〜5位は小さい行で描く。
mode="my-rank" は「あなたの順位」用で、各曲に本人の行だけを持つ。
イベント名は payload の event_name（bot 側の EVENT_NAME 定数）で渡す。

開催中ランキング対象のリザルトカードは、single / medley payload に
event={name, songs:[{title, rank, points, ap_count, fc_count,
max_points, segments, missing, improved, provisional, deadline,
remaining}]} を付けるとイベント仕様（外枠＋開催中バッジ＋順位帯）
で描く。event が無いカードは従来通り。
ジャケットは assets/jackets 配下から読む。表示名と難易度別点数は
呼び出し側（bot）が解決して渡す。

不正な payload は ValueError を投げる（呼び出し側で 400 にする）。
"""

import os
import re
import struct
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

# 主フォントに無い記号（♣・★・♪等）のフォールバック候補。
# 本番コンテナには Dockerfile で fonts-dejavu-core（DejaVu Sans /
# Bold、約2.3MB）を入れる。カラー絵文字はどの候補にも無いため
# 豆腐にせず省略する（_segment_runs 参照）。
_FALLBACK_CANDIDATES = {
    False: [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansSymbols2-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansSymbols-Regular.ttf",
    ],
    True: [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansSymbols2-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansSymbols-Regular.ttf",
    ],
}
_fallback_paths_cache = {}
_coverage_cache = {}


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
        font = ImageFont.load_default()
        font._card_size = size
        font._card_bold = bold
        return font, 0
    # Noto Sans CJK の TTC は index 0 が JP
    font = ImageFont.truetype(path, size, index=0)
    # フォールバック振り分け（_segment_runs）用にサイズと太字を覚える
    font._card_size = size
    font._card_bold = bold
    try:
        font.set_variation_by_axes([_FONT_WEIGHTS[bold]])
        return font, 0
    except (OSError, AttributeError):
        pass
    stroke = 1 if bold and path == _font_path(False) else 0
    return font, stroke


def _fallback_paths(bold):
    if bold not in _fallback_paths_cache:
        override = os.environ.get("CARD_FALLBACK_FONT_PATH")
        paths = [override] if override and os.path.exists(override) else []
        paths += [p for p in _FALLBACK_CANDIDATES[bold]
                  if os.path.exists(p) and p not in paths]
        _fallback_paths_cache[bold] = paths
    return _fallback_paths_cache[bold]


def _parse_cmap(data):
    """TTF/TTC 先頭フォントの cmap から収録コードポイント集合を返す。

    fontTools への依存を増やさないための最小実装（format 4 / 12）。
    読めなければ空集合（全文字フォールバック扱い）にする。
    """
    try:
        offset = 0
        if data[:4] == b"ttcf":
            offset = struct.unpack_from(">I", data, 12)[0]
        num_tables = struct.unpack_from(">H", data, offset + 4)[0]
        cmap_offset = None
        for i in range(num_tables):
            rec = offset + 12 + i * 16
            if data[rec:rec + 4] == b"cmap":
                cmap_offset = struct.unpack_from(">I", data, rec + 8)[0]
                break
        if cmap_offset is None:
            return frozenset()
        num_sub = struct.unpack_from(">H", data, cmap_offset + 2)[0]
        subtables = []
        for i in range(num_sub):
            rec = cmap_offset + 4 + i * 8
            platform, encoding, sub = struct.unpack_from(">HHI", data, rec)
            fmt = struct.unpack_from(">H", data, cmap_offset + sub)[0]
            # Unicode フル（format 12）を最優先、次に BMP（format 4）
            rank = {(0, 12): 0, (3, 12): 0, (0, 4): 1, (3, 4): 1}.get(
                (platform, fmt), 9)
            subtables.append((rank, cmap_offset + sub, fmt))
        subtables.sort()
        covered = set()
        for _rank, sub, fmt in subtables:
            if fmt == 12:
                n_groups = struct.unpack_from(">I", data, sub + 12)[0]
                for i in range(n_groups):
                    start, end, _glyph = struct.unpack_from(
                        ">III", data, sub + 16 + i * 12)
                    covered.update(range(start, end + 1))
                return frozenset(covered)
            if fmt == 4:
                seg_count = struct.unpack_from(">H", data, sub + 6)[0] // 2
                end_off = sub + 14
                start_off = end_off + 2 * seg_count + 2
                delta_off = start_off + 2 * seg_count
                range_off = delta_off + 2 * seg_count
                for i in range(seg_count):
                    end = struct.unpack_from(
                        ">H", data, end_off + i * 2)[0]
                    start = struct.unpack_from(
                        ">H", data, start_off + i * 2)[0]
                    delta = struct.unpack_from(
                        ">h", data, delta_off + i * 2)[0]
                    ro = struct.unpack_from(
                        ">H", data, range_off + i * 2)[0]
                    for cp in range(start, min(end, 0xFFFE) + 1):
                        if ro == 0:
                            glyph = (cp + delta) & 0xFFFF
                        else:
                            glyph_off = (range_off + i * 2 + ro
                                         + (cp - start) * 2)
                            glyph = struct.unpack_from(
                                ">H", data, glyph_off)[0]
                            if glyph:
                                glyph = (glyph + delta) & 0xFFFF
                        if glyph:
                            covered.add(cp)
                return frozenset(covered)
    except (struct.error, IndexError, OverflowError):
        pass
    return frozenset()


def _coverage(path):
    if path not in _coverage_cache:
        try:
            with open(path, "rb") as f:
                _coverage_cache[path] = _parse_cmap(f.read())
        except OSError:
            _coverage_cache[path] = frozenset()
    return _coverage_cache[path]


def _segment_runs(text, size, bold):
    """text を (文字列, フォント, stroke) のランへ分ける。

    主フォントにグリフがある文字は主フォント、無い文字は
    フォールバック候補のうち収録している最初のフォントで描く。
    どこにも無い文字（カラー絵文字・異体字セレクタ等）は豆腐に
    せず省略する。空白は主フォントの幅で残す。
    """
    primary, primary_stroke = _font(size, bold)
    primary_path = _font_path(bold)
    fallbacks = []
    for path in _fallback_paths(bold):
        if path == primary_path:
            continue
        font = ImageFont.truetype(path, size, index=0)
        try:
            font.set_variation_by_axes([_FONT_WEIGHTS[bold]])
        except (OSError, AttributeError):
            pass
        fallbacks.append((path, font))
    runs = []

    def push(ch, font, stroke):
        if runs and runs[-1][1] is font and runs[-1][2] == stroke:
            runs[-1][0] += ch
        else:
            runs.append([ch, font, stroke])

    for ch in str(text):
        cp = ord(ch)
        if ch.isspace() or primary_path is None \
                or cp in _coverage(primary_path):
            push(ch, primary, primary_stroke)
            continue
        for path, font in fallbacks:
            if cp in _coverage(path):
                push(ch, font, 0)
                break
        # 収録フォントが無い文字は省略する
    return [(run, font, stroke) for run, font, stroke in runs]


def _runs_width(runs):
    width = 0.0
    for run, font, stroke in runs:
        width += font.getlength(run) + stroke * 2
    return width


def _draw_runs(draw, xy, text, size, bold, fill, anchor=None):
    """フォールバック込みで text を描く。anchor は la/ra/mm 等。

    幅はランごとの実測合計で、_text_width と一致させる。
    ベースラインを揃えてランを横に並べる。
    """
    runs = _segment_runs(text, size, bold)
    if not runs:
        return
    total = _runs_width(runs)
    anchor = anchor or "la"
    x, y = xy
    if anchor[0] == "m":
        x -= total / 2
    elif anchor[0] == "r":
        x -= total
    ascent, descent = runs[0][1].getmetrics()
    if len(anchor) > 1 and anchor[1] == "m":
        baseline = y + (ascent - descent) / 2
    elif len(anchor) > 1 and anchor[1] == "s":
        baseline = y
    elif len(anchor) > 1 and anchor[1] == "d":
        baseline = y - descent
    else:  # "a"（ascender 上端）が既定
        baseline = y + ascent
    for run, font, stroke in runs:
        draw.text((x, baseline), run, font=font, fill=fill,
                  anchor="ls", stroke_width=stroke)
        x += font.getlength(run) + stroke * 2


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
    # フォールバック文字の幅も実描画（_draw_runs）と一致させる
    size = getattr(font, "_card_size", getattr(font, "size", 20))
    bold = getattr(font, "_card_bold", False)
    return _runs_width(_segment_runs(text, size, bold))


def _draw_with_font(draw, xy, text, font, fill, anchor=None):
    size = getattr(font, "_card_size", getattr(font, "size", 20))
    bold = getattr(font, "_card_bold", False)
    _draw_runs(draw, xy, text, size, bold, fill, anchor=anchor)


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


def _draw_text(draw, xy, text, size, fill, bold=False, anchor=None,
               max_width=None, min_size=18):
    if max_width is not None:
        font, stroke, text = _fit_font(
            draw, text, size, max_width, bold, min_size=min_size)
        size = font._card_size
    _draw_runs(draw, xy, text, size, bold, fill, anchor=anchor)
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
            _draw_with_font(
                draw, (x + gap, y + (title_size - size) - 2),
                phrase, font, PHRASE)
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
    runs = _segment_runs(text, size, bold)
    width = max(int(_runs_width(runs)) + 2, 1)
    ascent, descent = runs[0][1].getmetrics() if runs else (size, 0)
    height = max(ascent + descent, 1)
    mask = Image.new("L", (width, height), 0)
    _draw_runs(ImageDraw.Draw(mask), (0, 0), text, size, bold, 255)
    img.paste(_gradient_image(width, height), (xy[0], xy[1]), mask)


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


def _base(height, title, subtitle=None, subtitle_phrase=None, panel=True):
    img = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(img)
    if panel:
        draw.rounded_rectangle(
            [24, 24, WIDTH - 24, height - 24], 24, fill=CARD)
    _draw_text(draw, (LEFT, 44), title, 40, TEXT, bold=True,
               max_width=RIGHT - LEFT)
    if subtitle:
        font, stroke, fitted = _fit_font(
            draw, subtitle, 27, RIGHT - LEFT)
        _draw_with_font(draw, (LEFT, 100), fitted, font, MUTED)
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
        _draw_with_font(draw, (LEFT, y), line, font, TEXT)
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
        _draw_with_font(draw, (584, y), fitted, font, TEXT)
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


# ---- 新曲チャレンジ ボード -------------------------------------------------
#
# 曲ごとに1ブロックを縦積みする。開催中のブロックは外枠＋右上に
# 「開催中」バッジ。1〜3位は大きい行で難易度別カラーの積み上げ
# 横棒グラフ（満点=100%、全難易度APで満タン）を付け、4〜5位は
# 小さい1行表示。mode="my-rank" は「自分の順位」用で、各曲に
# 本人の行（未参加なら空のバー）だけを描く。

MAX_BOARD_SONGS = 8
MAX_BOARD_ROWS = 8  # 大きい行 最大6 + 小さい行 最大2
_JACKET_BUNDLE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
# bot/result-embed.js の難易度カラーと揃える
DIFFICULTY_COLORS = {
    "EASY": (0x57, 0xC7, 0x85),
    "NORMAL": (0x4A, 0xA3, 0xDF),
    "HARD": (0xF2, 0x99, 0x4A),
    "EXPERT": (0xEB, 0x57, 0x57),
    "MASTER": (0x9B, 0x51, 0xE0),
    "APPEND": (0xF2, 0x7B, 0xB5),
}
DIFFICULTY_SHORT = {
    "EASY": "E", "NORMAL": "N", "HARD": "H",
    "EXPERT": "EX", "MASTER": "M", "APPEND": "APD",
}
SEGMENT_STATUSES = {"ap", "fc", "posted", "missing"}
BOARD_ACCENT = (0x57, 0xC7, 0x85)
# イベント名の既定値。正は bot 側 logic.js の EVENT_NAME で、
# payload の event_name / event.name があればそちらを使う。
EVENT_NAME_DEFAULT = "新曲チャレンジ"
BOARD_FINAL_FRAME = (120, 128, 160)
BAR_TEXT_DARK = (24, 28, 44)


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


def _validate_segments(raw):
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 6:
        raise ValueError("segments must be a list of at most 6")
    segments = []
    for seg in raw:
        if not isinstance(seg, dict):
            raise ValueError("each segment must be an object")
        difficulty = seg.get("difficulty")
        if difficulty not in DIFFICULTY_COLORS:
            raise ValueError("segment difficulty is invalid")
        points = float(_board_number(seg.get("points", 0), "segment points"))
        # cap は難易度ごとの枠（譜面レベル^1.5÷4）。旧 payload には
        # 無いため、その場合は旧方式の枠103として描く
        cap = float(_board_number(seg.get("cap", 103), "segment cap"))
        if cap <= 0 or cap > 200:
            raise ValueError("segment cap must be in (0, 200]")
        if points > cap + 0.01:
            raise ValueError("segment points must not exceed cap")
        status = seg.get("status", "posted")
        if status not in SEGMENT_STATUSES:
            raise ValueError("segment status is invalid")
        rate = seg.get("rate")
        if rate is not None:
            rate = float(_board_number(rate, "segment rate"))
        segments.append({
            "difficulty": difficulty,
            "points": points,
            "cap": cap,
            "status": status,
            "rate": rate,
        })
    return segments


def _validate_board_payload(payload):
    mode = payload.get("mode", "board")
    if mode not in ("board", "my-rank"):
        raise ValueError("mode must be board or my-rank")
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
            rank = row.get("rank")
            if rank is not None:
                rank = int(_board_number(rank, "rank", 1))
            size = row.get("size", "large")
            if size not in ("large", "small"):
                raise ValueError("row size must be large or small")
            normalized_rows.append({
                "rank": rank,
                "name": _board_text(row.get("name"), "name", 100) or "参加者",
                "points": float(_board_number(row.get("points"), "points")),
                "ap_count": int(_board_number(row.get("ap_count", 0), "ap_count")),
                "fc_count": int(_board_number(row.get("fc_count", 0), "fc_count")),
                "breakdown": _board_text(row.get("breakdown"), "breakdown", 120),
                "size": size,
                "segments": _validate_segments(row.get("segments")),
            })
        jacket = song.get("jacket")
        if jacket is not None and not isinstance(jacket, str):
            raise ValueError("jacket must be a string or null")
        phase = song.get("phase", "active")
        if phase not in ("active", "final"):
            raise ValueError("phase must be active or final")
        kind = song.get("kind", "new")
        if kind not in ("new", "revival"):
            raise ValueError("kind must be new or revival")
        missing = song.get("missing", [])
        if not isinstance(missing, list) or any(
                m not in DIFFICULTY_COLORS for m in missing):
            raise ValueError("missing must be a list of difficulties")
        normalized.append({
            "title": _board_text(song.get("title"), "title") or "曲名不明",
            "deadline": _board_text(song.get("deadline"), "deadline", 80),
            "remaining": _board_text(song.get("remaining"), "remaining", 40),
            "phase": phase,
            "kind": kind,
            "participants": int(_board_number(
                song.get("participants", 0), "participants")),
            "all_ap_count": int(_board_number(
                song.get("all_ap_count", 0), "all_ap_count")),
            "max_points": float(_board_number(
                song.get("max_points", 0), "max_points")),
            "jacket": jacket,
            "omitted_rows": int(_board_number(
                song.get("omitted_rows", 0), "omitted_rows")),
            "missing": missing,
            "rows": normalized_rows,
        })
    event_name = _board_text(
        payload.get("event_name"), "event_name", 60) or EVENT_NAME_DEFAULT
    return mode, normalized, int(omitted), event_name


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


def _paste_jacket(img, bundle, x, y, size):
    """ジャケットを貼れたら True。資産が無ければ何も描かず False。

    プレースホルダ枠は出さない（資産同期が遅れた新曲で豆腐や
    空枠を見せないため）。呼び出し側は False のときタイトル等を
    左端へ寄せる。
    """
    jacket = _load_jacket(bundle, size)
    if jacket is None:
        return False
    img.paste(jacket, (x, y), jacket)
    return True


def _blend(color, base, ratio):
    return tuple(int(base[i] + (color[i] - base[i]) * ratio) for i in range(3))


def _segment_label(seg):
    """バー内表示。APのときだけ「AP」、それ以外は達成率を小数4桁で出す。"""
    short = DIFFICULTY_SHORT[seg["difficulty"]]
    if seg["status"] == "missing":
        return f"{short} —"
    if seg["status"] == "ap":
        return f"{short} AP"
    if seg["rate"] is not None:
        return f"{short} {seg['rate']:.4f}"
    return short


def _draw_stacked_bar(img, x, y, width, height, segments, max_points):
    """難易度別カラーの積み上げ横棒グラフ。

    セグメント幅は難易度ごとの枠（cap、譜面レベル^1.5÷4）に比例し、
    セグメント内の埋まり具合が帯の割合（AP100%・FC75〜95%・
    クリア15〜25%）を表す。全難易度APでバー全体が満タンになる。
    未投稿の枠は薄い色で空きとして残す。
    """
    if not segments or not max_points:
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([x, y, x + width, y + height],
                               height // 2, fill=TRACK)
        return
    total_cap = sum(seg["cap"] for seg in segments) or max_points
    bounds = []
    acc = 0.0
    for index, seg in enumerate(segments):
        sx = int(round(width * acc / total_cap))
        acc += seg["cap"]
        ex = width if index == len(segments) - 1 \
            else int(round(width * acc / total_cap))
        bounds.append((sx, ex))
    bar = Image.new("RGB", (width, height), TRACK)
    bd = ImageDraw.Draw(bar)
    for index, seg in enumerate(segments):
        color = DIFFICULTY_COLORS[seg["difficulty"]]
        sx, ex = bounds[index]
        # 枠全体を薄く塗り、獲得分だけ濃く満ちる
        bd.rectangle([sx, 0, ex, height], fill=_blend(color, TRACK, 0.28))
        filled = int(round((ex - sx) * min(seg["points"], seg["cap"])
                           / seg["cap"]))
        if filled > 0:
            bd.rectangle([sx, 0, sx + filled, height], fill=color)
        if index > 0:
            bd.line([(sx, 0), (sx, height)], fill=BG, width=2)
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, width, height], height // 2, fill=255)
    img.paste(bar, (x, y), mask)
    draw = ImageDraw.Draw(img)
    for index, seg in enumerate(segments):
        sx = x + bounds[index][0]
        ex = x + bounds[index][1]
        if ex - sx < 40:
            continue  # 枠が狭すぎる難易度（EASY等）はラベルを出さない
        label = _segment_label(seg)
        filled_ratio = min(seg["points"], seg["cap"]) / seg["cap"]
        color = BAR_TEXT_DARK if filled_ratio > 0.55 else TEXT
        if seg["status"] == "missing":
            color = MUTED
        _draw_text(draw, ((sx + ex) // 2, y + height // 2), label, 19,
                   color, bold=True, anchor="mm",
                   max_width=max(ex - sx - 8, 24), min_size=13)


REVIVAL_BADGE_FILL = (0xF2, 0x99, 0x4A)


def _pill_badge(draw, right, y, label, fill):
    font, stroke = _font(24, True)
    text_w = _text_width(draw, label, font, stroke)
    w = text_w + 36
    h = 40
    draw.rounded_rectangle([right - w, y, right, y + h], h // 2, fill=fill)
    _draw_with_font(draw, (right - w // 2, y + h // 2), label, font,
                    BAR_TEXT_DARK, anchor="mm")
    return w


def _board_badge(draw, right, y, phase, kind="new"):
    label = "開催中" if phase == "active" else "終了"
    fill = BOARD_ACCENT if phase == "active" else BOARD_FINAL_FRAME
    w = _pill_badge(draw, right, y, label, fill)
    if kind == "revival":
        # 「復刻」バッジを開催中バッジの左へ並べる
        w += 12 + _pill_badge(draw, right - w - 12, y, "復刻",
                              REVIVAL_BADGE_FILL)
    return w


def _board_large_row(img, draw, x, y, width, row, max_points):
    rank = row["rank"]
    rank_text = f"{rank}位" if rank is not None else "未参加"
    rank_color = GOLD if rank == 1 else TEXT
    _draw_text(draw, (x, y), rank_text, 32, rank_color, bold=True)
    name_x = x + 96
    detail = f"{row['points']:.2f}点  AP×{row['ap_count']} FC×{row['fc_count']}"
    font, stroke = _font(27, True)
    detail_w = _text_width(draw, detail, font, stroke)
    _draw_text(draw, (name_x, y + 2), row["name"], 29, TEXT, bold=True,
               max_width=width - (name_x - x) - detail_w - 24)
    _draw_text(draw, (x + width, y + 2), detail, 27,
               GOLD if rank == 1 else MUTED, bold=True, anchor="ra")
    _draw_stacked_bar(img, x, y + 46, width, 34, row["segments"], max_points)
    return ImageDraw.Draw(img)


def _board_small_row(draw, x, y, width, row):
    rank = row["rank"]
    _draw_text(draw, (x, y), f"{rank}位", 24,
               GOLD if rank == 1 else MUTED, bold=True)
    name_x = x + 96
    detail = f"{row['points']:.2f}点  AP×{row['ap_count']} FC×{row['fc_count']}"
    font, stroke = _font(23, True)
    detail_w = _text_width(draw, detail, font, stroke)
    _draw_text(draw, (name_x, y), row["name"], 24, MUTED, bold=True,
               max_width=width - (name_x - x) - detail_w - 24)
    _draw_text(draw, (x + width, y), detail, 23, MUTED,
               bold=True, anchor="ra")


def _board_block_height(song, mode):
    height = 132  # ジャケット＋曲名＋メタ情報
    if mode == "my-rank":
        return height + 96 + 40 + 24
    if not song["rows"]:
        return height + 52 + 24
    for row in song["rows"]:
        height += 98 if row["size"] == "large" else 42
    if song["omitted_rows"] > 0:
        height += 38
    return height + 24


def _draw_board_block(img, song, mode, y):
    x = LEFT
    width = RIGHT - LEFT
    height = _board_block_height(song, mode)
    draw = ImageDraw.Draw(img)
    active = song["phase"] == "active"
    draw.rounded_rectangle(
        [x, y, x + width, y + height], 20, fill=BG,
        outline=BOARD_ACCENT if active else BOARD_FINAL_FRAME,
        width=4 if active else 3)
    inner_x = x + 24
    inner_w = width - 48
    has_jacket = _paste_jacket(img, song["jacket"], inner_x, y + 20, 92)
    draw = ImageDraw.Draw(img)
    badge_w = _board_badge(draw, x + width - 24, y + 20, song["phase"], song.get("kind", "new"))
    # ジャケットが表示できないときは枠を出さず、タイトル・メタ情報を
    # 左端から配置する
    text_x = inner_x + 116 if has_jacket else inner_x
    _draw_text(draw, (text_x, y + 22), song["title"], 34, TEXT, bold=True,
               max_width=x + width - 24 - badge_w - 16 - text_x)
    meta = []
    if song["deadline"]:
        meta.append(f"期限 {song['deadline']}")
    if song["remaining"] and song["phase"] == "active":
        meta.append(song["remaining"])
    meta.append(f"参加者 {song['participants']}人")
    meta.append(f"全AP {song['all_ap_count']}人")
    if song["max_points"]:
        meta.append(f"{song['max_points']:.1f}点満点")
    _draw_text(draw, (text_x, y + 70), "　".join(meta), 24, MUTED,
               max_width=x + width - 24 - text_x)
    row_y = y + 132
    if mode == "my-rank":
        row = song["rows"][0] if song["rows"] else {
            "rank": None, "name": "あなた", "points": 0,
            "ap_count": 0, "fc_count": 0, "segments": [],
        }
        draw = _board_large_row(
            img, draw, inner_x, row_y, inner_w, row, song["max_points"])
        if song["missing"]:
            missing_text = "未投稿: " + ", ".join(song["missing"])
        elif row["rank"] is not None:
            missing_text = "全難易度投稿済み"
        else:
            missing_text = "まだ参加していないよ。リザルトを投稿しよう！"
        _draw_text(draw, (inner_x, row_y + 98), missing_text, 23, MUTED,
                   max_width=inner_w)
        return y + height
    if not song["rows"]:
        _draw_text(draw, (inner_x, row_y + 6),
                   "まだエントリーがないよ。最初の投稿を待ってるね。",
                   27, TEXT, bold=True, max_width=inner_w)
        return y + height
    for row in song["rows"]:
        if row["size"] == "large":
            draw = _board_large_row(
                img, draw, inner_x, row_y, inner_w, row, song["max_points"])
            row_y += 98
        else:
            _board_small_row(draw, inner_x, row_y + 4, inner_w, row)
            row_y += 42
    if song["omitted_rows"] > 0:
        _draw_text(
            draw, (inner_x, row_y + 4),
            f"ほか{song['omitted_rows']}人",
            22, MUTED, max_width=inner_w)
    return y + height


def _render_ranking_board(payload):
    mode, songs, omitted, event_name = _validate_board_payload(payload)
    if not songs:
        img, draw = _base(340, event_name, panel=False)
        _draw_text(draw, (LEFT, 140), "開催中はないよ。",
                   34, TEXT, bold=True)
        _draw_text(draw, (LEFT, 204),
                   "新曲が追加されたら、このチャンネルへリザルトを投稿しよう！",
                   27, MUTED, max_width=RIGHT - LEFT)
        _draw_text(draw, (LEFT, 252),
                   "ソロ・メドレー内のソロ・対戦リザルトが対象だよ。",
                   25, PHRASE, max_width=RIGHT - LEFT)
        return img

    if mode == "my-rank":
        title = "あなたの順位"
    elif all(song["phase"] == "final" for song in songs):
        title = f"{event_name} 最終結果"
    else:
        title = event_name
    header_h = 104
    blocks_h = sum(_board_block_height(song, mode) + 20 for song in songs)
    footer_h = 44 if omitted else 24
    height = header_h + blocks_h + footer_h
    # ボードは外側背景を均一にし、明るいパネルは置かない
    # （曲ブロックの外枠だけで区切る）。
    img, draw = _base(height, title, panel=False)
    y = header_h
    for song in songs:
        y = _draw_board_block(img, song, mode, y) + 20
    if omitted:
        draw = ImageDraw.Draw(img)
        _draw_text(draw, (LEFT, height - 40), f"ほか{omitted}曲開催中",
                   23, MUTED)
    return img


# ---- イベント仕様リザルトカード -------------------------------------------
#
# 開催中ランキング対象のリザルト（single / medley）に event が付いた
# ときだけ、本体パネルの下にイベント名＋開催中バッジの行と順位帯
# （現在順位・点数・AP/FC数・積み上げバー・未投稿難易度）を足し、
# 全体を外枠で囲む。event が無いカードは従来通りの描画になる。

MAX_EVENT_SONGS = 8


def _validate_event_payload(raw):
    """event payload を検証して正規化する。無効なら ValueError。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("event must be an object")
    songs = raw.get("songs")
    if not isinstance(songs, list) or not songs:
        raise ValueError("event songs must be a non-empty list")
    if len(songs) > MAX_EVENT_SONGS:
        raise ValueError(f"event songs must be at most {MAX_EVENT_SONGS}")
    normalized = []
    for song in songs:
        if not isinstance(song, dict):
            raise ValueError("each event song must be an object")
        rank = song.get("rank")
        if rank is not None:
            rank = int(_board_number(rank, "event rank", 1))
        missing = song.get("missing", [])
        if not isinstance(missing, list) or any(
                m not in DIFFICULTY_COLORS for m in missing):
            raise ValueError("event missing must be a list of difficulties")
        improved = song.get("improved", [])
        if not isinstance(improved, list) or any(
                m not in DIFFICULTY_COLORS for m in improved):
            raise ValueError("event improved must be a list of difficulties")
        kind = song.get("kind", "new")
        if kind not in ("new", "revival"):
            raise ValueError("event kind must be new or revival")
        normalized.append({
            "title": _board_text(song.get("title"), "event title")
                     or "曲名不明",
            "kind": kind,
            "deadline": _board_text(song.get("deadline"), "event deadline", 80),
            "remaining": _board_text(song.get("remaining"), "event remaining", 40),
            "rank": rank,
            "points": float(_board_number(song.get("points"), "event points")),
            "ap_count": int(_board_number(
                song.get("ap_count", 0), "event ap_count")),
            "fc_count": int(_board_number(
                song.get("fc_count", 0), "event fc_count")),
            "max_points": float(_board_number(
                song.get("max_points", 0), "event max_points")),
            "segments": _validate_segments(song.get("segments")),
            "missing": missing,
            "improved": improved,
            "provisional": bool(song.get("provisional")),
        })
    name = _board_text(raw.get("name"), "event name", 60) \
        or EVENT_NAME_DEFAULT
    return {"name": name, "songs": normalized}


def _event_band_height(song):
    return 152


def _draw_event_band(img, song, y):
    """順位帯1曲分。y から _event_band_height 分を描く。"""
    draw = ImageDraw.Draw(img)
    x = LEFT
    width = RIGHT - LEFT
    rank_text = f"現在{song['rank']}位" if song["rank"] is not None else "集計中"
    detail = (f"{song['points']:.2f}点  "
              f"AP×{song['ap_count']} FC×{song['fc_count']}")
    if song["provisional"]:
        detail += "（暫定）"
    font, stroke = _font(27, True)
    detail_w = _text_width(draw, detail, font, stroke)
    heading = f"「{song['title']}」 {rank_text}"
    if song["improved"]:
        heading += "　自己ベスト更新！"
    _draw_text(draw, (x, y), heading, 29, TEXT, bold=True,
               max_width=width - detail_w - 24)
    _draw_text(draw, (x + width, y + 2), detail, 27,
               GOLD if song["rank"] == 1 else MUTED, bold=True, anchor="ra")
    _draw_stacked_bar(img, x, y + 46, width, 34,
                      song["segments"], song["max_points"])
    draw = ImageDraw.Draw(img)
    if song["missing"]:
        note = "未投稿: " + ", ".join(song["missing"])
    elif song["segments"] and all(
            seg["status"] == "ap" for seg in song["segments"]):
        note = "全難易度AP達成！"
    else:
        note = "全難易度投稿済み"
    meta = []
    if song["deadline"]:
        meta.append(f"期限 {song['deadline']}")
    if song["remaining"]:
        meta.append(song["remaining"])
    _draw_text(draw, (x, y + 92), note, 23, MUTED, max_width=width // 2)
    if meta:
        _draw_text(draw, (x + width, y + 92), "　".join(meta), 23, PHRASE,
                   anchor="ra", max_width=width // 2)


def _apply_event_decoration(img, event):
    """通常カード画像へイベント仕様の装飾を足して返す。

    構成は上から「スコア・達成率パネル」→「イベント名＋開催中
    バッジの行」→「順位帯」の順。外側の背景は均一な BG にし、
    イベント名の行と順位帯は明るいパネルなしで直接置く（イベント名の
    下に区切り線は引かない）。比較的明るい CARD パネルは
    「スコア・達成率」の本体部分だけにするため、通常カード画像からは
    本体パネルの範囲（_base が描く [24, 24, WIDTH-24, height-24]）
    だけを切り取って最上部へ貼る。
    """
    body = img.crop((24, 24, WIDTH - 24, img.height - 24))
    top = 24  # 本体パネルの上余白
    event_gap = 24  # 本体パネルとイベント名の行の間隔
    event_h = 64  # イベント名＋バッジの行の高さ
    bands_h = sum(_event_band_height(song) for song in event["songs"]) \
        + 16 * (len(event["songs"]) - 1)
    height = top + body.height + event_gap + event_h + bands_h + 24
    out = Image.new("RGB", (WIDTH, height), BG)
    out.paste(body, (24, top))
    draw = ImageDraw.Draw(out)
    # イベント名の行: 左にイベント名、右に開催中バッジ。区切り線なし。
    event_y = top + body.height + event_gap
    _draw_text(draw, (LEFT, event_y), event["name"], 32, TEXT, bold=True,
               max_width=RIGHT - LEFT - 300)
    _board_badge(
        draw, RIGHT, event_y, "active",
        "revival" if any(s.get("kind") == "revival"
                         for s in event["songs"]) else "new")
    y = event_y + event_h
    for index, song in enumerate(event["songs"]):
        if index > 0:
            draw = ImageDraw.Draw(out)
            draw.line([(LEFT, y - 8), (RIGHT, y - 8)],
                      fill=TRACK, width=2)
        _draw_event_band(out, song, y)
        y += _event_band_height(song) + 16
    draw = ImageDraw.Draw(out)
    draw.rounded_rectangle(
        [12, 12, WIDTH - 12, height - 12], 28,
        outline=BOARD_ACCENT, width=4)
    return out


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
    # イベント仕様装飾は single / medley のみ。team に付いていても
    # 対象外として従来通り描く（投稿者の行を特定できないため）。
    event = None
    if card_type in ("single", "medley"):
        event = _validate_event_payload(payload.get("event"))
    if card_type == "single":
        if len(players) != 1:
            raise ValueError("single card needs exactly one player")
        img = _render_single(players[0], rate_mode)
    elif card_type == "team":
        img = _render_team(players, rate_mode)
    else:
        img = _render_medley(players, rate_mode)
    if event:
        img = _apply_event_decoration(img, event)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()

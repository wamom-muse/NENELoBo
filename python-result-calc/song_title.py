"""曲名の読みデータ読み込みと OCR テキストからの曲名照合。"""
import json
import logging
import re
import unicodedata

from rapidfuzz.distance import Levenshtein

from trace_logic import MAX_TITLE_CANDIDATES, select_title_candidate


_PRONUNCIATION_DATA = None
_TITLES = None


def load_pronunciation_data():
    """song-pronu が生成した song_pronunciation.json を読み込む（キャッシュ付き）。

    各曲に、その曲だけに現れる読みの断片（search_phrases）が入っている。
    """
    global _PRONUNCIATION_DATA
    if _PRONUNCIATION_DATA is not None:
        return _PRONUNCIATION_DATA
    data = []
    try:
        with open("/app/assets/song_pronunciation.json", encoding="utf-8") as f:
            data = json.load(f)
        logging.info(f"曲読みデータを読み込んだ: {len(data)} 件")
    except Exception as e:
        logging.warning(f"曲読みデータの読み込みに失敗: {e}")
    _PRONUNCIATION_DATA = data
    return _PRONUNCIATION_DATA


def load_titles():
    global _TITLES
    if _TITLES is not None:
        return _TITLES
    titles = []
    try:
        with open("/app/assets/musics.json", encoding="utf-8") as f:
            titles = [song["title"] for song in json.load(f) if song.get("title")]
    except Exception as e:
        logging.warning(f"曲名一覧の読み込みに失敗: {e}")
    _TITLES = titles
    return _TITLES


def katakana_to_hiragana(text: str) -> str:
    """カタカナをひらがなに正規化する（song-pronu と同じ変換）。"""
    if not text:
        return ""
    text = unicodedata.normalize("NFC", text)
    katakana = "アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヰヱヲンガギグゲゴザジズゼゾダヂヅデドバビブベボパピプペポァィゥェォッャュョヮヴヵヶー"
    hiragana = "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわゐゑをんがぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽぁぃぅぇぉっゃゅょゎゔゕゖー"
    return text.translate(str.maketrans(katakana, hiragana))


def normalize_for_phrase_match(text: str) -> str:
    """フレーズ照合用に、かなへ寄せて空白・記号を落とす。"""
    text = katakana_to_hiragana(text or "")
    return re.sub(r"[\s　・:：/／\-—_.,、。!！?？'\"“”‘’()（）\[\]【】]", "", text)


def analyze_song_title(target, fragments):
    """曲名候補を列挙し、従来優先順位で採用結果を返す。

    戻り値: {
      selected, reason, target,
      candidates: [{title, method, distance?, phrase_length?, phrase?}],
      candidate_total, truncated
    }
    候補はトレース／キャッシュ再評価用。選別自体は trace_logic の
    select_title_candidate に寄せ、閾値変更を再現できるようにする。
    """
    candidates = []
    full_candidates = []

    # Levenshtein 候補（選別は全件、トレースには上位だけ残す）
    lev_candidates = []
    if target:
        for title in load_titles():
            lev_candidates.append({
                "title": title,
                "method": "levenshtein",
                "distance": Levenshtein.distance(target, title),
            })
        lev_candidates.sort(key=lambda c: (c["distance"], c["title"]))
    full_candidates.extend(lev_candidates)
    candidates.extend(lev_candidates[:MAX_TITLE_CANDIDATES])
    candidate_total = len(lev_candidates)
    truncated = len(lev_candidates) > MAX_TITLE_CANDIDATES

    haystack = normalize_for_phrase_match("".join(fragments or []))
    if haystack:
        pron_data = load_pronunciation_data()
        # ユニークフレーズ／2文字フレーズは曲ごとに最長一致だけ残す。
        phrase_best = {}
        two_char_best = {}
        reading_best = {}
        for song in pron_data:
            title = song.get("title")
            if not title:
                continue
            for phrase in song.get("search_phrases") or []:
                normalized = normalize_for_phrase_match(phrase)
                if len(normalized) >= 3 and normalized in haystack:
                    current = phrase_best.get(title)
                    if current is None or len(normalized) > current[0]:
                        phrase_best[title] = (len(normalized), phrase)
                elif len(normalized) == 2 and normalized in haystack:
                    two_char_best.setdefault(title, phrase)
            reading = normalize_for_phrase_match(
                song.get("songPronunciation") or "")
            if len(reading) >= 3 and reading in haystack:
                if len(reading) > reading_best.get(title, 0):
                    reading_best[title] = len(reading)
        phrase_candidates = [{
            "title": title,
            "method": "unique_phrase",
            "phrase_length": length,
            "phrase": phrase,
        } for title, (length, phrase) in phrase_best.items()]
        phrase_candidates.extend({
            "title": title,
            "method": "two_char_phrase",
            "phrase_length": 2,
            "phrase": phrase,
        } for title, phrase in two_char_best.items())
        phrase_candidates.sort(key=lambda c: (
            -c["phrase_length"], c["title"]))
        full_candidates.extend(phrase_candidates)
        candidates.extend(phrase_candidates[:MAX_TITLE_CANDIDATES])
        candidate_total += len(phrase_candidates)
        truncated = truncated or len(phrase_candidates) > MAX_TITLE_CANDIDATES

        reading_candidates = [{
            "title": title,
            "method": "reading",
            "phrase_length": length,
        } for title, length in reading_best.items()]
        reading_candidates.sort(key=lambda c: (
            -c["phrase_length"], c["title"]))
        full_candidates.extend(reading_candidates)
        candidates.extend(reading_candidates[:MAX_TITLE_CANDIDATES])
        candidate_total += len(reading_candidates)
        truncated = truncated or len(reading_candidates) > MAX_TITLE_CANDIDATES

    selected, reason = select_title_candidate(full_candidates)
    if selected:
        logging.info(f"曲名: {selected} ({reason})")
    elif lev_candidates:
        best = lev_candidates[0]
        logging.info(
            f"曲名: 判定できず (最良候補: {best['title']} / "
            f"距離: {best['distance']})")
    return {
        "selected": selected,
        "reason": reason,
        "target": target,
        "candidates": candidates,
        "candidate_total": candidate_total,
        "truncated": truncated,
    }


def match_song_title(target, fragments):
    """曲名判定。Levenshtein 近接 → ユニークフレーズ → 読み全文 →
    2文字フレーズ → Levenshtein（閾値付き）の順に試す。

    target: 曲名らしい OCR テキスト（Levenshtein 用）
    fragments: 曲情報ブロックから読めたテキスト断片すべて（フレーズ照合用）
    どれでも確定できなければ None（不明）を返す。
    """
    return analyze_song_title(target, fragments)["selected"]

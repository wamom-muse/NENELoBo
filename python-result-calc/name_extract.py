"""マルチリザルトのプレイヤー名切り抜きと名前OCR。

名前は行特定の補助情報。記号名（A(*≧ω≦) 等）はOCRで崩れやすいため、
切り抜き画像（PNG base64）も一緒に返し、表示側で目視確認できるようにする。
OCRは呼び出し側が渡すローカルReaderのみを使う（外部送信しない）。
"""
import base64
import logging
import re

import cv2

from trace_logic import timing_ocr_call


def name_crop_rect(perfect_pos, miss_pos, image_size=(1800, 1080)):
    """名前切り抜き矩形 (x1, y1, x2, y2) を返す。

    1800x1080 正規化画像で実測（5人マルチ、iPad 2388x1668 実例2件）:
    名前 y≈465-495、難易度バッジ y≈512-548、スコア下端 y≈448。
    PERFECT テキスト上端は tesseract の bbox 次第で y≈575-588 と
    揺れるため、帯は PERFECT 上端から画像高さ比例のオフセット
    （-0.115H 〜 -0.072H）で決める。以前の base_length
    （PERFECT上端〜MISS下端）比例は、bbox がテキスト実寸になると
    base が約260→約224に縮んで帯全体が下へずれ、名前上部が切れて
    バッジが入っていた（ペンタトニック実例）。
    x はカード幅（画像幅の約0.172倍）を PERFECT ラベル左端基準で取る。
    """
    x_perfect, y_perfect = perfect_pos[0], perfect_pos[1]
    base_length = (miss_pos[1] + miss_pos[3]) - y_perfect
    if base_length <= 0:
        return None
    width, height = image_size
    x1 = max(0, x_perfect - int(width * 0.012))
    x2 = x1 + int(width * 0.172)
    y1 = max(0, y_perfect - int(height * 0.115))
    y2 = max(y1 + 1, y_perfect - int(height * 0.072))
    return x1, y1, x2, y2


# 名前として採用しない読み取り結果（背景の透け文字やバッジの誤読）
_NAME_OCR_REJECTS = {
    "FULLCOMBO", "FULL", "COMBO", "ALLPERFECT",
    "EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND",
    "PERFECT", "GREAT", "GOOD", "BAD", "MISS",
}


def clean_player_name(text):
    """名前OCRの生テキストを表示用に整える。採用できなければ None。

    記号名は崩れやすいので、ここでは無理に直さず読めたまま返す
    （切り抜き画像の目視確認と併用する前提）。
    """
    if not text:
        return None
    name = re.sub(r"\s+", " ", str(text)).strip()
    if not name or len(name) > 30:
        return None
    if re.sub(r"[^A-Za-z]", "", name).upper() in _NAME_OCR_REJECTS:
        return None
    return name


def extract_player_name(img, perfect_pos, miss_pos, reader):
    """名前切り抜きと名前OCR。戻り値: (name or None, crop_png_base64 or None)。

    reader は EasyOCR Reader か、それを返す callable。
    失敗しても例外を投げず None を返す（判定認識を壊さないため）。
    """
    rect = name_crop_rect(
        perfect_pos, miss_pos,
        image_size=(img.shape[1], img.shape[0]))
    if rect is None:
        return None, None
    x1, y1, x2, y2 = rect
    crop = img[y1:y2, x1:x2]
    if crop.size == 0:
        return None, None
    crop_b64 = None
    try:
        ok, buf = cv2.imencode(".png", crop)
        if ok:
            crop_b64 = base64.b64encode(buf.tobytes()).decode("utf-8")
    except Exception as e:
        logging.warning(f"名前切り抜きのエンコードに失敗: {e}")
    name = None
    try:
        active_reader = reader() if callable(reader) else reader
        # 実測（5人マルチ）: そのまま読むと背景の透け文字で末尾にゴミが付き、
        # 二値化すると通常名は綺麗に読めるが切断（薄表示）名が消える。
        # 両候補を平均信頼度で選ぶと5件とも最良の読みが残った。
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        _, thresholded = cv2.threshold(gray, 170, 255, cv2.THRESH_BINARY)
        best_text, best_confidence = None, 0.0
        for candidate in (crop, thresholded):
            # 小さい文字なので2倍に拡大してから読む
            enlarged = cv2.resize(
                candidate, None, fx=2, fy=2,
                interpolation=cv2.INTER_CUBIC)
            try:
                with timing_ocr_call(
                        "jp_en", "player_name", shape=enlarged.shape):
                    results = active_reader.readtext(enlarged)
            except Exception as e:
                logging.warning(f"名前OCRに失敗: {e}")
                continue
            if not results:
                continue
            # 左から右の順に連結する（記号名が複数断片に割れることがある）
            results.sort(key=lambda r: min(p[0] for p in r[0]))
            confidence = sum(conf for _, _, conf in results) / len(results)
            if confidence > best_confidence:
                best_text = "".join(text for _, text, _ in results)
                best_confidence = confidence
        # 記号だけの名前は信頼度がほぼ0になる。ゴミ表示より名前なしがよい
        if best_confidence >= 0.05:
            name = clean_player_name(best_text)
    except Exception as e:
        logging.warning(f"名前OCRに失敗: {e}")
    return name, crop_b64

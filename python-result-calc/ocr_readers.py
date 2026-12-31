"""EasyOCR Reader の生成と共有。

en Reader は import 時に1回だけ生成する（従来 result_calc.py の
モジュール読み込み時に生成していたのと同じタイミング）。
ja/en Reader は初回だけ遅延生成する。
"""
import threading
import time

import easyocr


for _ in range(3):
    try:
        reader = easyocr.Reader(["en"], gpu=False)
        break
    except Exception as e:
        print("Retrying due to:", e)
        time.sleep(5)
else:
    raise RuntimeError("EasyOCR initialization failed after multiple attempts")

def get_easyocr_reader():
    # 起動時に生成した共有 Reader（en）を返す。
    # リクエスト毎に Reader を生成するとモデルの読み込みが毎回走って
    # 遅くなるため、生成は起動時の1回だけにする。
    return reader


_reader_jp_en = None
_reader_jp_en_lock = threading.Lock()


def get_jp_en_reader():
    # ja/en Reader の共有インスタンスを返す（初回だけ遅延生成）。
    global _reader_jp_en
    if _reader_jp_en is None:
        with _reader_jp_en_lock:
            if _reader_jp_en is None:
                _reader_jp_en = easyocr.Reader(["ja", "en"], gpu=False)
    return _reader_jp_en

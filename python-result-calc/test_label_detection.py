"""ラベル検出（extract_perfect_miss_positions）の単体テスト。

result_calc は import 時に EasyOCR 初期化と Flask アプリ生成を行うため、
重い依存を stub に差し替えてから import する。tesseract の応答は
キューで差し替え、OCR 呼び出し回数と黒塗り経路を確認する。
import 後は stub と読み込んだモジュールを sys.modules から外し、
他のテストモジュールの import に影響させない。
"""

import sys
import types
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))


def _install_stubs():
    saved = {}
    stubs = {}

    cv2 = types.ModuleType("cv2")
    cv2.rectangles = []

    def rectangle(img, pt1, pt2, color, thickness):
        cv2.rectangles.append((pt1, pt2, color, thickness))

    cv2.rectangle = rectangle
    stubs["cv2"] = cv2

    easyocr = types.ModuleType("easyocr")
    easyocr.Reader = lambda *args, **kwargs: object()
    stubs["easyocr"] = easyocr

    pytesseract = types.ModuleType("pytesseract")
    pytesseract.Output = types.SimpleNamespace(DICT="dict")
    pytesseract.queue = []
    pytesseract.calls = 0

    def image_to_data(img, output_type=None):
        pytesseract.calls += 1
        return pytesseract.queue.pop(0)

    pytesseract.image_to_data = image_to_data
    stubs["pytesseract"] = pytesseract

    flask = types.ModuleType("flask")

    class FakeFlask:
        def __init__(self, name):
            self.config = {}

        def errorhandler(self, code):
            return lambda func: func

        def route(self, *args, **kwargs):
            return lambda func: func

    flask.Flask = FakeFlask
    flask.jsonify = lambda *args, **kwargs: {}
    flask.request = None
    flask.send_file = None
    stubs["flask"] = flask

    rapidfuzz = types.ModuleType("rapidfuzz")
    distance = types.ModuleType("rapidfuzz.distance")
    distance.Levenshtein = object
    rapidfuzz.distance = distance
    stubs["rapidfuzz"] = rapidfuzz
    stubs["rapidfuzz.distance"] = distance

    for name, module in stubs.items():
        saved[name] = sys.modules.get(name)
        sys.modules[name] = module
    return saved, stubs


_saved_modules, _stubs = _install_stubs()
try:
    import ocr_counts
    import result_calc
    import trace_logic
finally:
    # stub と、stub 前提で読み込まれた自前モジュールを外す。
    # result_calc / trace_logic 本体は参照を保持するので使える。
    for name in (
            "result_calc", "trace_logic", "count_correction",
            "difficulty_resolve", "api_guard", "jacket_crop",
            "name_extract", "title_fallback", "priority_queue",
            "ocr_speedup", "versus_check"):
        sys.modules.pop(name, None)
    for name, original in _saved_modules.items():
        if original is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = original


def ocr_details(words):
    return {
        "text": [word for word, _x, _y in words],
        "left": [x for _word, x, _y in words],
        "top": [y for _word, _x, y in words],
        "width": [100] * len(words),
        "height": [30] * len(words),
    }


class DetectPositionsTest(unittest.TestCase):
    def setUp(self):
        _stubs["pytesseract"].queue = []
        _stubs["pytesseract"].calls = 0
        _stubs["cv2"].rectangles = []
        # グレースケール画像は簡易前処理を飛ばしてそのまま検出へ入る
        self.image = np.zeros((1080, 1920), dtype=np.uint8)

    def test_no_banner_uses_single_ocr(self):
        _stubs["pytesseract"].queue = [ocr_details([
            ("PERFECT", 118, 582), ("MISS", 118, 786),
            ("FULL", 800, 100), ("COMBO", 920, 100),
        ])]
        perfects, misses = result_calc.extract_perfect_miss_positions(
            self.image)
        self.assertEqual(_stubs["pytesseract"].calls, 1)
        self.assertEqual(_stubs["cv2"].rectangles, [])
        self.assertEqual(perfects, [(118, 582, 100, 30)])
        self.assertEqual(misses, [(118, 786, 100, 30)])

    def test_banner_blacks_out_and_runs_second_ocr(self):
        _stubs["pytesseract"].queue = [
            ocr_details([
                ("ALL", 800, 100), ("PERFECT", 920, 100),
                ("PERFECT", 118, 582), ("MISS", 118, 786),
            ]),
            # 黒塗り後の2回目: バナーは消え、ラベルだけ残る
            ocr_details([
                ("PERFECT", 118, 582), ("MISS", 118, 786),
            ]),
        ]
        perfects, misses = result_calc.extract_perfect_miss_positions(
            self.image)
        self.assertEqual(_stubs["pytesseract"].calls, 2)
        self.assertEqual(
            _stubs["cv2"].rectangles,
            [((800, 100), (1000, 130), (0, 0, 0), -1)])
        # ALL PERFECT の PERFECT はラベルに数えない
        self.assertEqual(perfects, [(118, 582, 100, 30)])
        self.assertEqual(misses, [(118, 786, 100, 30)])

    def test_retry_attempts_recorded_in_trace(self):
        original = ocr_counts.preprocess_image_for_ocr
        ocr_counts.preprocess_image_for_ocr = (
            lambda image, *args, **kwargs: image)
        try:
            # 再試行はラベル帯（y=410〜993）で走るため、帯内座標で返す。
            # 元座標へ戻って (118, 582) / (118, 786) になること。
            _stubs["pytesseract"].queue = [
                ocr_details([]),          # 初期検出: 位置なし
                ocr_details([]),          # 帯再試行 index 0: 位置なし
                ocr_details([             # 帯再試行 index 1: 成功
                    ("PERFECT", 118, 172), ("MISS", 118, 376)]),
            ]
            collector = trace_logic.TraceCollector(
                image_sha256="c" * 64, width=1920, height=1080,
                assets_dir="/nonexistent-assets")
            with trace_logic.timing_collector_context(collector):
                perfects, misses = (
                    result_calc.extract_perfect_miss_positions(
                        self.image))
        finally:
            ocr_counts.preprocess_image_for_ocr = original
        self.assertEqual(perfects, [(118, 582, 100, 30)])
        self.assertEqual(misses, [(118, 786, 100, 30)])
        record = collector.finalize(
            [{"player": 1}], screen_type="single")
        attempts = record["performance"]["label_retry_attempts"]
        self.assertEqual(
            [(a["index"], a["perfect_count"], a["miss_count"])
             for a in attempts],
            [(0, 0, 0), (1, 1, 1)])
        self.assertEqual([a["scope"] for a in attempts], ["band", "band"])
        self.assertIsNotNone(attempts[0]["call_id"])
        self.assertEqual(attempts[0]["call_id"], attempts[1]["call_id"])

    def test_retry_band_limited_to_first_3_params(self):
        original = ocr_counts.preprocess_image_for_ocr
        ocr_counts.preprocess_image_for_ocr = (
            lambda image, *args, **kwargs: image)
        try:
            _stubs["pytesseract"].queue = [
                ocr_details([]),          # 初期検出: 位置なし
                ocr_details([]),          # 帯 index 0
                ocr_details([]),          # 帯 index 1
                ocr_details([]),          # 帯 index 2（帯はここまで）
                ocr_details([             # 全画面 index 0: 成功
                    ("PERFECT", 118, 582), ("MISS", 118, 786)]),
            ]
            collector = trace_logic.TraceCollector(
                image_sha256="d" * 64, width=1920, height=1080,
                assets_dir="/nonexistent-assets")
            with trace_logic.timing_collector_context(collector):
                perfects, misses = (
                    result_calc.extract_perfect_miss_positions(
                        self.image))
        finally:
            ocr_counts.preprocess_image_for_ocr = original
        self.assertEqual(perfects, [(118, 582, 100, 30)])
        self.assertEqual(misses, [(118, 786, 100, 30)])
        record = collector.finalize(
            [{"player": 1}], screen_type="single")
        attempts = record["performance"]["label_retry_attempts"]
        self.assertEqual(
            [(a["scope"], a["index"]) for a in attempts],
            [("band", 0), ("band", 1), ("band", 2), ("full", 0)])

    def test_retry_full_limited_to_first_5_params(self):
        original = ocr_counts.preprocess_image_for_ocr
        ocr_counts.preprocess_image_for_ocr = (
            lambda image, *args, **kwargs: image)
        try:
            # 初期検出＋帯3種＋全画面5種が全て空振りしたら打ち切る
            _stubs["pytesseract"].queue = [ocr_details([])] * 9
            collector = trace_logic.TraceCollector(
                image_sha256="e" * 64, width=1920, height=1080,
                assets_dir="/nonexistent-assets")
            with trace_logic.timing_collector_context(collector):
                perfects, misses = (
                    result_calc.extract_perfect_miss_positions(
                        self.image))
        finally:
            ocr_counts.preprocess_image_for_ocr = original
        self.assertEqual((perfects, misses), ([], []))
        self.assertEqual(_stubs["pytesseract"].calls, 9)
        record = collector.finalize(
            [{"player": 1}], screen_type="single")
        attempts = record["performance"]["label_retry_attempts"]
        self.assertEqual(
            [(a["scope"], a["index"]) for a in attempts],
            [("band", 0), ("band", 1), ("band", 2),
             ("full", 0), ("full", 1), ("full", 2),
             ("full", 3), ("full", 4)])


class ExtractAllLabelPositionsTest(unittest.TestCase):
    """黒塗りループの打ち切り（同一画像の再検出省略）を確認する。"""

    def setUp(self):
        self.image = np.zeros((1080, 1920), dtype=np.uint8)
        self.original = ocr_counts.extract_perfect_miss_positions
        self.calls = 0

    def tearDown(self):
        ocr_counts.extract_perfect_miss_positions = self.original

    def _stub_extract(self, results):
        queue = list(results)

        def fake_extract(image):
            self.calls += 1
            return queue.pop(0)

        ocr_counts.extract_perfect_miss_positions = fake_extract

    def test_both_empty_stops_after_first_call(self):
        # 両方空なら黒塗り対象が無く画像不変。再検出は同一結果のため
        # 1回で打ち切る（従来は最大5回、前処理再試行込みで繰り返した）。
        self._stub_extract([([], [])])
        perfects, misses = result_calc.extract_all_label_positions(
            self.image)
        self.assertEqual(self.calls, 1)
        self.assertEqual(perfects, [])
        self.assertEqual(misses, [])

    def test_partial_then_empty_keeps_found_and_stops(self):
        self._stub_extract([
            ([(118, 582, 100, 30)], []),
            ([], []),
        ])
        perfects, misses = result_calc.extract_all_label_positions(
            self.image)
        self.assertEqual(self.calls, 2)
        self.assertEqual(perfects, [(118, 582, 100, 30)])
        self.assertEqual(misses, [])

    def test_partial_then_both_collects_all(self):
        self._stub_extract([
            ([(118, 582, 100, 30)], []),
            ([(400, 582, 100, 30)], [(118, 786, 100, 30)]),
        ])
        perfects, misses = result_calc.extract_all_label_positions(
            self.image)
        self.assertEqual(self.calls, 2)
        self.assertEqual(
            perfects, [(118, 582, 100, 30), (400, 582, 100, 30)])
        self.assertEqual(misses, [(118, 786, 100, 30)])

    def test_both_found_first_call_stops(self):
        self._stub_extract([
            ([(118, 582, 100, 30)], [(118, 786, 100, 30)]),
        ])
        perfects, misses = result_calc.extract_all_label_positions(
            self.image)
        self.assertEqual(self.calls, 1)
        self.assertEqual(perfects, [(118, 582, 100, 30)])
        self.assertEqual(misses, [(118, 786, 100, 30)])


if __name__ == "__main__":
    unittest.main()

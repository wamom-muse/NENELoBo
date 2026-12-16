"""SEKAI rec 記録API（ingest）クライアント。

公式クライアント（iOSショートカット / Androidアプリ）が送っている形式を
実測で確認したうえで、確定済みリザルトから full_text を合成して送る。

- POST https://sekai-rec.shf.blue/api/ingest/ocr-text
- ヘッダー X-Ingest-Token: ユーザーごとの連携トークン
- full_text は OCR 生テキスト。判定部分はラベル5行（PERFECT〜MISS）の後に
  数値5行（4桁ゼロ埋め）が並ぶ列読み順。判定ラベル前に余分な数値
  （スコア・コンボ・チャレンジP等）が混ざるとパーサの数値割り当てが
  崩壊して 422 judgments_invalid になる実例があるため、合成テキストは
  曲名・難易度・楽曲Lv行＋ラベル5行＋数値5行の最小形にする。
- レスポンス: 成功時 error は文字列 "false"、saved は自己ベスト更新で
  保存されたか（false でも正常）。失敗時 error はエラーコード文字列。
  parsed.judgments には PERFECT を含む全判定が入る。
"""
import json
import os
import urllib.error
import urllib.request

API_URL = os.environ.get(
    "SEKAI_REC_API_URL", "https://sekai-rec.shf.blue/api/ingest/ocr-text"
)

JUDGEMENT_KEYS = ["perfect", "great", "good", "bad", "miss"]
JUDGEMENT_LABELS = ["PERFECT", "GREAT", "GOOD", "BAD", "MISS"]
DIFFICULTIES = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND"]


def build_full_text(song_title, difficulty, level, counts):
    """確定値から公式クライアントの OCR テキスト並びを模した full_text を作る。

    level が不明な場合は楽曲Lv行自体を省く（余分な数値を入れないため）。
    APPEND だけゲーム内表記に合わせて APD 接頭辞を付ける。
    """
    title = str(song_title or "").strip()
    diff = str(difficulty or "").strip().upper()
    if not title:
        raise ValueError("曲名が空です")
    if diff not in DIFFICULTIES:
        raise ValueError(f"難易度が不正です: {difficulty!r}")
    values = []
    for key in JUDGEMENT_KEYS:
        v = counts.get(key)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError(f"{key} が不正です: {v!r}")
        values.append(v)
    lines = [title, diff]
    if level is not None and str(level).strip() != "":
        lv = str(level).strip().rstrip("+")
        if lv.isdigit():
            prefix = "APD" if diff == "APPEND" else ""
            lines.append(f"楽曲LV.{prefix}{lv}")
    lines.extend(JUDGEMENT_LABELS)
    lines.extend(f"{v:04d}" for v in values)
    return "\n".join(lines)


class SekaiRecResult:
    """ingest レスポンスの解釈結果。"""

    def __init__(self, http_status, body):
        self.http_status = http_status
        self.body = body if isinstance(body, dict) else {}
        self.raw_body = body
        error = self.body.get("error")
        # 成功時は文字列 "false"（bool の False も来うる前提で両対応）
        self.ok = http_status is not None and 200 <= http_status < 300 and (
            error is False or error == "false" or error is None
        )
        self.error_code = None if self.ok else (
            str(error) if error not in (None, False, "false") else f"http_{http_status}"
        )
        self.saved = bool(self.body.get("saved")) if self.ok else False
        parsed = self.body.get("parsed")
        self.parsed = parsed if isinstance(parsed, dict) else {}

    def verify_against(self, song_title, difficulty, counts):
        """parsed が送信値と一致するか照合し、不一致の説明リストを返す。"""
        problems = []
        if not self.parsed:
            return ["parsed が返ってきていません"]
        if str(self.parsed.get("songTitle") or "") != str(song_title):
            problems.append(
                f"曲名不一致: 送信={song_title} / parsed={self.parsed.get('songTitle')}"
            )
        if str(self.parsed.get("difficulty") or "").upper() != str(difficulty).upper():
            problems.append(
                f"難易度不一致: 送信={difficulty} / parsed={self.parsed.get('difficulty')}"
            )
        judgments = self.parsed.get("judgments") or {}
        for key in JUDGEMENT_KEYS:
            got = judgments.get(key.upper())
            if got != counts.get(key):
                problems.append(f"{key.upper()}不一致: 送信={counts.get(key)} / parsed={got}")
        return problems


def post_result(token, full_text, taken_at_iso, *, url=None, opener=None, timeout=15):
    """SEKAI rec へ1件送信し SekaiRecResult を返す。ネットワーク失敗も結果に含める。"""
    payload = json.dumps(
        {"full_text": full_text, "taken_at": taken_at_iso}, ensure_ascii=False
    ).encode("utf-8")
    req = urllib.request.Request(
        url or API_URL,
        data=payload,
        headers={
            "Content-Type": "application/json; charset=UTF-8",
            "X-Ingest-Token": token,
            "User-Agent": "NENELoBo-dashboard (https://github.com/wamom-question/NENELoBo)",
        },
        method="POST",
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return SekaiRecResult(resp.status, _parse_json(raw))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        return SekaiRecResult(e.code, _parse_json(raw))
    except Exception as e:  # ネットワーク失敗等
        return SekaiRecResult(None, {"error": "network_error", "message": str(e)[:200]})


def _parse_json(raw):
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {"error": "invalid_response", "raw": raw[:200]}

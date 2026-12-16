"""ラベルの確定・修正を Discord の認識結果メッセージへ反映する。

bot が .ocr.json に記録した discord 情報（channel_id / message_id / format /
original_message_id）を使い、メッセージ本文をラベルの内容で編集する。
ラベルを消した場合は元の表示に戻す。対象は次の形式:
- "single-card": 1人リザルトの画像カード。ラベル内容でカードを再生成し、
  添付差し替え（multipart PATCH）で編集する。最大100%/101%切替ボタンも付け直す
- "single-embed": 1人リザルトの Embed メッセージ（元に戻す先は元の予測表示）
- "single": 旧テキスト形式の1人リザルト。同期時に Embed 形式へ移行する
- "failed": OCR 失敗メッセージ。ラベルが付けば画像カード化し、
  ラベルを消せば bot が記録した失敗文に戻す

あわせて、元の投稿（original_message_id）に付いた bot のリアクションも
同期する。スコアは本文ではなく数字絵文字リアクションで表示されているため、
本文だけ直してもスコア表示が古いままになる。ラベル確定時はエラー絵文字や
旧スコア絵文字を外して修正後スコアの絵文字を付け直し、ラベル削除時は
元の予測スコア（failed 形式ならエラー絵文字）に戻す。
original_message_id が無い過去分はリアクション同期をスキップする。

DISCORD_TOKEN が無い環境では何もしない（skipped）。

難易度はプレイヤーごと（新ラベル形式 players[].difficulty）。レベルは
保存しないため、カード payload に song_level は含めない（描画側が
曲名×難易度からマスターデータで引く）。Embed の難易度表示もレベル無し
（bot 側にマスターが無いため）。旧形式ラベル（トップ difficulty/level）・
旧 card-state（song_level 入り）も読める。

マルチ（team）・メドレーの統合メッセージは同期対象外（現行範囲）。
bot は team-card 等の format も .ocr.json に記録するが、ラベル修正を
そのメッセージへ反映する経路は現行に無いため、ここでも扱わない。
"""
import json
import os
from datetime import datetime, timedelta, timezone
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import label_format

API_BASE = os.environ.get("DISCORD_API_BASE", "https://discord.com/api/v10")
TOKEN = os.environ.get("DISCORD_TOKEN", "")

# カード描画エンドポイント。RESULT_CALC_URL（.../ocr）からも導出できる
RENDER_CARD_URL = os.environ.get("RENDER_CARD_URL") or re.sub(
    r"/ocr/?$",
    "/render-card",
    os.environ.get("RESULT_CALC_URL", "http://python-result-calc:53744/ocr"),
)
# bot / bot-mini と共有するカード状態（payload）の保存先
CARD_STATE_DIR = os.environ.get("CARD_STATE_DIR", "/app/data/card-states")

# bot/ocr.js が付けている絵文字（数字絵文字は EMOJI_<digit>_<pos> 環境変数）
OCR_SCORE_EMOJI = "ocr_score:1389569033874968576"
OCR_ERROR_EMOJI = "ocr_error_api:1389800393332101311"

# 連続するリアクション PUT/DELETE の間隔（bot 側は 500ms 間隔で付けている）
REACTION_INTERVAL_SEC = 0.35


def _v(x):
    # bot（JS）の表示に合わせ、None は "null" と描く
    return "null" if x is None else str(x)


def render_single(counts, song_title, difficulty):
    """旧テキスト形式（bot の旧 sendSinglePlayerResponse）で描く。

    現在の同期は render_single_embed を使うため、これは旧形式の記録用に残す。
    """
    return "\n".join(
        [
            "認識結果",
            f"-# {_v(counts.get('perfect'))} - {_v(counts.get('great'))} - "
            f"{_v(counts.get('good'))} - {_v(counts.get('bad'))} - {_v(counts.get('miss'))}",
            f"-# 「 {_v(song_title)} 」  {_v(difficulty)}  ",
        ]
    )


# Embed の下（本文）に付ける計算式の注記。bot/result-embed.js と共通
RESULT_FORMULA_CONTENT = (
    "-# スコア: PERFECT 3 / GREAT 2 / GOOD 1 / BAD・MISS 0点 ・ "
    "達成率: PERFECT 1.0 / GREAT 0.8 / GOOD 0.5 / BAD 0.2 / MISS 0 の割合（全部PERFECTで最大値）"
)

_JUDGEMENTS = [
    ("perfect", "PERFECT", 3, 1.0),
    ("great", "GREAT", 2, 0.8),
    ("good", "GOOD", 1, 0.5),
    ("bad", "BAD", 0, 0.2),
    ("miss", "MISS", 0, 0.0),
]

_DIFFICULTY_COLORS = {
    "EASY": 0x57C785,
    "NORMAL": 0x4AA3DF,
    "HARD": 0xF2994A,
    "EXPERT": 0xEB5757,
    "MASTER": 0x9B51E0,
    "APPEND": 0xF27BB5,
}
_DEFAULT_COLOR = 0x6ECBE8


def _count(counts, key):
    try:
        v = int(counts.get(key))
    except (TypeError, ValueError):
        return 0
    return v if v > 0 else 0


def _escape_markdown(text):
    return re.sub(r"([\\`*_~|])", r"\\\1", str(text))


def _proportion_bar(value, total):
    # bot/result-embed.js の proportionBar と同じ（JS の Math.round に合わせる）
    if total <= 0 or value <= 0:
        return "░" * 10
    filled = min(10, max(1, int(value / total * 10 + 0.5)))
    return "█" * filled + "░" * (10 - filled)


def render_single_embed(counts, song_title, difficulty):
    """bot の buildSingleResultEmbed と同じ書式の Embed dict を返す。

    難易度表示にレベルは付けない（レベルは保存せず、bot 側にも
    マスターデータが無いため）。
    """
    values = {key: _count(counts, key) for key, _, _, _ in _JUDGEMENTS}
    total = sum(values.values())
    score = sum(values[key] * points for key, _, points, _ in _JUDGEMENTS)
    max_score = total * 3
    rate = (
        sum(values[key] * weight for key, _, _, weight in _JUDGEMENTS) / total * 100
        if total > 0
        else 0.0
    )
    title = _escape_markdown(song_title) if song_title else "曲名不明"
    diff = str(difficulty).upper() if difficulty else None
    if not diff:
        description = f"**{title}** ・ 難易度不明"
    else:
        description = f"**{title}** ・ {diff}"

    fields = []
    for key, label, _, _ in _JUDGEMENTS:
        pct = values[key] / total * 100 if total > 0 else 0.0
        fields.append(
            {
                "name": label,
                "value": f"**{values[key]:,}**（{pct:.1f}%）\n"
                f"{_proportion_bar(values[key], total)}",
                "inline": True,
            }
        )
    fields.append({"name": "NOTES", "value": f"**{total:,}**", "inline": True})
    score_pct = score / max_score * 100 if max_score > 0 else 0.0
    fields.append(
        {
            "name": "SCORE",
            "value": f"**{score:,}** / {max_score:,}\n{score_pct:.2f}%",
            "inline": True,
        }
    )
    fields.append(
        {"name": "RATE", "value": f"**{rate:.2f}%**\n最大 100%", "inline": True}
    )
    fields.append({"name": "\u200b", "value": "\u200b", "inline": True})
    return {
        "title": "スコア・達成率",
        "description": description,
        "color": _DIFFICULTY_COLORS.get(diff, _DEFAULT_COLOR),
        "fields": fields,
    }


def _api_request(method, path, body=None, raw_data=None, content_type=None,
                 token=None):
    """Discord API を叩き、(HTTPステータス, JSON or テキスト) を返す。

    ネットワークエラー等では (None, 理由) を返す。429 のときは
    retry_after だけ待って1回だけ再試行する。
    """
    for attempt in range(2):
        req = urllib.request.Request(
            f"{API_BASE}{path}",
            data=raw_data
            if raw_data is not None
            else (json.dumps(body).encode("utf-8") if body is not None else None),
            headers={
                "Authorization": f"Bot {token or TOKEN}",
                "Content-Type": content_type or "application/json",
                # User-Agent が無い（urllib のデフォルト）だと discord.com の
                # Cloudflare に 403 (error code 1010) で弾かれるため、明示する
                "User-Agent": "DiscordBot (https://github.com/wamom-question/NENELoBo, 1.0)",
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    return resp.status, json.loads(raw) if raw else None
                except ValueError:
                    return resp.status, raw
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            if e.code == 429 and attempt == 0:
                try:
                    wait = float(json.loads(raw).get("retry_after", 1))
                except (ValueError, AttributeError):
                    wait = 1
                time.sleep(min(wait, 5))
                continue
            return e.code, raw[:200]
        except Exception as e:
            return None, str(e)[:200]


def edit_message(channel_id, message_id, content, embeds=None,
                 components=None, attachments=None):
    """成功で (True, 'ok')、それ以外は (False, 理由) を返す。

    embeds / components / attachments を渡すと差し替える（[] で消す）。
    """
    if not TOKEN:
        return False, "skipped"
    body = {"content": content}
    if embeds is not None:
        body["embeds"] = embeds
    if components is not None:
        body["components"] = components
    if attachments is not None:
        body["attachments"] = attachments
    status, resp = _api_request(
        "PATCH",
        f"/channels/{channel_id}/messages/{message_id}",
        body,
    )
    if status == 200:
        return True, "ok"
    return False, f"HTTP {status}: {resp}" if status else str(resp)



def result_components(rate_mode, state=None):
    """リザルトメッセージのボタン行（bot/result-card.js の resultComponents と同じ）。

    最大100%/101%切替ボタンに加え、カード状態に sekai_send_button が
    あれば「プロセカレートへ送信」ボタンも付け直す（sekai_sent なら
    「送信済み」で無効化）。ラベル修正のカード再生成でボタンが
    消えないようにするため。
    """
    next_mode = "100" if rate_mode == "101" else "101"
    components = [
        {
            "type": 2,
            "style": 2,
            "label": f"最大{next_mode}%で見る",
            "custom_id": f"result-card-rate:{next_mode}",
        }
    ]
    state = state or {}
    if state.get("sekai_send_button"):
        sent = bool(state.get("sekai_sent"))
        button = {
            "type": 2,
            "style": 2 if sent else 1,
            "label": "送信済み" if sent else "プロセカレートへ送信",
            "custom_id": "sekai-send",
        }
        if sent:
            button["disabled"] = True
        components.append(button)
    return [{"type": 1, "components": components}]


def rate_toggle_components(rate_mode):
    """最大100%/101%切替ボタンの components（後方互換用）。"""
    return result_components(rate_mode)


def card_payload(counts, song_title, difficulty, rate_mode="100"):
    # song_level は含めない（描画側が曲名×難易度からマスターで引く）
    player = {
        "song_title": song_title,
        "song_difficulty": difficulty,
    }
    for key, _label, _points, _weight in _JUDGEMENTS:
        player[key] = _count(counts, key)
    score = score_from_counts(player)
    if score is not None:
        player["score"] = score
    return {"type": "single", "rate_mode": rate_mode, "players": [player]}


def load_card_state(message_id):
    try:
        with open(os.path.join(CARD_STATE_DIR, f"{message_id}.json"),
                  encoding="utf-8") as fh:
            state = json.load(fh)
        return state if isinstance(state, dict) else None
    except Exception:
        return None


# bot がカード状態に記録する付帯情報（投稿者帰属・送信ボタン状態）。
# カード再生成時の再保存でも消えないよう引き継ぐ
CARD_STATE_META_FIELDS = (
    "author_id",
    "posted_at",
    "original_message_id",
    "guild_id",
    "image_names",
    "sekai_send_button",
    "sekai_sent",
)


def save_card_state(message_id, payload, channel_id=None):
    """カード状態を保存する。

    channel_id / created_at は掃除スクリプト（cleanup_cards.py）が
    ボタン除去と経過日数判定に使うため、既存の値があれば引き継ぐ。
    投稿者帰属・送信ボタン状態の付帯情報も同様に引き継ぐ。
    """
    try:
        existing = load_card_state(message_id) or {}
        # 旧 payload が渡されても song_level は保存しない
        state = label_format.strip_song_level(dict(payload))
        channel = channel_id or existing.get("channel_id") \
            or state.get("channel_id")
        if channel:
            state["channel_id"] = str(channel)
        for field in CARD_STATE_META_FIELDS:
            value = state.get(field)
            if value is None:
                value = existing.get(field)
            if value is not None:
                state[field] = value
        state["created_at"] = existing.get("created_at") \
            or state.get("created_at") or datetime.now(
                timezone(timedelta(hours=9))).isoformat(timespec="seconds")
        os.makedirs(CARD_STATE_DIR, exist_ok=True)
        with open(os.path.join(CARD_STATE_DIR, f"{message_id}.json"),
                  "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


def render_card_png(payload):
    """result-calc の /render-card で PNG を生成する。失敗時は None。

    旧カード状態由来の payload でも song_level を送らないよう除去する。
    """
    payload = label_format.strip_song_level(payload)
    req = urllib.request.Request(
        RENDER_CARD_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                return None
            return resp.read()
    except Exception:
        return None


def edit_message_card(channel_id, message_id, png, rate_mode, content="",
                      components=None, token=None):
    """添付画像を新しいカード PNG に差し替える（multipart PATCH）。

    attachments に新ファイルだけを指定することで旧添付が置き換わる。
    components を渡すとそれで差し替える（[] でボタン除去。掃除用）。
    成功で (True, 'ok')、それ以外は (False, 理由)。
    token を渡すとその bot 名義で編集する（bot-mini 投稿の差し替え用）。
    """
    if not (token or TOKEN):
        return False, "skipped"
    payload = {
        "content": content,
        "embeds": [],
        "attachments": [{"id": 0, "filename": "result-card.png"}],
        "components": rate_toggle_components(rate_mode)
        if components is None else components,
    }
    boundary = f"----nenelobo-{uuid.uuid4().hex}"
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="payload_json"\r\n',
        b"Content-Type: application/json\r\n\r\n",
        json.dumps(payload).encode("utf-8"),
        f"\r\n--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="files[0]"; '
        b'filename="result-card.png"\r\n',
        b"Content-Type: image/png\r\n\r\n",
        png,
        f"\r\n--{boundary}--\r\n".encode(),
    ])
    status, resp = _api_request(
        "PATCH",
        f"/channels/{channel_id}/messages/{message_id}",
        raw_data=body,
        content_type=f"multipart/form-data; boundary={boundary}",
        token=token,
    )
    if status == 200:
        return True, "ok"
    return False, f"HTTP {status}: {resp}" if status else str(resp)


def sync_card_message(discord_info, counts, song_title, difficulty):
    """カードを再生成して差し替える。rate_mode は状態ファイルから維持する。"""
    message_id = discord_info.get("message_id")
    state = load_card_state(message_id) or {}
    rate_mode = state.get("rate_mode") if state.get("rate_mode") in ("100", "101") else "100"
    payload = card_payload(counts, song_title, difficulty, rate_mode)
    png = render_card_png(payload)
    if not png:
        return False, "card render failed"
    ok, status = edit_message_card(
        discord_info.get("channel_id"), message_id, png, rate_mode,
        components=result_components(rate_mode, state),
    )
    if ok:
        save_card_state(message_id, payload,
                        channel_id=discord_info.get("channel_id"))
    return ok, status


def get_message_content(channel_id, message_id, token=None):
    """メッセージ本文を取得する。(成功か, 理由, 本文) を返す。

    掃除スクリプトが、本文（メドレーのメンション等）を保ったまま
    カードを差し替えたり、メッセージ削除済み（404）を判定したりする用。
    """
    if not (token or TOKEN):
        return False, "skipped", ""
    status, resp = _api_request(
        "GET", f"/channels/{channel_id}/messages/{message_id}", token=token)
    if status == 200 and isinstance(resp, dict):
        return True, "ok", resp.get("content") or ""
    return False, (f"HTTP {status}: {resp}" if status else str(resp)), ""


def remove_message_components(channel_id, message_id):
    """ボタンを除去する（本文・添付には触らない）。

    成功で (True, 'ok')、それ以外は (False, 理由)。
    """
    if not TOKEN:
        return False, "skipped"
    status, resp = _api_request(
        "PATCH",
        f"/channels/{channel_id}/messages/{message_id}",
        {"components": []},
    )
    if status == 200:
        return True, "ok"
    return False, f"HTTP {status}: {resp}" if status else str(resp)

def parse_emoji(value):
    """絵文字指定を REST API の "name:id" 形式に正規化する。

    EMOJI_* 環境変数の値は bot が message.react にそのまま渡している形式で、
    "<:name:id>" / "<a:name:id>" / "name:id" / "id" のどれでもあり得る。
    id だけの場合は名前が分からないが、Discord は id で識別するので
    名前部分は "_" でよい。解釈できなければ None。
    """
    if not value:
        return None
    s = str(value).strip()
    m = re.fullmatch(r"<a?:([A-Za-z0-9_]+):(\d+)>", s)
    if m:
        return f"{m.group(1)}:{m.group(2)}"
    m = re.fullmatch(r"([A-Za-z0-9_]+):(\d+)", s)
    if m:
        return s
    if re.fullmatch(r"\d+", s):
        return f"_:{s}"
    return None


def score_from_counts(counts):
    """判定カウントからスコアを再計算する（python-result-calc と同じ式）。"""
    try:
        return (
            3 * int(counts["perfect"])
            + 2 * int(counts["great"])
            + int(counts["good"])
        )
    except (KeyError, TypeError, ValueError):
        return None


def score_emojis(score):
    """スコア表示用リアクション（ocr_score＋数字絵文字）の並びを返す。"""
    emojis = [OCR_SCORE_EMOJI]
    for pos, digit in enumerate(str(score), start=1):
        emoji = parse_emoji(os.environ.get(f"EMOJI_{digit}_{pos}"))
        if emoji:
            emojis.append(emoji)
    return emojis


def _known_emoji_ids():
    """bot が元の投稿に付け得る絵文字の id 集合（削除対象の判定用）。"""
    ids = {OCR_SCORE_EMOJI.rsplit(":", 1)[1], OCR_ERROR_EMOJI.rsplit(":", 1)[1]}
    for key, value in os.environ.items():
        if re.fullmatch(r"EMOJI_\d+_\d+", key):
            emoji = parse_emoji(value)
            if emoji:
                ids.add(emoji.rsplit(":", 1)[1])
    return ids


def desired_reactions(prediction, label, discord_info):
    """同期後に元の投稿へ付いているべき bot リアクションの並びを返す。

    決められない場合（スコアが計算できない等）は None を返し、
    リアクションには触らない。
    """
    if label is not None:
        rows = label.get("players") or []
        if not rows:
            return None
        score = score_from_counts(rows[0])
        return score_emojis(score) if score is not None else None
    if discord_info.get("format") == "failed":
        return [OCR_ERROR_EMOJI]
    rows = prediction.get("results") or []
    if not rows:
        return None
    score = rows[0].get("score")
    if not isinstance(score, int):
        score = score_from_counts(rows[0])
    return score_emojis(score) if score is not None else None


def sync_reactions(channel_id, message_id, desired):
    """元の投稿の bot リアクションを desired の並びに合わせる。

    現在付いている bot のリアクションのうち、bot が付け得る絵文字
    （ocr_score / ocr_error_api / 数字絵文字）だけを外してから付け直す。
    ユーザーが付けたリアクションや無関係な絵文字には触らない。
    成功で (True, 'ok')、それ以外は (False, 理由)。
    """
    if not TOKEN:
        return False, "skipped"
    status, resp = _api_request(
        "GET", f"/channels/{channel_id}/messages/{message_id}"
    )
    if status != 200 or not isinstance(resp, dict):
        return False, f"HTTP {status}: {resp}" if status else str(resp)

    known_ids = _known_emoji_ids()
    current = []
    for reaction in resp.get("reactions") or []:
        emoji = reaction.get("emoji") or {}
        if reaction.get("me") and str(emoji.get("id")) in known_ids:
            current.append(f"{emoji.get('name') or '_'}:{emoji.get('id')}")

    # 既に望む並び（絵文字 id の列）になっているなら何もしない
    if [e.rsplit(":", 1)[1] for e in current] == [
        e.rsplit(":", 1)[1] for e in desired
    ]:
        return True, "ok"

    calls = [("DELETE", emoji) for emoji in current]
    calls += [("PUT", emoji) for emoji in desired]
    for i, (method, emoji) in enumerate(calls):
        if i:
            time.sleep(REACTION_INTERVAL_SEC)
        encoded = urllib.parse.quote(emoji, safe="")
        status, resp = _api_request(
            method,
            f"/channels/{channel_id}/messages/{message_id}"
            f"/reactions/{encoded}/@me",
        )
        # DELETE は既に外れている場合も含め 204、PUT も 204 が正常
        if status not in (200, 204):
            return False, f"{method} {emoji}: HTTP {status}: {resp}"
    return True, "ok"


def sync_message(prediction, label):
    """label があればその内容で、無ければ元の予測の表示でメッセージを編集する。

    original_message_id があれば元の投稿のリアクションも同期する。
    リアクション同期の失敗で本文編集の成功を失敗扱いにはしない。
    戻り値: "ok" / "skipped" / "failed: ..."（リアクション側の結果は
    "; reactions ..." として付け足す場合がある）
    """
    if not isinstance(prediction, dict):
        return "skipped"
    d = prediction.get("discord")
    if not isinstance(d, dict) or d.get("format") not in (
        "single",
        "single-embed",
        "single-card",
        "failed",
    ):
        return "skipped"
    fmt = d.get("format")
    if label is not None:
        # 旧形式ラベルも読めるよう正規化する（複数人は判定合計から
        # 逆引き、できなければ null。level は捨てる）
        normalized = label_format.normalize_label(
            label, label_format.default_total_notes_map())
        rows = normalized.get("players") or []
        if not rows:
            return "skipped"
        row0 = rows[0]
        if fmt in ("single-card", "failed"):
            # 画像カードをラベル内容で再生成して差し替える
            # （failed 形式はこのとき初めてカード化される）
            ok, status = sync_card_message(
                d, row0, normalized.get("song_title"),
                row0.get("difficulty"),
            )
        else:
            ok, status = edit_message(
                d.get("channel_id"),
                d.get("message_id"),
                RESULT_FORMULA_CONTENT,
                [render_single_embed(
                    row0,
                    normalized.get("song_title"),
                    row0.get("difficulty"),
                )],
            )
    elif fmt == "failed":
        # ラベルを消したら、失敗メッセージの元の文面に戻す
        # （カード化されていた場合も含め、添付・Embed・ボタンを外す）
        ok, status = edit_message(
            d.get("channel_id"),
            d.get("message_id"),
            d.get("original_content") or "OCR処理に失敗しました。",
            embeds=[],
            components=[],
            attachments=[],
        )
    elif fmt == "single-card":
        rows = prediction.get("results") or []
        if not rows:
            return "skipped"
        r0 = rows[0]
        ok, status = sync_card_message(
            d, r0, r0.get("song_title"), r0.get("song_difficulty"),
        )
    else:
        rows = prediction.get("results") or []
        if not rows:
            return "skipped"
        r0 = rows[0]
        ok, status = edit_message(
            d.get("channel_id"),
            d.get("message_id"),
            RESULT_FORMULA_CONTENT,
            [render_single_embed(
                r0,
                r0.get("song_title"),
                r0.get("song_difficulty"),
            )],
        )
    result = "ok" if ok else f"failed: {status}"

    original_id = d.get("original_message_id")
    if original_id:
        desired = desired_reactions(prediction, label, d)
        if desired is not None:
            r_ok, r_status = sync_reactions(
                d.get("channel_id"), original_id, desired
            )
            if not r_ok:
                result += f"; reactions failed: {r_status}"
    return result

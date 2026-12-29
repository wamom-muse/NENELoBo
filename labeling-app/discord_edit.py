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
- "team-card" / "team-embed": マルチ。ラベルの全プレイヤー行で
  カード再生成／Embed 再生成して編集する。名前・名前切り抜き・切断
  フラグは予測／card-state から引き継ぐ
- "medley-card" / "medley-embed": メドレー（複数画像で1メッセージ）。
  編集した画像の曲だけを card-state（無ければ同メッセージの他画像の
  予測・ラベル）から組み立てた全体の中で差し替えて編集する

あわせて、元の投稿（original_message_id）に付いた bot のリアクションも
同期する。スコアは本文ではなく数字絵文字リアクションで表示されているため、
本文だけ直してもスコア表示が古いままになる。ラベル確定時はエラー絵文字や
旧スコア絵文字を外して修正後スコアの絵文字を付け直し、ラベル削除時は
元の予測スコア（failed 形式ならエラー絵文字）に戻す。
original_message_id が無い過去分はリアクション同期をスキップする。

DISCORD_TOKEN が無い環境では何もしない（skipped）。
bot-mini 投稿は MINI_DISCORD_TOKEN で編集する。記録に bot 種別が無い
過去分は、メッセージ投稿者botを特定してトークンを使い分ける
（特定できなければ両トークンを順に試す）。

難易度はプレイヤーごと（新ラベル形式 players[].difficulty）。レベルは
保存しないため、カード payload に song_level は含めない（描画側が
曲名×難易度からマスターデータで引く）。Embed の難易度表示もレベル無し
（bot 側にマスターが無いため）。旧形式ラベル（トップ difficulty/level）・
旧 card-state（song_level 入り）も読める。

Embed 形式はカード化せず Embed のまま編集する（既存表示形式の維持。
カード描画が落ちているときに Embed へフォールバックした経緯があるため、
編集のたびに表示形式が変わるのは避ける）。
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
MINI_TOKEN = os.environ.get("MINI_DISCORD_TOKEN", "")

# メドレー Embed（card-state が無い）の全体組み立て用に、同メッセージの
# 他画像の予測・ラベルを探す場所
LABELING_IMAGES_DIR = os.environ.get(
    "LABELING_IMAGES_DIR",
    os.path.join(
        os.environ.get("LABELING_DATA_DIR", "/app/data/labeling"), "images"),
)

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


_JUDGEMENT_SQUARES = ["🟦", "🟪", "🟩", "🟨", "⬜"]
_STACKED_LEGEND = " ".join(
    f"{square}{label}"
    for square, (_key, label, _points, _weight)
    in zip(_JUDGEMENT_SQUARES, _JUDGEMENTS)
)


def _stats(player):
    """bot/result-embed.js の resultStats と同じ集計。"""
    values = {key: _count(player, key) for key, _, _, _ in _JUDGEMENTS}
    total = sum(values.values())
    computed = sum(values[key] * points for key, _, points, _ in _JUDGEMENTS)
    raw_score = player.get("score") if isinstance(player, dict) else None
    try:
        score = int(raw_score) if raw_score is not None else computed
    except (TypeError, ValueError):
        score = computed
    rate = (
        sum(values[key] * weight for key, _, _, weight in _JUDGEMENTS)
        / total * 100 if total > 0 else 0.0
    )
    return values, total, score, rate


def _stacked_bar(values, total):
    """bot/result-embed.js の stackedBar（20マス・最大剰余法）と同じ。"""
    if total <= 0:
        return "⬜" * 20
    raw = [values[key] / total * 20 for key, _, _, _ in _JUDGEMENTS]
    cells = [int(v) for v in raw]
    rest = 20 - sum(cells)
    order = sorted(range(len(raw)), key=lambda i: -(raw[i] - cells[i]))
    for i in order:
        if rest <= 0:
            break
        cells[i] += 1
        rest -= 1
    return "".join(
        square * cells[i] for i, square in enumerate(_JUDGEMENT_SQUARES))


def _counts_line(values):
    return " - ".join(str(values[key]) for key, _, _, _ in _JUDGEMENTS)


def _player_difficulty(player):
    difficulty = player.get("song_difficulty") if isinstance(player, dict) else None
    return str(difficulty).upper() if difficulty else None


def render_team_embed(players):
    """bot の buildTeamResultEmbed と同じ書式の Embed dict を返す。"""
    entries = []
    for i, player in enumerate(players):
        values, total, score, rate = _stats(player)
        weight = (
            values["perfect"] * 1000 + values["great"] * 10
            + values["good"] * 5 - values["bad"] * 100
            - values["miss"] * 500
        )
        entries.append({
            "name": player.get("name") or f"Player_{i + 1}",
            "player": player, "values": values, "total": total,
            "score": score, "rate": rate, "weight": weight,
        })
    ranked = sorted(entries, key=lambda e: (-e["score"], -e["weight"]))
    fields = []
    current_rank = 1
    for i, entry in enumerate(ranked):
        tied = (
            i > 0 and entry["score"] == ranked[i - 1]["score"]
            and entry["weight"] == ranked[i - 1]["weight"]
        )
        if not tied:
            current_rank = i + 1
        difficulty = _player_difficulty(entry["player"])
        # 切断・逆引き不能（null）は難易度表示なし（bot と同じ）
        diff_text = (
            "" if entry["player"].get("disconnected") or not difficulty
            else f"{difficulty} ・ "
        )
        fields.append({
            "name": f"{current_rank}位 {entry['name']}"
                    + ("（同率）" if tied else ""),
            "value": f"{diff_text}**{entry['score']:,}** ・ "
                     f"RATE **{entry['rate']:.2f}%**\n"
                     f"{_counts_line(entry['values'])}\n"
                     f"{_stacked_bar(entry['values'], entry['total'])}",
            "inline": False,
        })
    titles = {player.get("song_title") or "" for player in players}
    title = (
        _escape_markdown(players[0].get("song_title"))
        if players and players[0].get("song_title") else "曲名不明"
    )
    first_diff = next(
        (_player_difficulty(p) for p in players if _player_difficulty(p)),
        None)
    return {
        "title": "スコア・達成率（チーム）",
        "description": f"**{title}**" if len(titles) == 1 else "複数曲",
        "color": _DIFFICULTY_COLORS.get(first_diff, _DEFAULT_COLOR),
        "fields": fields,
        "footer": {"text": _STACKED_LEGEND},
    }


def render_medley_embed(players):
    """bot の buildMedleyResultEmbed と同じ書式の Embed dict を返す。"""
    total_values = {key: 0 for key, _, _, _ in _JUDGEMENTS}
    for player in players:
        for key, _, _, _ in _JUDGEMENTS:
            total_values[key] += _count(player, key)
    _values, _total, total_score, total_rate = _stats(
        {**total_values, "score": None})
    fields = []
    for i, player in enumerate(players):
        values, total, score, rate = _stats(player)
        title = (
            _escape_markdown(player.get("song_title"))
            if player.get("song_title") else "曲名不明"
        )
        difficulty = _player_difficulty(player) or "難易度不明"
        fields.append({
            "name": f"{i + 1}曲目 {title}",
            "value": f"{difficulty} ・ **{score:,}** / {rate:.2f}%\n"
                     f"{_counts_line(values)}\n"
                     f"{_stacked_bar(values, total)}",
            "inline": False,
        })
    return {
        "title": f"{len(players)}曲メドレースコア",
        "description": f"合計 **{total_score:,}** ・ "
                       f"RATE **{total_rate:.2f}%**（総ノーツ加重）",
        "color": _DEFAULT_COLOR,
        "fields": fields,
        "footer": {"text": _STACKED_LEGEND},
        "timestamp": datetime.now(timezone.utc).isoformat()
        .replace("+00:00", "Z"),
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


def _tokens():
    """使える bot トークン（本体→mini、重複除去）。"""
    tokens = []
    for token in (TOKEN, MINI_TOKEN):
        if token and token not in tokens:
            tokens.append(token)
    return tokens


_bot_user_id_cache = {}


def _bot_user_id(token):
    """GET /users/@me で bot 自身のユーザーIDを返す。失敗時は None。"""
    if not token:
        return None
    if token not in _bot_user_id_cache:
        status, resp = _api_request("GET", "/users/@me", token=token)
        _bot_user_id_cache[token] = (
            str(resp["id"])
            if status == 200 and isinstance(resp, dict) and resp.get("id")
            else None
        )
    return _bot_user_id_cache[token]


def _resolve_tokens(discord_info):
    """編集に使うトークンの優先順を返す。

    記録に bot 種別（"main" / "mini"）があればそれを優先する。無い
    過去分はメッセージ投稿者botを特定して合わせる。特定できなければ
    本体→mini の順（他bot名義の編集は 403 になるだけで副作用は無い
    ので、呼び出し側が順に試す）。
    """
    tokens = _tokens()
    if len(tokens) <= 1:
        return tokens
    bot_kind = (discord_info or {}).get("bot")
    preferred = MINI_TOKEN if bot_kind == "mini" else TOKEN
    if bot_kind in ("main", "mini") and preferred in tokens:
        return [preferred] + [t for t in tokens if t != preferred]
    channel_id = (discord_info or {}).get("channel_id")
    message_id = (discord_info or {}).get("message_id")
    if channel_id and message_id:
        author_id = None
        for token in tokens:
            status, resp = _api_request(
                "GET", f"/channels/{channel_id}/messages/{message_id}",
                token=token)
            if status == 200 and isinstance(resp, dict):
                author_id = str((resp.get("author") or {}).get("id") or "")
                break
        if author_id:
            for token in tokens:
                if _bot_user_id(token) == author_id:
                    return [token] + [t for t in tokens if t != token]
    return tokens


def _candidate_tokens(token, tokens):
    if tokens:
        return list(tokens)
    if token:
        return [token]
    return _tokens()


def _edit_message(channel_id, message_id, content, embeds=None,
                  components=None, attachments=None, token=None,
                  tokens=None):
    """edit_message の内部版。(成功か, 理由, 使ったトークン) を返す。"""
    candidates = _candidate_tokens(token, tokens)
    if not candidates:
        return False, "skipped", None
    body = {"content": content}
    if embeds is not None:
        body["embeds"] = embeds
    if components is not None:
        body["components"] = components
    if attachments is not None:
        body["attachments"] = attachments
    last = (False, "skipped", None)
    for candidate in candidates:
        status, resp = _api_request(
            "PATCH",
            f"/channels/{channel_id}/messages/{message_id}",
            body,
            token=candidate,
        )
        if status == 200:
            return True, "ok", candidate
        last = (
            False,
            f"HTTP {status}: {resp}" if status else str(resp),
            candidate,
        )
        # 403 は他bot名義の投稿の可能性。次のトークンで試す
        if status != 403:
            break
    return last


def edit_message(channel_id, message_id, content, embeds=None,
                 components=None, attachments=None, token=None,
                 tokens=None):
    """成功で (True, 'ok')、それ以外は (False, 理由) を返す。

    embeds / components / attachments を渡すと差し替える（[] で消す）。
    渡さなければ既存の Embed・ボタン・添付はそのまま残る。
    token / tokens を渡さなければ本体→mini の順に試す。
    """
    ok, status, _used = _edit_message(
        channel_id, message_id, content, embeds=embeds,
        components=components, attachments=attachments,
        token=token, tokens=tokens)
    return ok, status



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
    "bot",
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
        headers={
            "Content-Type": "application/json",
            # OCR APIキー（設定時のみ。docs/api.md）
            **({"X-API-Key": os.environ["OCR_API_KEY"]}
               if os.environ.get("OCR_API_KEY") else {}),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                return None
            return resp.read()
    except Exception:
        return None


def _edit_message_card(channel_id, message_id, png, rate_mode, content="",
                       components=None, token=None, tokens=None):
    """edit_message_card の内部版。(成功か, 理由, 使ったトークン)。"""
    candidates = _candidate_tokens(token, tokens)
    if not candidates:
        return False, "skipped", None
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
    last = (False, "skipped", None)
    for candidate in candidates:
        status, resp = _api_request(
            "PATCH",
            f"/channels/{channel_id}/messages/{message_id}",
            raw_data=body,
            content_type=f"multipart/form-data; boundary={boundary}",
            token=candidate,
        )
        if status == 200:
            return True, "ok", candidate
        last = (
            False,
            f"HTTP {status}: {resp}" if status else str(resp),
            candidate,
        )
        if status != 403:
            break
    return last


def edit_message_card(channel_id, message_id, png, rate_mode, content="",
                      components=None, token=None, tokens=None):
    """添付画像を新しいカード PNG に差し替える（multipart PATCH）。

    attachments に新ファイルだけを指定することで旧添付が置き換わる。
    components を渡すとそれで差し替える（[] でボタン除去。掃除用）。
    成功で (True, 'ok')、それ以外は (False, 理由)。
    token を渡すとその bot 名義で編集する（bot-mini 投稿の差し替え用）。
    tokens を渡すと候補を順に試す（403 のときだけ次へ）。
    """
    ok, status, _used = _edit_message_card(
        channel_id, message_id, png, rate_mode, content=content,
        components=components, token=token, tokens=tokens)
    return ok, status


def _payload_player(row, song_title, difficulty, base=None, index=0,
                    card_type="single"):
    """カード payload の1行を組み立てる。

    名前・名前切り抜き・切断フラグは base（予測／card-state の同順位行）
    から引き継ぐ。判定が入っている行は切断扱いにしない。
    """
    base = base if isinstance(base, dict) else {}
    row = row if isinstance(row, dict) else {}
    player = {}
    name = row.get("name") or base.get("name")
    if card_type == "team" and not name:
        name = f"Player_{index + 1}"
    if name:
        player["name"] = name
    image = row.get("name_image_base64") or base.get("name_image_base64")
    if isinstance(image, str) and image:
        player["name_image_base64"] = image
    player["song_title"] = song_title
    player["song_difficulty"] = label_format.normalize_difficulty(difficulty)
    # 創作譜面フラグは編集で消さない。手動chart_type（row優先）と
    # 画像由来の確定フラグ（base優先）を引き継ぐ。
    chart_type = label_format.normalize_chart_type(
        row.get("chart_type") or base.get("chart_type"))
    if chart_type != "unknown":
        player["chart_type"] = chart_type
    reasons = row.get("chart_type_reasons") or base.get(
        "chart_type_reasons")
    if isinstance(reasons, list) and reasons:
        player["chart_type_reasons"] = [
            r for r in reasons if isinstance(r, str)]
    if row.get("custom_chart_confirmed") or base.get(
            "custom_chart_confirmed"):
        player["custom_chart_confirmed"] = True
        player["chart_type"] = (
            chart_type if chart_type != "unknown" else "custom")
    for key, _label, _points, _weight in _JUDGEMENTS:
        player[key] = _count(row, key)
    if (row.get("disconnected") or base.get("disconnected")) \
            and sum(player[key] for key, _, _, _ in _JUDGEMENTS) == 0:
        player["disconnected"] = True
        player["song_difficulty"] = None
    score = score_from_counts(player)
    if score is not None:
        player["score"] = score
    return player


def _prediction_players(prediction):
    """予測 results[]（エラー行を除く）を payload 行のリストにする。

    旧予測（難易度コピー・song_level 入り）は正規化してから使う。
    """
    normalized = label_format.normalize_prediction(
        prediction, label_format.default_total_notes_map())
    players = []
    for row in normalized.get("results") or []:
        if not isinstance(row, dict) or row.get("error"):
            continue
        players.append(_payload_player(
            row, row.get("song_title"), row.get("song_difficulty"),
            base=row, index=len(players), card_type="team"))
    return players


def _state_players(state):
    """card-state の players[] を payload 行のリストにする。"""
    normalized = label_format.normalize_card_state(
        state, label_format.default_total_notes_map())
    return [
        _payload_player(
            row, row.get("song_title"), row.get("song_difficulty"),
            base=row, index=i,
            card_type=normalized.get("type") or "team")
        for i, row in enumerate(normalized.get("players") or [])
        if isinstance(row, dict)
    ]


def _label_players(label, base_players, card_type):
    """ラベル行を payload 行にする（名前等は base の同順位から引き継ぐ）。"""
    normalized = label_format.normalize_label(
        label, label_format.default_total_notes_map())
    players = []
    for i, row in enumerate(normalized.get("players") or []):
        if not isinstance(row, dict):
            continue
        base = base_players[i] if i < len(base_players) else {}
        row = dict(row)
        if normalized.get("chart_type"):
            row.setdefault("chart_type", normalized["chart_type"])
        players.append(_payload_player(
            row, normalized.get("song_title"), row.get("difficulty"),
            base=base, index=len(players), card_type=card_type))
    return players


def _attachment_index_of(image_name):
    """保存画像の .ocr.json から元投稿内の添付順を読む。無ければ None。"""
    if not image_name:
        return None
    try:
        with open(os.path.join(
                LABELING_IMAGES_DIR, image_name + ".ocr.json"),
                encoding="utf-8") as fh:
            prediction = json.load(fh)
    except Exception:
        return None
    info = prediction.get("discord") or {} \
        if isinstance(prediction, dict) else {}
    index = info.get("attachment_index")
    return index if isinstance(index, int) else None


def _medley_siblings(message_id, formats=("medley-card", "medley-embed")):
    """同メッセージの画像（予測・ラベル）を添付順に集める。

    card-state が無い medley-embed / failed 全滅分の全体組み立て用。
    attachment_index が無い過去分は保存画像名順（タイムスタンプ付きで
    投稿順と概ね一致する）にフォールバックする。
    """
    siblings = []
    try:
        names = sorted(os.listdir(LABELING_IMAGES_DIR))
    except OSError:
        return siblings
    for name in names:
        if not name.endswith(".ocr.json"):
            continue
        image_name = name[: -len(".ocr.json")]
        try:
            with open(os.path.join(LABELING_IMAGES_DIR, name),
                      encoding="utf-8") as fh:
                prediction = json.load(fh)
        except Exception:
            continue
        if not isinstance(prediction, dict):
            continue
        info = prediction.get("discord") or {}
        if str(info.get("message_id")) != str(message_id) \
                or info.get("format") not in formats:
            continue
        label = None
        try:
            with open(os.path.join(LABELING_IMAGES_DIR,
                                   image_name + ".json"),
                      encoding="utf-8") as fh:
                loaded = json.load(fh)
            label = loaded if isinstance(loaded, dict) else None
        except Exception:
            pass
        siblings.append({
            "image_name": image_name,
            "prediction": prediction,
            "label": label,
        })
    siblings.sort(key=lambda s: (
        (s["prediction"].get("discord") or {}).get("attachment_index")
        if isinstance(
            (s["prediction"].get("discord") or {}).get("attachment_index"),
            int) else 10 ** 9,
        s["image_name"],
    ))
    return siblings


def _medley_players(discord_info, prediction, label, image_name):
    """メドレー全体の payload 行を組み立てる。

    戻り値: (players, エラー理由, image_names)。
    編集対象の曲だけ label（削除時は予測）で差し替え、他の曲は
    card-state の現在表示（他の曲のラベル修正を含む）を維持する。
    認識できず表示から除かれていた画像（medley_pending）が手入力
    された場合は、元の添付順の位置へ挿入して全体に組み込む。
    そのラベルを消した場合は全体から外す。
    card-state が無ければ同メッセージの他画像のラベル／予測から組む
    （未入力の pending 画像は含めない）。
    """
    message_id = discord_info.get("message_id")
    state = load_card_state(message_id) or {}
    state_players = _state_players(state) if state.get("players") else []
    image_names = list(state.get("image_names") or [])
    index = None
    if image_name and image_name in image_names:
        index = image_names.index(image_name)
    pending = bool(discord_info.get("medley_pending"))

    def replacement(base):
        if label is not None:
            rows = _label_players(label, [base], "medley")
            return rows[0] if rows else None
        rows = _prediction_players(prediction)
        if rows:
            row = rows[0]
            # 名前等は現在の表示から引き継ぐ（メドレーでは通常無い）
            for key in ("name", "name_image_base64"):
                if not row.get(key) and base.get(key):
                    row[key] = base[key]
            return row
        return None

    def insert_position(names):
        target = discord_info.get("attachment_index")
        if not isinstance(target, int):
            return len(names)
        for i, name in enumerate(names):
            other = _attachment_index_of(name)
            if isinstance(other, int) and other > target:
                return i
        return len(names)

    if state_players:
        players = list(state_players)
        if index is not None:
            row = replacement(players[index])
            if row is None:
                if label is None and pending:
                    # 手入力で組み込んだ曲のラベル削除 → 全体から外す
                    del players[index]
                    del image_names[index]
                    return players, None, image_names
                return None, "差し替える曲データがありません", image_names
            players[index] = row
            return players, None, image_names
        if pending and image_name:
            if label is None:
                # まだ組み込まれていない pending 画像のラベル削除。
                # 現在の全体表示はそのまま
                return players, None, image_names
            row = replacement({})
            if row is None:
                return None, "差し替える曲データがありません", image_names
            pos = insert_position(image_names)
            players.insert(pos, row)
            image_names.insert(pos, image_name)
            return players, None, image_names
        return None, (
            "メドレーの対象曲を特定できません"
            f"（image_name={image_name!r} が card-state の "
            "image_names にありません）"), image_names

    siblings = _medley_siblings(message_id)
    if not siblings:
        return None, (
            "メドレーの card-state も同メッセージの他画像も見つからず、"
            "全体を組み立てられません"), image_names
    players = []
    included_names = []
    replaced = False
    for sibling in siblings:
        info = sibling["prediction"].get("discord") or {}
        if image_name and sibling["image_name"] == image_name:
            row = replacement({})
            replaced = row is not None
            if row is None and label is None and pending:
                continue
        elif sibling["label"] is not None:
            rows = _label_players(sibling["label"], [], "medley")
            row = rows[0] if rows else None
        else:
            rows = _prediction_players(sibling["prediction"])
            row = rows[0] if rows else None
            if row is None and info.get("medley_pending"):
                continue  # 未入力の pending 画像は含めない
        if row is None:
            return None, (
                f"メドレーの曲データが読めません: {sibling['image_name']}"
            ), included_names
        players.append(row)
        included_names.append(sibling["image_name"])
    if image_name and not replaced:
        if label is not None and pending:
            row = replacement({})
            if row is not None:
                pos = insert_position(included_names)
                players.insert(pos, row)
                included_names.insert(pos, image_name)
                return players, None, included_names
        if label is None and pending:
            return players, None, included_names
        return None, (
            "メドレーの対象曲を特定できません"
            f"（image_name={image_name!r}）"), included_names
    return players, None, included_names


def _card_content(discord_info, card_type, player_count):
    """カードメッセージの本文（メドレーは投稿者メンション付き）。"""
    if card_type == "medley":
        author_id = discord_info.get("author_id")
        if author_id:
            return f"<@{author_id}> の {player_count}曲メドレースコア"
    return ""


def _sync_payload_card(discord_info, payload, tokens=None):
    """payload でカードを再生成して差し替える。(成功か, 理由, トークン)。

    rate_mode・送信ボタン状態・付帯情報は card-state から維持する。
    """
    message_id = discord_info.get("message_id")
    state = load_card_state(message_id) or {}
    rate_mode = state.get("rate_mode") \
        if state.get("rate_mode") in ("100", "101") else "100"
    payload = {**payload, "rate_mode": rate_mode}
    # イベント仕様カードの装飾は、修正後も対象曲が残っている間だけ引き継ぐ
    # （順位・バーは投稿時点の暫定値のまま。正式集計はボード側）
    if "event" not in payload and isinstance(state.get("event"), dict):
        event = state["event"]
        titles = {pl.get("song_title") for pl in payload.get("players") or []
                  if isinstance(pl, dict)}
        songs = [song for song in event.get("songs") or []
                 if isinstance(song, dict) and song.get("title") in titles]
        if songs and payload.get("type") in ("single", "medley"):
            payload = {**payload, "event": {**event, "songs": songs}}
    png = render_card_png(payload)
    if not png:
        return False, "card render failed", None
    content = _card_content(
        discord_info, payload.get("type"), len(payload.get("players") or []))
    if payload.get("type") == "medley" and not content:
        # 投稿者が分からない旧記録は現在の本文を保つ
        ok, _status, fetched = get_message_content(
            discord_info.get("channel_id"), message_id, tokens=tokens)
        if ok:
            content = fetched
    ok, status, used = _edit_message_card(
        discord_info.get("channel_id"), message_id, png, rate_mode,
        content=content,
        components=result_components(rate_mode, state),
        tokens=tokens,
    )
    if ok:
        save_card_state(message_id, payload,
                        channel_id=discord_info.get("channel_id"))
    return ok, status, used


def sync_card_message(discord_info, counts, song_title, difficulty,
                      tokens=None):
    """1人カードを再生成して差し替える。rate_mode は状態から維持する。"""
    state = load_card_state(discord_info.get("message_id")) or {}
    rate_mode = state.get("rate_mode") \
        if state.get("rate_mode") in ("100", "101") else "100"
    payload = card_payload(counts, song_title, difficulty, rate_mode)
    ok, status, _used = _sync_payload_card(discord_info, payload,
                                           tokens=tokens)
    return ok, status


def sync_card_state_edit(message_id, song_title, players_in,
                         image_name=None, medley_index=None,
                         chart_type=None):
    """card-state だけがあるエントリの編集を Discord へ反映する。

    dashboard 用。players_in はラベル形式の行（difficulty＋判定数）。
    single / team は全行、medley は該当曲（medley_index か
    image_names 上の image_name の位置）だけを差し替える。
    戻り値: "ok" / "failed: ..." / "skipped: ..."
    """
    state = load_card_state(message_id)
    if not state:
        return f"failed: card-state が見つかりません（{message_id}）"
    channel_id = state.get("channel_id")
    if not channel_id:
        return "failed: card-state に channel_id が記録されていません"
    card_type = state.get("type") or "single"
    if card_type not in ("single", "team", "medley"):
        return f"failed: 未対応のカード種別です（{card_type}）"
    discord_info = {
        "channel_id": channel_id,
        "message_id": str(message_id),
        "author_id": state.get("author_id"),
        "bot": state.get("bot"),
        "format": f"{card_type}-card",
    }
    base_players = _state_players(state)
    label = {"song_title": song_title, "players": players_in,
             "chart_type": label_format.normalize_chart_type(chart_type)}
    if card_type == "medley":
        index = medley_index
        image_names = state.get("image_names") or []
        if index is None and image_name in image_names:
            index = image_names.index(image_name)
        if not isinstance(index, int) or not (0 <= index < len(base_players)):
            return "failed: メドレーの対象曲を特定できません"
        rows = _label_players(label, [base_players[index]], "medley")
        if not rows:
            return "failed: 差し替える曲データがありません"
        players = list(base_players)
        players[index] = rows[0]
    else:
        players = _label_players(label, base_players, card_type)
        if not players:
            return "failed: プレイヤーデータがありません"
    payload = {"type": card_type, "players": players}
    ok, status, _used = _sync_payload_card(
        discord_info, payload, tokens=_resolve_tokens(discord_info))
    return "ok" if ok else f"failed: {status}"


def get_message_content(channel_id, message_id, token=None, tokens=None):
    """メッセージ本文を取得する。(成功か, 理由, 本文) を返す。

    掃除スクリプトが、本文（メドレーのメンション等）を保ったまま
    カードを差し替えたり、メッセージ削除済み（404）を判定したりする用。
    トークン未指定時は本体→mini の順に試す（片方のbotが参加していない
    チャンネルでは 403/404 になるため、全候補で失敗して初めて失敗）。
    """
    candidates = _candidate_tokens(token, tokens)
    if not candidates:
        return False, "skipped", ""
    last = "skipped"
    for candidate in candidates:
        status, resp = _api_request(
            "GET", f"/channels/{channel_id}/messages/{message_id}",
            token=candidate)
        if status == 200 and isinstance(resp, dict):
            return True, "ok", resp.get("content") or ""
        last = f"HTTP {status}: {resp}" if status else str(resp)
        if status not in (403, 404):
            break
    return False, last, ""


def remove_message_components(channel_id, message_id, token=None,
                              tokens=None):
    """ボタンを除去する（本文・添付には触らない）。

    成功で (True, 'ok')、それ以外は (False, 理由)。
    bot-mini 投稿でも効くよう、トークン未指定時は候補を順に試す。
    """
    candidates = _candidate_tokens(token, tokens)
    if not candidates:
        return False, "skipped"
    last = "skipped"
    for candidate in candidates:
        status, resp = _api_request(
            "PATCH",
            f"/channels/{channel_id}/messages/{message_id}",
            {"components": []},
            token=candidate,
        )
        if status == 200:
            return True, "ok"
        last = f"HTTP {status}: {resp}" if status else str(resp)
        if status != 403:
            break
    return False, last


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


def sync_reactions(channel_id, message_id, desired, token=None,
                   tokens=None):
    """元の投稿の bot リアクションを desired の並びに合わせる。

    現在付いている bot のリアクションのうち、bot が付け得る絵文字
    （ocr_score / ocr_error_api / 数字絵文字）だけを外してから付け直す。
    ユーザーが付けたリアクションや無関係な絵文字には触らない。
    成功で (True, 'ok')、それ以外は (False, 理由)。
    リアクションは付けたbot名義でしか外せないため、投稿したbotの
    トークン（token / tokens の先頭候補）を使う。
    """
    candidates = _candidate_tokens(token, tokens)
    if not candidates:
        return False, "skipped"
    chosen = None
    resp = None
    last = "skipped"
    for candidate in candidates:
        status, body = _api_request(
            "GET", f"/channels/{channel_id}/messages/{message_id}",
            token=candidate)
        if status == 200 and isinstance(body, dict):
            chosen, resp = candidate, body
            break
        last = f"HTTP {status}: {body}" if status else str(body)
        if status not in (403, 404):
            break
    if chosen is None:
        return False, last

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
            token=chosen,
        )
        # DELETE は既に外れている場合も含め 204、PUT も 204 が正常
        if status not in (200, 204):
            return False, f"{method} {emoji}: HTTP {status}: {resp}"
    return True, "ok"



SYNC_FORMATS = (
    "single", "single-embed", "single-card", "failed",
    "team-card", "team-embed", "medley-card", "medley-embed",
)


def _embed_content(discord_info, fmt, player_count):
    """Embed メッセージの本文（bot の投稿時と同じ）。"""
    if fmt == "medley-embed":
        mention = _card_content(discord_info, "medley", player_count)
        if mention:
            return f"{mention}\n{RESULT_FORMULA_CONTENT}"
    return RESULT_FORMULA_CONTENT


def _failed_medley_players(discord_info, label, image_name):
    """複数枚全滅（failed）分の手入力済み画像をメドレーとして組む。

    同メッセージの failed 画像が複数あり、手入力済みが1枚以上ある
    場合だけ (players, image_names) を返す。複数人ラベルが混ざる
    場合はメドレーではないので None（通常の単独同期へ回す）。
    手入力が1枚も無ければ ([], [])。
    """
    siblings = _medley_siblings(
        discord_info.get("message_id"), formats=("failed",))
    if len(siblings) <= 1:
        return None
    players = []
    included_names = []
    for sibling in siblings:
        sibling_label = label if sibling["image_name"] == image_name \
            else sibling["label"]
        if sibling_label is None:
            continue
        rows = _label_players(sibling_label, [], "medley")
        if len(rows) != 1:
            return None
        players.append(rows[0])
        included_names.append(sibling["image_name"])
    return players, included_names


def sync_message(prediction, label, image_name=None):
    """label があればその内容で、無ければ元の予測の表示でメッセージを編集する。

    image_name はメドレーで対象曲を特定するのに使う（labeling-app が
    編集対象の画像名を渡す）。original_message_id があれば元の投稿の
    リアクションも同期する（1人・failed のみ。team/medley は現行範囲
    として触らない）。リアクション同期の失敗で本文編集の成功を失敗
    扱いにはしない。
    戻り値: "ok" / "skipped"（理由付きは "skipped: ..."）/
    "failed: ..."（リアクション側の結果は "; reactions ..." として
    付け足す場合がある）
    """
    if not isinstance(prediction, dict):
        return "skipped: 予測データがありません"
    d = prediction.get("discord")
    if not isinstance(d, dict) or not d.get("format"):
        return "skipped: Discordメッセージ情報が記録されていません"
    fmt = d.get("format")
    if fmt == "released":
        # 掃除スクリプトでメッセージIDを手放し済み
        return "skipped"
    if fmt not in SYNC_FORMATS:
        return f"skipped: 未対応の形式です（{fmt}）"
    if not d.get("channel_id") or not d.get("message_id"):
        return "skipped: DiscordメッセージIDが記録されていません"
    if not _tokens():
        return "skipped: DISCORD_TOKEN が未設定です"

    tokens = _resolve_tokens(d)
    state = load_card_state(d.get("message_id")) or {}
    # 手入力でメドレーへ組み込まれた後は、元の単独／failed 形式の
    # 画像を修正しても全体（メドレー）として同期する
    if state.get("type") == "medley" and image_name \
            and image_name in (state.get("image_names") or []) \
            and fmt in ("single", "single-embed", "single-card", "failed"):
        fmt = "medley-card"
    state_players = _state_players(state) if state.get("players") else []
    prediction_players = _prediction_players(prediction)
    # 名前・切り抜き・切断フラグの引き継ぎ元は card-state を優先し、
    # 欠けている項目は予測で補う
    base_players = []
    for i in range(max(len(state_players), len(prediction_players))):
        merged = {}
        if i < len(prediction_players):
            merged.update(prediction_players[i])
        if i < len(state_players):
            for key, value in state_players[i].items():
                if value is not None:
                    merged[key] = value
        base_players.append(merged)

    ok, status, used_token = False, "skipped", None
    failed_medley = _failed_medley_players(d, label, image_name) \
        if fmt == "failed" else None
    if failed_medley is not None:
        players, included_names = failed_medley
        if players:
            # 複数枚全滅分は、手入力が揃った分からメドレーとして出す
            ok, status, used_token = _sync_payload_card(
                d, {
                    "type": "medley" if len(players) > 1 else "single",
                    "players": players,
                    "image_names": included_names,
                }, tokens=tokens)
        else:
            ok, status, used_token = _edit_message(
                d.get("channel_id"),
                d.get("message_id"),
                d.get("original_content") or "OCR処理に失敗しました。",
                embeds=[],
                components=[],
                attachments=[],
                tokens=tokens,
            )
            if ok:
                try:
                    os.remove(os.path.join(
                        CARD_STATE_DIR, f"{d.get('message_id')}.json"))
                except OSError:
                    pass
    elif fmt == "failed" and label is None:
        # ラベルを消したら、失敗メッセージの元の文面に戻す
        # （カード化されていた場合も含め、添付・Embed・ボタンを外す）
        ok, status, used_token = _edit_message(
            d.get("channel_id"),
            d.get("message_id"),
            d.get("original_content") or "OCR処理に失敗しました。",
            embeds=[],
            components=[],
            attachments=[],
            tokens=tokens,
        )
    elif fmt.startswith("medley"):
        players, error, included_names = _medley_players(
            d, prediction, label, image_name)
        if players is None:
            return f"failed: {error}"
        if not players:
            # 組み込んだ曲を全て外した。失敗文面へ戻す
            ok, status, used_token = _edit_message(
                d.get("channel_id"), d.get("message_id"),
                d.get("original_content") or "OCR処理に失敗しました。",
                embeds=[], components=[], attachments=[], tokens=tokens)
            if ok:
                try:
                    os.remove(os.path.join(
                        CARD_STATE_DIR, f"{d.get('message_id')}.json"))
                except OSError:
                    pass
        elif fmt == "medley-card":
            ok, status, used_token = _sync_payload_card(
                d, {
                    "type": "medley" if len(players) > 1 else "single",
                    "players": players,
                    "image_names": included_names,
                }, tokens=tokens)
        else:
            content = _embed_content(d, fmt, len(players))
            if not d.get("author_id"):
                got, _st, fetched = get_message_content(
                    d.get("channel_id"), d.get("message_id"),
                    tokens=tokens)
                if got and fetched:
                    content = fetched
            ok, status, used_token = _edit_message(
                d.get("channel_id"), d.get("message_id"), content,
                embeds=[render_medley_embed(players)], tokens=tokens)
    elif fmt.startswith("team"):
        if label is not None:
            players = _label_players(label, base_players, "team")
        else:
            players = prediction_players
        if not players:
            return "failed: プレイヤーデータがありません"
        if fmt == "team-card":
            ok, status, used_token = _sync_payload_card(
                d, {"type": "team", "players": players}, tokens=tokens)
        else:
            ok, status, used_token = _edit_message(
                d.get("channel_id"), d.get("message_id"),
                RESULT_FORMULA_CONTENT,
                embeds=[render_team_embed(players)], tokens=tokens)
    else:
        # single / single-embed / single-card / failed（ラベルあり）
        if label is not None:
            players = _label_players(label, base_players, "team")
        else:
            players = prediction_players
        if not players:
            return "failed: プレイヤーデータがありません"
        if fmt in ("single-card", "failed"):
            card_type = "team" if len(players) > 1 else "single"
            if card_type == "single":
                players = [
                    {k: v for k, v in players[0].items()
                     if k not in ("name", "name_image_base64")}]
            ok, status, used_token = _sync_payload_card(
                d, {"type": card_type, "players": players}, tokens=tokens)
        elif len(players) > 1:
            ok, status, used_token = _edit_message(
                d.get("channel_id"), d.get("message_id"),
                RESULT_FORMULA_CONTENT,
                embeds=[render_team_embed(players)], tokens=tokens)
        else:
            row0 = players[0]
            ok, status, used_token = _edit_message(
                d.get("channel_id"), d.get("message_id"),
                RESULT_FORMULA_CONTENT,
                embeds=[render_single_embed(
                    row0, row0.get("song_title"),
                    row0.get("song_difficulty"))],
                tokens=tokens)
    result = "ok" if ok else f"failed: {status}"

    # リアクション同期は1人・failed のみ（team/medley は現行範囲）
    original_id = d.get("original_message_id")
    if original_id and fmt in ("single", "single-embed", "single-card",
                               "failed"):
        desired = desired_reactions(prediction, label, d)
        if desired is not None:
            reaction_tokens = (
                [used_token] if used_token else tokens)
            r_ok, r_status = sync_reactions(
                d.get("channel_id"), original_id, desired,
                tokens=reaction_tokens)
            if not r_ok:
                result += f"; reactions failed: {r_status}"
    return result

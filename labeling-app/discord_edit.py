"""ラベルの確定・修正を Discord の認識結果メッセージへ反映する。

bot が .ocr.json に記録した discord 情報（channel_id / message_id / format /
original_message_id）を使い、メッセージ本文をラベルの内容で編集する。
ラベルを消した場合は元の表示に戻す。対象は次の2形式:
- "single": 1人リザルトの認識結果メッセージ（元に戻す先は元の予測表示）
- "failed": OCR 失敗メッセージ（元に戻す先は bot が記録した失敗文そのもの）

あわせて、元の投稿（original_message_id）に付いた bot のリアクションも
同期する。スコアは本文ではなく数字絵文字リアクションで表示されているため、
本文だけ直してもスコア表示が古いままになる。ラベル確定時はエラー絵文字や
旧スコア絵文字を外して修正後スコアの絵文字を付け直し、ラベル削除時は
元の予測スコア（failed 形式ならエラー絵文字）に戻す。
original_message_id が無い過去分はリアクション同期をスキップする。

DISCORD_TOKEN が無い環境では何もしない（skipped）。
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

API_BASE = os.environ.get("DISCORD_API_BASE", "https://discord.com/api/v10")
TOKEN = os.environ.get("DISCORD_TOKEN", "")

# bot/ocr.js が付けている絵文字（数字絵文字は EMOJI_<digit>_<pos> 環境変数）
OCR_SCORE_EMOJI = "ocr_score:1389569033874968576"
OCR_ERROR_EMOJI = "ocr_error_api:1389800393332101311"

# 連続するリアクション PUT/DELETE の間隔（bot 側は 500ms 間隔で付けている）
REACTION_INTERVAL_SEC = 0.35


def _v(x):
    # bot（JS）の表示に合わせ、None は "null" と描く
    return "null" if x is None else str(x)


def render_single(counts, song_title, difficulty):
    """bot の sendSinglePlayerResponse と同じ書式で描く。"""
    return "\n".join(
        [
            "認識結果",
            f"-# {_v(counts.get('perfect'))} - {_v(counts.get('great'))} - "
            f"{_v(counts.get('good'))} - {_v(counts.get('bad'))} - {_v(counts.get('miss'))}",
            f"-# 「 {_v(song_title)} 」  {_v(difficulty)}  ",
        ]
    )


def _api_request(method, path, body=None):
    """Discord API を叩き、(HTTPステータス, JSON or テキスト) を返す。

    ネットワークエラー等では (None, 理由) を返す。429 のときは
    retry_after だけ待って1回だけ再試行する。
    """
    for attempt in range(2):
        req = urllib.request.Request(
            f"{API_BASE}{path}",
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={
                "Authorization": f"Bot {TOKEN}",
                "Content-Type": "application/json",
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


def edit_message(channel_id, message_id, content):
    """成功で (True, 'ok')、それ以外は (False, 理由) を返す。"""
    if not TOKEN:
        return False, "skipped"
    status, resp = _api_request(
        "PATCH",
        f"/channels/{channel_id}/messages/{message_id}",
        {"content": content},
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
    if not isinstance(d, dict) or d.get("format") not in ("single", "failed"):
        return "skipped"
    if label is not None:
        rows = label.get("players") or []
        if not rows:
            return "skipped"
        content = render_single(rows[0], label.get("song_title"), label.get("difficulty"))
    elif d.get("format") == "failed":
        # ラベルを消したら、失敗メッセージの元の文面に戻す
        content = d.get("original_content") or "OCR処理に失敗しました。"
    else:
        rows = prediction.get("results") or []
        if not rows:
            return "skipped"
        r0 = rows[0]
        content = render_single(r0, r0.get("song_title"), r0.get("song_difficulty"))
    ok, status = edit_message(d.get("channel_id"), d.get("message_id"), content)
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

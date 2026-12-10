"""ラベルの確定・修正を Discord の認識結果メッセージへ反映する。

bot が .ocr.json に記録した discord 情報（channel_id / message_id / format）
を使い、メッセージ本文をラベルの内容で編集する。ラベルを消した場合は
元の表示に戻す。対象は次の2形式:
- "single": 1人リザルトの認識結果メッセージ（元に戻す先は元の予測表示）
- "failed": OCR 失敗メッセージ（元に戻す先は bot が記録した失敗文そのもの）

DISCORD_TOKEN が無い環境では何もしない（skipped）。
"""
import json
import os
import urllib.error
import urllib.request

API_BASE = os.environ.get("DISCORD_API_BASE", "https://discord.com/api/v10")
TOKEN = os.environ.get("DISCORD_TOKEN", "")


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


def edit_message(channel_id, message_id, content):
    """成功で (True, 'ok')、それ以外は (False, 理由) を返す。"""
    if not TOKEN:
        return False, "skipped"
    req = urllib.request.Request(
        f"{API_BASE}/channels/{channel_id}/messages/{message_id}",
        data=json.dumps({"content": content}).encode("utf-8"),
        headers={
            "Authorization": f"Bot {TOKEN}",
            "Content-Type": "application/json",
            # User-Agent が無い（urllib のデフォルト）だと discord.com の
            # Cloudflare に 403 (error code 1010) で弾かれるため、明示する
            "User-Agent": "DiscordBot (https://github.com/wamom-question/NENELoBo, 1.0)",
        },
        method="PATCH",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                return True, "ok"
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:200]
        return False, f"HTTP {e.code}: {body}"
    except Exception as e:
        return False, str(e)[:200]


def sync_message(prediction, label):
    """label があればその内容で、無ければ元の予測の表示でメッセージを編集する。

    戻り値: "ok" / "skipped" / "failed: ..."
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
    return "ok" if ok else f"failed: {status}"

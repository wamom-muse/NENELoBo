"""Discord OAuth2（identify）と、過去投稿の投稿者特定のためのAPI呼び出し。"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

API_BASE = os.environ.get("DISCORD_API_BASE", "https://discord.com/api/v10")
USER_AGENT = "DiscordBot (https://github.com/wamom-question/NENELoBo, 1.0)"


def _request(method, url, *, headers=None, data=None, timeout=10):
    req = urllib.request.Request(
        url,
        data=data,
        headers={"User-Agent": USER_AGENT, **(headers or {})},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw) if raw else None
        except ValueError:
            return e.code, raw[:200]
    except Exception as e:
        return None, str(e)[:200]


def authorize_url(client_id, redirect_uri, state):
    params = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "identify",
        "state": state,
    })
    return f"https://discord.com/oauth2/authorize?{params}"


def exchange_code(client_id, client_secret, code, redirect_uri):
    """認可コードをアクセストークンに交換する。失敗時は None。"""
    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
    }).encode("utf-8")
    status, body = _request(
        "POST",
        f"{API_BASE}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=data,
    )
    if status != 200 or not isinstance(body, dict):
        return None
    return body.get("access_token")


def fetch_current_user(access_token):
    status, body = _request(
        "GET",
        f"{API_BASE}/users/@me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if status != 200 or not isinstance(body, dict) or not body.get("id"):
        return None
    return body


def fetch_message_author_detailed(channel_id, message_id, bot_tokens):
    """メッセージの投稿者を特定する（確定情報付き）。

    戻り値: (結果 dict または None, definitive)。
    definitive=True は「これ以上引いても分からない」ことが確定した
    場合（全トークンで404＝削除済みメッセージ／チャンネル、または
    bot自身のメッセージしか見えず帰属不明）。429・5xx・通信失敗・
    401/403 は一時的失敗として definitive=False を返し、呼び出し側は
    後で再試行してよい。
    """
    saw_definitive = False
    saw_transient = False
    for token in bot_tokens:
        if not token:
            continue
        status = body = None
        for attempt in range(2):
            status, body = _request(
                "GET",
                f"{API_BASE}/channels/{channel_id}/messages/{message_id}",
                headers={"Authorization": f"Bot {token}"},
            )
            if status == 429 and attempt == 0 and isinstance(body, dict):
                wait = float(body.get("retry_after", 1) or 1)
                time.sleep(min(wait, 5))
                continue
            break
        if status == 404:
            # Unknown Message / Unknown Channel。別トークンでも
            # 見える可能性はあるので全トークン分を確認する
            saw_definitive = True
            continue
        if status != 200 or not isinstance(body, dict):
            saw_transient = True
            continue
        ref = body.get("referenced_message")
        source = ref if isinstance(ref, dict) and ref.get("author") else body
        author = source.get("author") or {}
        if author.get("bot"):
            # 返信参照が取れず bot 自身のメッセージしか見えない場合は帰属不明
            saw_definitive = True
            continue
        return {
            "author_id": str(author["id"]) if author.get("id") else None,
            "posted_at": source.get("timestamp"),
            "guild_id": str(body["guild_id"]) if body.get("guild_id") else None,
        }, True
    return None, saw_definitive and not saw_transient


def fetch_message_author(channel_id, message_id, bot_tokens):
    """メッセージの投稿者を特定する。

    bot の返信メッセージの場合は referenced_message（元の投稿）の投稿者を、
    元投稿そのものの場合はその投稿者を返す。
    戻り値: {author_id, posted_at, guild_id} または None（取得できない）。
    bot_tokens は順に試す（bot 本体 → bot-mini）。
    """
    result, _definitive = fetch_message_author_detailed(
        channel_id, message_id, bot_tokens)
    return result


def fetch_channel_guild(channel_id, bot_tokens):
    """チャンネルが属するギルドを特定する。

    戻り値: (guild_id または None, definitive)。
    200で guild_id があればそのギルド、無ければDM等でギルドなし
    （どちらも definitive=True）。全トークンで404なら削除済み
    チャンネルとして definitive=True。429・5xx・通信失敗・401/403は
    一時的失敗として definitive=False。
    bot_tokens は順に試す（bot 本体 → bot-mini）。
    """
    saw_definitive = False
    saw_transient = False
    for token in bot_tokens:
        if not token:
            continue
        status = body = None
        for attempt in range(2):
            status, body = _request(
                "GET",
                f"{API_BASE}/channels/{channel_id}",
                headers={"Authorization": f"Bot {token}"},
            )
            if status == 429 and attempt == 0 and isinstance(body, dict):
                wait = float(body.get("retry_after", 1) or 1)
                time.sleep(min(wait, 5))
                continue
            break
        if status == 200 and isinstance(body, dict):
            guild_id = body.get("guild_id")
            return (str(guild_id) if guild_id else None), True
        if status == 404:
            saw_definitive = True
            continue
        saw_transient = True
    return None, saw_definitive and not saw_transient


def fetch_guild_member(guild_id, user_id, bot_tokens):
    """ギルドメンバー情報を Bot トークンで引く。

    戻り値: メンバー dict（roles を含む）/ None（メンバーでない・
    取得失敗）。呼び出し側は None を fail-closed で扱うこと。
    bot_tokens は順に試す（bot 本体 → bot-mini）。
    """
    for token in bot_tokens:
        if not token:
            continue
        for attempt in range(2):
            status, body = _request(
                "GET",
                f"{API_BASE}/guilds/{guild_id}/members/{user_id}",
                headers={"Authorization": f"Bot {token}"},
            )
            if status == 429 and attempt == 0 and isinstance(body, dict):
                wait = float(body.get("retry_after", 1) or 1)
                time.sleep(min(wait, 5))
                continue
            break
        if status == 200 and isinstance(body, dict):
            return body
        if status == 404:
            # メンバーでないことが確定。他トークンでも同じ
            return None
    return None

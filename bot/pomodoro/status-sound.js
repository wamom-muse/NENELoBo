// 鳩時計音の再生依頼とVCステータス表示の適用・解除。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  missingStatusPermissions,
  resolveGuildSettings,
  statusTextForSession,
} from './channel-status.js';
import { volumePercentToGain } from './logic.js';

export function createPomodoroStatusSound(ctx) {
  const { fetchTextChannel, client, logger, store, ttsLink, channelStatus, save } = ctx;


  // 鳩時計の再生依頼。失敗しても本体は止めない。
  async function playSound(session, repeat) {
    if (session.sound === 'none') return { ok: false, status: 'muted' };
    if (!ttsLink?.announce) return { ok: false, status: 'disabled' };
    try {
      return await ttsLink.announce(session.guildId, session.voiceChannelId, {
        repeat,
        volume: volumePercentToGain(session.volumePercent),
      });
    } catch (err) {
      logger.warn?.('[pomodoro] 鳩時計の再生依頼に失敗:', err?.message ?? err);
      return { ok: false, status: 'unreachable' };
    }
  }

  function soundWarning(result) {
    if (result.ok || result.status === 'muted') return null;
    if (result.status === 'no_session') {
      return '⚠️ TTS-BotがこのVCに入っていないので、音声通知は出ないよ（テキスト通知だけになる）。';
    }
    return '⚠️ TTS-Botへ接続できないので、音声通知は出ないよ（テキスト通知だけになる）。';
  }

  // ---- VCチャンネルステータス ----

  function guildSettings(guildId) {
    return resolveGuildSettings(store.state.settings?.[String(guildId)]);
  }

  // Bot自身の権限ビットフィールド。VCが分かればチャンネル上書き込み、
  // 分からなければギルド単位。判定できなければ null（不明）。
  function botPermissionBitfield(guildId, voiceChannelId = null) {
    try {
      const guild = client.guilds?.cache?.get?.(String(guildId));
      const me = guild?.members?.me;
      if (!me) return null;
      if (voiceChannelId) {
        const channel = client.channels?.cache?.get?.(String(voiceChannelId));
        const perms = channel?.permissionsFor?.(me);
        if (perms != null) return perms.bitfield ?? perms;
      }
      return me.permissions?.bitfield ?? me.permissions ?? null;
    } catch {
      return null;
    }
  }

  function missingPermissionNames(guildId, voiceChannelId = null) {
    const missing = missingStatusPermissions(
      botPermissionBitfield(guildId, voiceChannelId),
    );
    if (missing == null) return null; // 判定不能
    return missing.map((perm) => `${perm.name}（${perm.code}）`);
  }

  // ステータス設定失敗のテキスト警告はセッションで1回だけ。
  async function warnStatusFailureOnce(session) {
    if (session.statusWarned) return;
    session.statusWarned = true;
    save();
    const channel = await fetchTextChannel(session.textChannelId);
    if (!channel?.send) return;
    const missing = missingPermissionNames(
      session.guildId,
      session.voiceChannelId,
    );
    const detail =
      missing?.length > 0
        ? `Botに「${missing.join('」「')}」権限が足りないみたい。`
        : 'Botの権限かDiscord側の都合で設定できなかったみたい。';
    await channel
      .send({
        content:
          `⚠️ VCのチャンネルステータスを表示できなかったよ。${detail}` +
          'タイマーとテキスト通知はそのまま動くよ。',
        allowedMentions: { parse: [] },
      })
      .catch((err) =>
        logger.warn?.('[pomodoro] ステータス警告の投稿に失敗:', err?.message ?? err),
      );
  }

  // 現在フェーズの文面をVCステータスへ反映する。失敗しても止めない。
  // warn=false のときは警告投稿をしない（開始応答でまとめて警告する用）。
  async function applyChannelStatus(session, { force = false, warn = true } = {}) {
    if (session.channelStatus === false) {
      return { ok: true, status: 'disabled' };
    }
    const text = statusTextForSession(session, guildSettings(session.guildId));
    if (!force && text === session.lastStatusText) {
      return { ok: true, status: 'unchanged' };
    }
    const result = await channelStatus.set(session.voiceChannelId, text);
    if (result.ok) {
      session.lastStatusText = text;
      save();
    } else if (warn) {
      await warnStatusFailureOnce(session);
    }
    return result;
  }

  // ステータスをクリアする。自分が設定した文面が残っている前提で
  // 原則クリアする（手動で書き換えられていた場合も消えてしまう。
  // Discord APIに現在値の取得口が無いため区別できない）。
  async function clearChannelStatus(session) {
    if (session.channelStatus === false && session.lastStatusText == null) {
      return { ok: true, status: 'disabled' };
    }
    const result = await channelStatus.set(session.voiceChannelId, null);
    if (result.ok) {
      session.lastStatusText = null;
      save();
    }
    return result;
  }

  return { applyChannelStatus, botPermissionBitfield, clearChannelStatus, guildSettings, missingPermissionNames, playSound, soundWarning, warnStatusFailureOnce };
}

// 一時VC本体（入口・個人部屋・増設・聞き専テキスト・入退室）。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  ChannelType,
  OverwriteType,
  PermissionFlagsBits,
} from 'discord.js';
import {
  nextOverflowNumber,
  overflowChannelName,
  pairedTextChannelName,
  renderTemplate,
  sanitizeVoiceChannelName,
} from './logic.js';
import { TEXT_ACCESS_FLAGS, humanMembers, memberLabel } from './helpers.js';

const P = PermissionFlagsBits;

export function createTempChannelVoiceRooms(ctx) {
  const { state, save, allowedGuild, withLock, fetchChannel, emptyGraceMs, deletionTimers } = ctx;
  const refreshTtsBotUserIds = (...args) => ctx.refreshTtsBotUserIds(...args);
  const notifyTtsStart = (...args) => ctx.notifyTtsStart(...args);
  const notifyTtsStop = (...args) => ctx.notifyTtsStop(...args);
  const botOverwrites = (...args) => ctx.botOverwrites(...args);
  const overwriteBitfield = (...args) => ctx.overwriteBitfield(...args);
  const overwriteMap = (...args) => ctx.overwriteMap(...args);
  const channelOverwrites = (...args) => ctx.channelOverwrites(...args);
  const voiceAccessOverwrites = (...args) => ctx.voiceAccessOverwrites(...args);
  const positionAfter = (...args) => ctx.positionAfter(...args);

  // ------------------------------------------------------------------
  // 一時VC
  // ------------------------------------------------------------------

  function setupsInGuild(guildId) {
    return Object.entries(state().voiceSetups).filter(
      ([, setup]) => setup.guildId === guildId,
    );
  }

  function tempVoicesForSetup(triggerId) {
    return Object.entries(state().tempVoices).filter(
      ([, record]) => record.setupTriggerId === triggerId,
    );
  }

  // 他機能（ポモドーロの入室時ダッシュボード等）向けの照会口。
  // 生成部屋（個人部屋・増設部屋）だけを返し、入口VC自体は含めない。
  // 内部レコードの参照は渡さず、必要な項目だけをコピーして返す。
  function tempVoiceRoomView(voiceChannelId, record) {
    return {
      guildId: record.guildId,
      voiceChannelId,
      textChannelId: record.textChannelId ?? null,
      mode: record.mode,
      ownerId: record.ownerId ?? null,
    };
  }

  function getTempVoiceRoom(guildId, voiceChannelId) {
    if (!guildId || !voiceChannelId) return null;
    const record = state().tempVoices[String(voiceChannelId)];
    if (!record || String(record.guildId) !== String(guildId)) return null;
    return tempVoiceRoomView(String(voiceChannelId), record);
  }

  function listTempVoiceRooms(guildId) {
    if (!guildId) return [];
    return Object.entries(state().tempVoices)
      .filter(([, record]) => String(record.guildId) === String(guildId))
      .map(([voiceChannelId, record]) =>
        tempVoiceRoomView(voiceChannelId, record),
      );
  }

  // 聞き専テキストの権限上書き。textVisibility everyone は「VCに入れる人
  // 全員」という意味で、access に合わせて対象を決める（VCは認証済みだけ
  // なのに聞き専だけ全員に見える、というズレを防ぐ）。
  // voiceChannel は対応するVC（個人部屋・増設・入口）。inherit のときは
  // そのVCの上書きから、見える人＝書ける人として引き継ぐ。
  function pairedTextOverwrites(guild, setup, participantIds = [], voiceChannel = null) {
    const map = overwriteMap();
    const everyoneId = guild.roles.everyone.id;
    const access = setup?.access ?? 'inherit';
    if (setup.textVisibility !== 'everyone' || access === 'private') {
      map.add(everyoneId, OverwriteType.Role, [], [P.ViewChannel]);
    } else if (access === 'everyone') {
      map.add(everyoneId, OverwriteType.Role, TEXT_ACCESS_FLAGS);
    } else if (access === 'role') {
      map.add(everyoneId, OverwriteType.Role, [], [P.ViewChannel]);
      map.add(setup.allowedRoleId, OverwriteType.Role, TEXT_ACCESS_FLAGS);
    } else {
      // inherit: VCで見えるロール・メンバーは聞き専でも見て書ける
      const inherited = channelOverwrites(voiceChannel);
      if (!inherited.length) {
        map.add(everyoneId, OverwriteType.Role, TEXT_ACCESS_FLAGS);
      }
      for (const overwrite of inherited) {
        const allow = overwriteBitfield(overwrite.allow);
        const deny = overwriteBitfield(overwrite.deny);
        if ((deny & P.ViewChannel) === P.ViewChannel) {
          map.add(overwrite.id, overwrite.type, [], [P.ViewChannel]);
        } else if ((allow & P.ViewChannel) === P.ViewChannel) {
          map.add(overwrite.id, overwrite.type, TEXT_ACCESS_FLAGS);
        }
      }
    }
    if (setup?.staffRoleId) {
      map.add(setup.staffRoleId, OverwriteType.Role, TEXT_ACCESS_FLAGS);
    }
    // 参加者は連携アカウント全員へ展開する（サブ垢で入って
    // メイン垢でチャットを見るため）。
    for (const userId of ctx.identity.expandUserIds(participantIds)) {
      map.add(userId, OverwriteType.Member, TEXT_ACCESS_FLAGS);
    }
    const bot = botOverwrites(guild);
    map.add(bot.id, bot.type, bot.allow);
    // TTS親Botが聞き専テキストを読めるようにする（子Botも同じ扱い）。
    for (const ttsBotId of ctx.ttsBotUserIds) {
      map.add(ttsBotId, OverwriteType.Member, TEXT_ACCESS_FLAGS);
    }
    return map.list();
  }

  async function createPairedText(guild, setup, voiceChannel, participantIds = []) {
    const text = await guild.channels.create({
      name: pairedTextChannelName(voiceChannel.name),
      type: ChannelType.GuildText,
      parent: setup.categoryId ?? voiceChannel.parentId ?? undefined,
      position: positionAfter(voiceChannel),
      topic: `🔊 ${voiceChannel.name} の聞き専チャット`,
      permissionOverwrites: pairedTextOverwrites(guild, setup, participantIds, voiceChannel),
      reason: `一時VC「${voiceChannel.name}」の聞き専テキスト`,
    });
    await text
      .send(
        `🔊 **${voiceChannel.name}** の聞き専チャットだよ。` +
          'スマホでVC内チャットが開きづらいときはここを使ってね。\n' +
          (setup.mode === 'owner'
            ? '部屋の所有者は `/temp-voice rename`・`lock`・`unlock`・`limit`・`owner` で操作できるよ。全員がVCから抜けると、このチャットも一緒に削除されるよ。'
            : 'VCが空になると増設分は片付けられて、このチャットも削除されるよ。'),
      )
      .catch(() => {});
    return text;
  }

  async function grantTextAccess(guild, setup, textChannelId, userId) {
    if (!setup?.pairedText || !textChannelId) return;
    const text = await fetchChannel(guild, textChannelId);
    if (!text) return;
    // 連携アカウント全員へ付ける（入室したのがサブ垢でもメイン垢で見られる）。
    for (const linkedId of ctx.identity.linkedUserIds(userId)) {
      await text.permissionOverwrites
        .edit(linkedId, {
          ViewChannel: true,
          SendMessages: true,
          ReadMessageHistory: true,
          AttachFiles: true,
          EmbedLinks: true,
        })
        .catch(() => {});
    }
  }

  // remainingUserIds は退出後にVCへ残っている人のID一覧。
  // 連携アカウントが誰か残っていれば剥奪しない（まだ同一人物が在室中）。
  async function revokeTextAccess(guild, setup, textChannelId, userId, remainingUserIds = []) {
    if (!setup?.pairedText || !textChannelId) return;
    const linkedIds = ctx.identity.linkedUserIds(userId);
    if (remainingUserIds.some((id) => linkedIds.includes(String(id)))) return;
    const text = await fetchChannel(guild, textChannelId);
    if (!text) return;
    for (const linkedId of linkedIds) {
      await text.permissionOverwrites.delete(linkedId).catch(() => {});
    }
  }

  // 一時VCと聞き専テキストを削除し、記録も消す（記録を先に消して
  // channelDelete ハンドラと二重に走らないようにする）
  async function deleteTempVoice(guild, voiceChannelId, reason) {
    const record = state().tempVoices[voiceChannelId];
    if (!record) return;
    // 部屋が消えるなら読み上げも止める（手動セッションはAPI側で守られる）
    notifyTtsStop(guild.id, voiceChannelId);
    delete state().tempVoices[voiceChannelId];
    save();
    const timer = deletionTimers.get(voiceChannelId);
    if (timer) {
      clearTimeout(timer);
      deletionTimers.delete(voiceChannelId);
    }
    if (record.textChannelId) {
      const text = await fetchChannel(guild, record.textChannelId);
      await text?.delete(reason).catch(() => {});
    }
    const voice = await fetchChannel(guild, voiceChannelId);
    await voice?.delete(reason).catch(() => {});
  }

  function scheduleEmptyCleanup(guild, voiceChannelId) {
    if (deletionTimers.has(voiceChannelId)) return;
    const run = async () => {
      deletionTimers.delete(voiceChannelId);
      const record = state().tempVoices[voiceChannelId];
      if (!record || record.mode !== 'owner') return;
      const voice = await fetchChannel(guild, voiceChannelId);
      if (voice && humanMembers(voice).length > 0) return;
      await deleteTempVoice(guild, voiceChannelId, '一時VCが空になったため削除');
    };
    if (emptyGraceMs <= 0) {
      return run().catch((err) =>
        console.error('[temp-channels] 一時VC削除に失敗:', err),
      );
    }
    const timer = setTimeout(() => {
      run().catch((err) => console.error('[temp-channels] 一時VC削除に失敗:', err));
    }, emptyGraceMs);
    timer.unref?.();
    deletionTimers.set(voiceChannelId, timer);
  }

  function cancelEmptyCleanup(voiceChannelId) {
    const timer = deletionTimers.get(voiceChannelId);
    if (timer) {
      clearTimeout(timer);
      deletionTimers.delete(voiceChannelId);
    }
  }

  async function ensureBasePairedText(guild, triggerId, setup, baseChannel) {
    if (!setup.pairedText) return null;
    if (setup.baseTextChannelId) {
      const existing = await fetchChannel(guild, setup.baseTextChannelId);
      if (existing) return existing;
      setup.baseTextChannelId = null;
    }
    await refreshTtsBotUserIds(guild);
    const participants = humanMembers(baseChannel).map((member) => member.id);
    const text = await createPairedText(guild, setup, baseChannel, participants);
    setup.baseTextChannelId = text.id;
    state().voiceSetups[triggerId] = setup;
    save();
    return text;
  }

  // 聞き専テキストが手動で消されていたら作り直す
  async function ensureRecordPairedText(guild, voiceChannelId, record, setup) {
    if (!setup?.pairedText) return;
    if (record.textChannelId) {
      const existing = await fetchChannel(guild, record.textChannelId);
      if (existing) return;
      record.textChannelId = null;
    }
    const voice = await fetchChannel(guild, voiceChannelId);
    if (!voice) return;
    await refreshTtsBotUserIds(guild);
    const participants = humanMembers(voice).map((member) => member.id);
    const text = await createPairedText(guild, setup, voice, participants);
    record.textChannelId = text.id;
    save();
  }

  // 設定変更（公開範囲・access）を既存の聞き専テキストへ反映する
  async function syncPairedTextVisibility(guild, triggerId, setup) {
    if (!setup.pairedText) return;
    const pairs = [];
    if (setup.baseTextChannelId) {
      pairs.push({ textId: setup.baseTextChannelId, voiceId: triggerId, record: null });
    }
    for (const [voiceId, record] of tempVoicesForSetup(triggerId)) {
      if (record.textChannelId) pairs.push({ textId: record.textChannelId, voiceId, record });
    }
    for (const { textId, voiceId, record } of pairs) {
      const text = await fetchChannel(guild, textId);
      const voice = await fetchChannel(guild, voiceId);
      if (!text || !voice) continue;
      const participants = humanMembers(voice).map((member) => member.id);
      const effectiveSetup = record?.locked
        ? { ...setup, textVisibility: 'participants' }
        : setup;
      await text.permissionOverwrites
        .set(pairedTextOverwrites(guild, effectiveSetup, participants, voice))
        .catch(() => {});
    }
  }

  // 既存の一時VCへ access 設定を反映する（設定変更・旧記録の修理用）
  async function applyVoiceAccess(guild, triggerId, setup, voiceId, record) {
    const voice = await fetchChannel(guild, voiceId);
    if (!voice) return false;
    const trigger = await fetchChannel(guild, triggerId);
    const participants = humanMembers(voice).map((member) => member.id);
    await voice.permissionOverwrites
      .set(
        voiceAccessOverwrites(guild, setup, trigger, {
          ownerId: record?.ownerId ?? null,
          locked: Boolean(record?.locked),
          participantIds: participants,
        }),
      )
      .catch(() => {});
    if (setup?.bitrate && voice.bitrate !== setup.bitrate) {
      await voice.setBitrate?.(setup.bitrate).catch(() => {});
    }
    if (record) {
      record.accessVersion = 1;
      save();
    }
    return true;
  }

  // overflow モードの不変条件を保つ:
  // - 誰か入っている間は空きチャンネルがちょうど1つある
  // - 誰も入っていなければ増設分は無い（入口VCだけ残る）
  async function reconcileOverflow(guild, triggerId) {
    return withLock(`overflow:${triggerId}`, async () => {
      const setup = state().voiceSetups[triggerId];
      if (!setup || setup.mode !== 'overflow') return;
      const base = await fetchChannel(guild, triggerId);
      if (!base) return;

      const clones = [];
      for (const [channelId, record] of tempVoicesForSetup(triggerId).filter(
        ([, record]) => record.mode === 'overflow',
      )) {
        const channel = await fetchChannel(guild, channelId);
        if (!channel) {
          await deleteTempVoice(guild, channelId, '一時VCが見つからないため記録を削除');
          continue;
        }
        clones.push({ channelId, record, channel, humans: humanMembers(channel).length });
      }
      clones.sort((a, b) => (a.record.number ?? 0) - (b.record.number ?? 0));

      const baseHumans = humanMembers(base).length;
      const anyOccupied = baseHumans > 0 || clones.some((clone) => clone.humans > 0);
      const emptyClones = clones.filter((clone) => clone.humans === 0);

      if (!anyOccupied) {
        for (const clone of emptyClones) {
          await deleteTempVoice(guild, clone.channelId, '一時VCが空になったため削除');
        }
        return;
      }
      if (baseHumans === 0) {
        // 入口VC自体が空きとして機能するので、増設の空きは要らない
        for (const clone of emptyClones) {
          await deleteTempVoice(guild, clone.channelId, '空きの一時VCを整理');
        }
        return;
      }
      // 入口VCが埋まっている: 空きをちょうど1つ残す
      for (const clone of emptyClones.slice(1)) {
        await deleteTempVoice(guild, clone.channelId, '空きの一時VCを整理');
      }
      if (emptyClones.length === 0 && clones.length < (setup.maxRooms ?? 20)) {
        // 増設VCを作る前にID一覧を更新しておく（TTL内は再取得しない）
      await refreshTtsBotUserIds(guild);
      const number = nextOverflowNumber(clones.map((clone) => clone.record.number ?? 0));
        const name = overflowChannelName(base.name, number, setup.nameTemplate);
        let voice;
        try {
          voice = await guild.channels.create({
            name,
            type: ChannelType.GuildVoice,
            parent: setup.categoryId ?? base.parentId ?? undefined,
            position: positionAfter(clones.at(-1)?.channel ?? base),
            userLimit: setup.userLimit || undefined,
            bitrate: setup.bitrate || base.bitrate || undefined,
            permissionOverwrites: voiceAccessOverwrites(guild, setup, base),
            reason: `一時VCの増設（${base.name} が使用中のため）`,
          });
        } catch (err) {
          console.error('[temp-channels] 増設VCの作成に失敗:', err);
          return;
        }
        const record = {
          guildId: guild.id,
          setupTriggerId: triggerId,
          mode: 'overflow',
          ownerId: null,
          number,
          textChannelId: null,
          locked: false,
          accessVersion: 1,
          createdAt: new Date().toISOString(),
        };
        state().tempVoices[voice.id] = record;
        save();
        if (setup.pairedText) {
          try {
            const text = await createPairedText(guild, setup, voice, []);
            record.textChannelId = text.id;
            save();
          } catch (err) {
            console.error('[temp-channels] 聞き専テキスト作成に失敗:', err);
          }
        }
      }
    });
  }

  async function createOwnerRoom(guild, triggerId, setup, member) {
    // 所有者は代表ID基準。メインとサブで2部屋作れないよう既存チェックも代表で見る。
    const ownerPrimaryId = ctx.identity.resolvePrimary(member.id);
    const existing = tempVoicesForSetup(triggerId).find(
      ([, record]) =>
        record.mode === 'owner' &&
        record.ownerId &&
        ctx.identity.resolvePrimary(record.ownerId) === ownerPrimaryId,
    );
    if (existing) {
      const room = await fetchChannel(guild, existing[0]);
      if (room) {
        cancelEmptyCleanup(room.id);
        await member.voice.setChannel(room).catch(() => {});
        if (setup.pairedText) {
          notifyTtsStart(guild, room.id, existing[1].textChannelId);
        }
        return room;
      }
      await deleteTempVoice(guild, existing[0], '一時VCが見つからないため記録を削除');
    }
    const ownerRooms = tempVoicesForSetup(triggerId).filter(
      ([, record]) => record.mode === 'owner',
    );
    if (ownerRooms.length >= (setup.maxRooms ?? 20)) {
      await member
        .send('一時VCが上限まで作られているから、今は部屋を作れないよ。少し待ってね。')
        .catch(() => {});
      return null;
    }

    const template = setup.nameTemplate || '{user}の部屋';
    const name = sanitizeVoiceChannelName(
      renderTemplate(template, {
        user: memberLabel(member),
        username: member.user?.username ?? member.id,
      }),
    );
    const trigger = await fetchChannel(guild, triggerId);
    // 部屋を作る前にID一覧を更新しておく（TTL内は再取得しない）
    await refreshTtsBotUserIds(guild);
    let voice;
    try {
      voice = await guild.channels.create({
        name,
        type: ChannelType.GuildVoice,
        parent: setup.categoryId ?? trigger?.parentId ?? undefined,
        position: positionAfter(trigger),
        userLimit: setup.userLimit || undefined,
        bitrate: setup.bitrate || trigger?.bitrate || undefined,
        permissionOverwrites: voiceAccessOverwrites(guild, setup, trigger, {
          ownerId: ownerPrimaryId,
        }),
        reason: `一時VC作成 (${member.id})`,
      });
    } catch (err) {
      console.error('[temp-channels] 個人部屋の作成に失敗:', err);
      await member
        .send('一時VCを作れなかったよ。Botの権限かカテゴリの上限を確認してね。')
        .catch(() => {});
      return null;
    }

    const record = {
      guildId: guild.id,
      setupTriggerId: triggerId,
      mode: 'owner',
      ownerId: ownerPrimaryId,
      number: null,
      textChannelId: null,
      locked: false,
      accessVersion: 1,
      createdAt: new Date().toISOString(),
    };
    state().tempVoices[voice.id] = record;
    save();

    if (setup.pairedText) {
      try {
        const text = await createPairedText(guild, setup, voice, [member.id]);
        record.textChannelId = text.id;
        save();
      } catch (err) {
        console.error('[temp-channels] 聞き専テキスト作成に失敗:', err);
      }
    }

    try {
      await member.voice.setChannel(voice);
      if (setup.pairedText) {
        notifyTtsStart(guild, voice.id, record.textChannelId);
      }
    } catch (err) {
      // 作成中に切断された等。空の部屋を残さない
      console.error('[temp-channels] 一時VCへの移動に失敗:', err);
      await deleteTempVoice(guild, voice.id, '移動に失敗したため一時VCを削除');
      return null;
    }
    return voice;
  }

  async function handleVoiceJoin(newState) {
    const guild = newState.guild;
    const member = newState.member;
    const channelId = newState.channelId;
    if (!guild || !member || member.user?.bot || !channelId) return;
    if (!allowedGuild(guild.id)) return;

    cancelEmptyCleanup(channelId);

    // 聞き専テキストへの参加者アクセス付与
    const record = state().tempVoices[channelId];
    if (record) {
      const setup = state().voiceSetups[record.setupTriggerId];
      await ensureRecordPairedText(guild, channelId, record, setup).catch((err) =>
        console.error('[temp-channels] 聞き専テキスト作成に失敗:', err),
      );
      await grantTextAccess(guild, setup, record.textChannelId, member.id);
      if (setup?.pairedText) {
        notifyTtsStart(guild, channelId, record.textChannelId);
      }
      if (record.mode === 'overflow') {
        await reconcileOverflow(guild, record.setupTriggerId);
      }
      return;
    }

    const setup = state().voiceSetups[channelId];
    if (!setup || setup.guildId !== guild.id) return;

    if (setup.mode === 'owner') {
      await withLock(
        `owner-room:${channelId}:${ctx.identity.resolvePrimary(member.id)}`,
        () => createOwnerRoom(guild, channelId, setup, member),
      );
    } else {
      const base = await fetchChannel(guild, channelId);
      if (base) {
        await ensureBasePairedText(guild, channelId, setup, base).catch((err) =>
          console.error('[temp-channels] 聞き専テキスト作成に失敗:', err),
        );
        await grantTextAccess(guild, setup, setup.baseTextChannelId, member.id);
        if (setup.pairedText) {
          notifyTtsStart(guild, channelId, setup.baseTextChannelId);
        }
      }
      await reconcileOverflow(guild, channelId);
    }
  }

  async function handleVoiceLeave(oldState) {
    const guild = oldState.guild;
    const member = oldState.member;
    const channelId = oldState.channelId;
    if (!guild || !member || member.user?.bot || !channelId) return;
    if (!allowedGuild(guild.id)) return;

    const record = state().tempVoices[channelId];
    if (record) {
      const setup = state().voiceSetups[record.setupTriggerId];
      const channel = await fetchChannel(guild, channelId);
      const humans = channel ? humanMembers(channel) : [];

      if (record.mode === 'owner') {
        if (humans.length === 0) {
          notifyTtsStop(guild.id, channelId);
          await scheduleEmptyCleanup(guild, channelId);
          return;
        }
        const remainingIds = humans
          .map((human) => human.id)
          .filter((id) => id !== member.id);
        await revokeTextAccess(guild, setup, record.textChannelId, member.id, remainingIds);
        const ownerPrimaryId = record.ownerId
          ? ctx.identity.resolvePrimary(record.ownerId)
          : null;
        const ownerStillPresent = remainingIds.some(
          (id) => ctx.identity.resolvePrimary(id) === ownerPrimaryId,
        );
        if (ownerPrimaryId === ctx.identity.resolvePrimary(member.id) && !ownerStillPresent) {
          const nextOwner = humans.find((human) => human.id !== member.id) ?? humans[0];
          record.ownerId = ctx.identity.resolvePrimary(nextOwner.id);
          save();
          await applyVoiceAccess(guild, record.setupTriggerId, setup ?? {}, channelId, record);
          await grantTextAccess(guild, setup, record.textChannelId, nextOwner.id);
          if (record.textChannelId) {
            const text = await fetchChannel(guild, record.textChannelId);
            await text
              ?.send(`👑 所有者が抜けたから、<@${nextOwner.id}> がこの部屋の所有者になったよ。`)
              .catch(() => {});
          }
        }
        return;
      }

      // overflow の増設分から抜けた場合
      await revokeTextAccess(
        guild,
        setup,
        record.textChannelId,
        member.id,
        humans.map((human) => human.id).filter((id) => id !== member.id),
      );
      if (humans.length === 0) {
        // 空きとして残る場合でも読み上げは止める
        notifyTtsStop(guild.id, channelId);
      }
      await reconcileOverflow(guild, record.setupTriggerId);
      return;
    }

    const setup = state().voiceSetups[channelId];
    if (setup && setup.mode === 'overflow') {
      const base = await fetchChannel(guild, channelId);
      await revokeTextAccess(
        guild,
        setup,
        setup.baseTextChannelId,
        member.id,
        (base ? humanMembers(base) : [])
          .map((human) => human.id)
          .filter((id) => id !== member.id),
      );
      if (!base || humanMembers(base).length === 0) {
        notifyTtsStop(guild.id, channelId);
      }
      await reconcileOverflow(guild, channelId);
    }
  }

  async function handleVoiceStateUpdate(oldState, newState) {
    try {
      // メンバーがキャッシュに無い場合は取得を試みる
      for (const voiceState of [oldState, newState]) {
        if (!voiceState.member && voiceState.guild && voiceState.id) {
          voiceState.member = await voiceState.guild.members
            .fetch(voiceState.id)
            .catch(() => null);
        }
      }
      if (oldState.channelId && oldState.channelId !== newState.channelId) {
        await handleVoiceLeave(oldState);
      }
      if (newState.channelId && oldState.channelId !== newState.channelId) {
        await handleVoiceJoin(newState);
      }
    } catch (err) {
      console.error('[temp-channels] voiceStateUpdate の処理に失敗:', err);
    }
  }

  return {
    setupsInGuild,
    tempVoicesForSetup,
    tempVoiceRoomView,
    getTempVoiceRoom,
    listTempVoiceRooms,
    pairedTextOverwrites,
    createPairedText,
    grantTextAccess,
    revokeTextAccess,
    deleteTempVoice,
    scheduleEmptyCleanup,
    cancelEmptyCleanup,
    ensureBasePairedText,
    ensureRecordPairedText,
    syncPairedTextVisibility,
    applyVoiceAccess,
    reconcileOverflow,
    createOwnerRoom,
    handleVoiceJoin,
    handleVoiceLeave,
    handleVoiceStateUpdate,
  };
}

// 認証（verify）の Web サーバー。旧 toS-Verify-Bot の server.js の移植。
// ルート: / /auth/discord /auth/discord/callback /quiz /quiz/submit /captcha /captcha/verify
// 設定は config.js で解決した config オブジェクト、DB は database.js のインスタンスを受け取る。
import express from 'express';
import session from 'express-session';
import path from 'node:path';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { SqliteSessionStore } from './sessionStore.js';
import { createRateLimiter } from './rateLimit.js';
import { createQuestions, shuffleChoices, isCorrectAnswer } from './questions.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

// クイズ合格（quizPassed）の有効期限。これを過ぎたらクイズからやり直し。
const QUIZ_PASS_TTL_MS = 10 * 60 * 1000;
// セッションに保持する出題（選択肢シャッフル順）の最大件数と有効期限
const MAX_QUIZ_ORDERS = 5;
const QUIZ_ORDER_TTL_MS = 30 * 60 * 1000;

export function createServer(discordActions, config, db) {
  const {
    grantVerifiedRole,
    getMemberState,
  } = discordActions;

  const { pickRandomQuestions, getQuestionsByIds } = createQuestions(config.questionsPath);

  if (!config.sessionSecret) {
    throw new Error('VERIFY_SESSION_SECRET が設定されていません');
  }

  const app = express();
  // Cloudflare Tunnel 経由ではブラウザ側が HTTPS でもオリジンへは HTTP で届く。
  // trust proxy が無いと express-session が「安全な接続ではない」と判断して
  // Secure cookie を一切送らず、OAuth の state 照合が必ず失敗する。
  // あわせて req.ip がトンネル側IPに潰れず実クライアントIPになる
  // （レート制限・Turnstile の remoteip が全員共有になる問題も解消）。
  app.set('trust proxy', 1);
  app.set('view engine', 'ejs');
  app.set('views', path.join(__dirname, 'views'));
  app.disable('x-powered-by');
  app.use(express.urlencoded({ extended: false, limit: '16kb' }));
  app.use(express.static(path.join(__dirname, 'public')));
  app.use(session({
    secret: config.sessionSecret,
    resave: false,
    saveUninitialized: false,
    store: new SqliteSessionStore(db),
    cookie: {
      maxAge: 1000 * 60 * 30, // 30分
      httpOnly: true,
      sameSite: 'lax',
      // HTTPSで公開している場合のみ Secure を付ける（ローカル開発を壊さないため）
      secure: typeof config.redirectUri === 'string'
        && config.redirectUri.startsWith('https://'),
    },
  }));

  // レート制限（IP + DiscordユーザーID単位）
  const authLimiter = createRateLimiter({ windowMs: 10 * 60 * 1000, max: 20 });
  const quizViewLimiter = createRateLimiter({ windowMs: 10 * 60 * 1000, max: 30 });
  const submitLimiter = createRateLimiter({ windowMs: 10 * 60 * 1000, max: 10 });
  const verifyLimiter = createRateLimiter({ windowMs: 10 * 60 * 1000, max: 10 });

  function requireLogin(req, res, next) {
    if (!req.session.discordUser) {
      return res.redirect('/');
    }
    next();
  }

  function csrfToken(req) {
    if (!req.session.csrfToken) {
      req.session.csrfToken = crypto.randomBytes(32).toString('hex');
    }
    return req.session.csrfToken;
  }

  function verifyCsrf(req, res, next) {
    const sent = req.body && req.body._csrf;
    const expected = req.session.csrfToken;
    const ok = typeof sent === 'string'
      && typeof expected === 'string'
      && sent.length === expected.length
      && crypto.timingSafeEqual(Buffer.from(sent), Buffer.from(expected));
    if (!ok) {
      return res.status(403).send('不正なリクエストです。最初からやり直してください。');
    }
    next();
  }

  function clearQuizPassed(req) {
    req.session.quizPassed = false;
    delete req.session.quizPassedAt;
  }

  function quizPassedValid(req) {
    if (!req.session.quizPassed || !req.session.quizPassedAt) return false;
    if (Date.now() - req.session.quizPassedAt > QUIZ_PASS_TTL_MS) {
      clearQuizPassed(req);
      return false;
    }
    return true;
  }

  /**
   * ロール状態を再確認する（fail-closed）。
   * 進行してよい場合のみ state を返し、それ以外はレスポンスを送って null を返す。
   * - Discord APIエラー: 503（判定できないときは通さない）
   * - ギルドメンバーでない: blocked
   * - 認証済みロールあり: success
   * - 非認証ロールあり: blocked
   */
  async function checkMemberState(req, res) {
    const discordId = req.session.discordUser.id;
    let state;
    try {
      state = await getMemberState(discordId);
    } catch (e) {
      console.error('[member-state] ロール確認に失敗:', e.message);
      res.status(503).send('現在状態を確認できません。しばらくしてから再度お試しください。');
      return null;
    }

    if (!state.isMember) {
      clearQuizPassed(req);
      res.render('blocked', {
        reason: 'このサーバーのメンバーではないため認証できません。先にサーバーに参加してください。',
      });
      return null;
    }
    if (state.hasVerified) {
      clearQuizPassed(req);
      res.render('success', { alreadyVerified: true });
      return null;
    }
    if (state.hasUnverified) {
      clearQuizPassed(req);
      res.render('blocked', {
        reason: '非認証ロールが付与されています。再挑戦するには一度サーバーから退出し、再度参加してください。',
      });
      return null;
    }
    return state;
  }

  // ---- トップページ ----
  app.get('/', (req, res) => {
    res.render('login', { loggedIn: !!req.session.discordUser });
  });

  // ---- OAuth2: Discordへリダイレクト ----
  app.get('/auth/discord', authLimiter, (req, res) => {
    const state = crypto.randomBytes(32).toString('hex');
    req.session.oauthState = state;
    const params = new URLSearchParams({
      client_id: config.clientId,
      redirect_uri: config.redirectUri,
      response_type: 'code',
      scope: 'identify',
      prompt: 'consent',
      state,
    });

    const targetUrl = `https://discord.com/oauth2/authorize?${params.toString()}`;

    res.redirect(targetUrl);
  });

  // ---- OAuth2: コールバック ----
  app.get('/auth/discord/callback', authLimiter, async (req, res) => {
    const { code, state } = req.query;
    const expectedState = req.session.oauthState;
    delete req.session.oauthState;
    const stateOk = typeof state === 'string'
      && typeof expectedState === 'string'
      && state.length === expectedState.length
      && crypto.timingSafeEqual(Buffer.from(state), Buffer.from(expectedState));
    if (!code || !stateOk) {
      // 値は出さず、失敗の種類だけログに残す（切り分け用）
      console.error('[oauth] callback rejected:',
        !code ? 'code missing'
          : typeof expectedState !== 'string' ? 'session state missing (cookie not kept?)'
          : 'state mismatch');
      return res.status(400).send('認証コードがありません。最初からやり直してください。');
    }

    try {
      const tokenRes = await fetch('https://discord.com/api/oauth2/token', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({
          client_id: config.clientId,
          client_secret: config.clientSecret,
          grant_type: 'authorization_code',
          code,
          redirect_uri: config.redirectUri,
        }),
      });

      if (!tokenRes.ok) {
        const errText = await tokenRes.text();
        console.error('[oauth] token exchange failed:', errText);
        return res.status(400).send('認証に失敗しました。もう一度お試しください。');
      }

      const tokenData = await tokenRes.json();

      const userRes = await fetch('https://discord.com/api/users/@me', {
        headers: { Authorization: `Bearer ${tokenData.access_token}` },
      });
      if (!userRes.ok) {
        console.error('[oauth] user fetch failed:', userRes.status);
        return res.status(400).send('認証に失敗しました。もう一度お試しください。');
      }
      const user = await userRes.json();
      if (!user.id) {
        return res.status(400).send('認証に失敗しました。もう一度お試しください。');
      }

      // セッション固定対策: ログイン成立時にセッションIDを振り直す
      req.session.regenerate((err) => {
        if (err) {
          console.error('[oauth] session regenerate failed:', err);
          return res.status(500).send('認証中にエラーが発生しました。');
        }
        req.session.discordUser = { id: user.id, username: user.username };
        res.redirect('/quiz');
      });
    } catch (e) {
      console.error('[oauth] error:', e);
      res.status(500).send('認証中にエラーが発生しました。');
    }
  });

  // ---- クイズ表示 ----
  app.get('/quiz', requireLogin, quizViewLimiter, async (req, res) => {
    try {
      const discordId = req.session.discordUser.id;

      // 1. ギルドメンバーであること・ロール状態を確認する（fail-closed）
      const state = await checkMemberState(req, res);
      if (!state) return;

      // 2. ロールを持っていない場合、DBレコードを確認する
      let member = db.getMember(discordId);

      // DBにいない（ロールを外されて再認証になった人や、DBがリセットされた人）場合は今参加した扱いとしてDB登録！
      if (!member) {
        const guildId = config.guildId || '';
        db.upsertJoin(discordId, guildId, req.session.discordUser.username);
        member = db.getMember(discordId);
      }

      // 3. クールタイム中か確認
      const now = Date.now();
      if (member.cooldown_until && member.cooldown_until > now) {
        const remainingSec = Math.ceil((member.cooldown_until - now) / 1000);
        return res.render('wait', { remainingSec });
      }

      let questionIds = [];
      if (member.assigned_questions) {
        try {
          questionIds = JSON.parse(member.assigned_questions);
        } catch (e) {
          questionIds = [];
        }
      }

      let questions = questionIds.length > 0 ? getQuestionsByIds(questionIds) : [];

      // 出題済みIDが問題ファイルから消えている等で数が合わない場合は再出題する
      if (questions.length !== questionIds.length || questions.length === 0) {
        const selected = pickRandomQuestions(Number(config.quizQuestionCount) || 3);
        if (selected.length === 0) {
          return res.status(503).send('現在クイズを利用できません。しばらくしてから再度お試しください。');
        }
        questionIds = selected.map((q) => q.id);
        db.setAssignedQuestions(discordId, questionIds); // ★ DBに永続化！
        questions = selected;
      }

      // 選択肢をセッションごとにシャッフルし、正解位置はサーバー側でのみ保持する
      const orders = {};
      const viewQuestions = questions.map((q) => {
        const shuffled = shuffleChoices(q);
        orders[q.id] = shuffled.order;
        return { id: q.id, question: q.question, choices: shuffled.choices };
      });

      const quizNonce = crypto.randomBytes(16).toString('hex');
      const quizOrders = req.session.quizOrders || {};
      // 期限切れを掃除し、保持件数を上限に収める
      for (const [nonce, entry] of Object.entries(quizOrders)) {
        if (!entry || now - entry.issuedAt > QUIZ_ORDER_TTL_MS) delete quizOrders[nonce];
      }
      quizOrders[quizNonce] = { questionIds, orders, issuedAt: now };
      const nonces = Object.keys(quizOrders);
      while (nonces.length > MAX_QUIZ_ORDERS) {
        delete quizOrders[nonces.shift()];
      }
      req.session.quizOrders = quizOrders;

      res.render('quiz', {
        questions: viewQuestions,
        csrfToken: csrfToken(req),
        quizNonce,
      });
    } catch (e) {
      console.error('[quiz] error:', e);
      res.status(500).send('エラーが発生しました。しばらくしてから再度お試しください。');
    }
  });

  // ---- クイズ採点 ----
  app.post('/quiz/submit', requireLogin, submitLimiter, verifyCsrf, async (req, res) => {
    try {
      const discordId = req.session.discordUser.id;

      // 採点前にロール状態を再確認する（状態が変わっていたら突破させない）
      const state = await checkMemberState(req, res);
      if (!state) return;

      const member = db.getMember(discordId);
      if (!member) return res.redirect('/quiz');

      let questionIds = [];
      if (member.assigned_questions) {
        try { questionIds = JSON.parse(member.assigned_questions); } catch (e) {}
      }
      if (questionIds.length === 0) return res.redirect('/quiz');

      const questions = getQuestionsByIds(questionIds);
      // 出題IDと採点対象が一致しない（問題が消えた等）場合は全問正解にせず再出題へ
      if (questions.length !== questionIds.length || questions.length === 0) {
        db.setAssignedQuestions(discordId, null);
        return res.redirect('/quiz');
      }

      // 表示時のシャッフル順をセッションから引く。無ければ採点せず再表示へ
      const nonce = req.body._quizNonce;
      const entry = nonce && req.session.quizOrders
        ? req.session.quizOrders[nonce]
        : null;
      if (!entry
        || Date.now() - entry.issuedAt > QUIZ_ORDER_TTL_MS
        || JSON.stringify(entry.questionIds) !== JSON.stringify(questionIds)) {
        return res.redirect('/quiz');
      }
      delete req.session.quizOrders[nonce];

      const allCorrect = questions.every((q) => isCorrectAnswer(q, entry.orders[q.id], req.body[q.id]));

      db.setAssignedQuestions(discordId, null);

      if (allCorrect) {
        req.session.quizPassed = true;
        req.session.quizPassedAt = Date.now();
        return res.redirect('/captcha');
      }

      // 不正解: クールタイム付与 + 連続不正解カウント
      const cooldownMs = (Number(config.cooldownMinutes) || 1) * 60 * 1000;
      db.setCooldown(discordId, Date.now() + cooldownMs);
      const streak = db.incrementWrongStreak(discordId);

      const maxStreak = Number(config.maxWrongStreak) || 3;
      if (streak >= maxStreak) {
        try {
          await discordActions.grantUnverifiedRole(discordId);
          db.deleteMember(discordId);
        } catch (e) {
          console.error('[quiz] 非認証ロール付与に失敗:', e.message);
        }
        return res.render('blocked', {
          reason: `クイズに${maxStreak}回連続で不正解だったため、非認証ロールが付与されました。再挑戦するには一度サーバーから退出し、再度参加してください。`,
        });
      }

      res.render('fail', {
        cooldownMinutes: Number(config.cooldownMinutes) || 1,
        streak,
        maxStreak,
      });
    } catch (e) {
      console.error('[quiz-submit] error:', e);
      res.status(500).send('エラーが発生しました。しばらくしてから再度お試しください。');
    }
  });

  // ---- Turnstile表示 ----
  app.get('/captcha', requireLogin, (req, res) => {
    if (!quizPassedValid(req)) return res.redirect('/quiz');
    res.render('captcha', { siteKey: config.turnstileSiteKey, csrfToken: csrfToken(req) });
  });

  // ---- Turnstile検証 → ロール付与 ----
  app.post('/captcha/verify', requireLogin, verifyLimiter, verifyCsrf, async (req, res) => {
    if (!quizPassedValid(req)) return res.redirect('/quiz');

    // 最終検証でもロール状態を再確認する（状態が変わっていたら突破させない）
    const state = await checkMemberState(req, res);
    if (!state) return;

    const discordId = req.session.discordUser.id;
    // クイズ合格の根拠となったDBレコードが消えている場合は最初からやり直し
    if (!db.getMember(discordId)) {
      clearQuizPassed(req);
      return res.redirect('/quiz');
    }

    // 1. Cloudflare Turnstile から渡されるトークンを取得
    const token = req.body['cf-turnstile-response'];
    if (!token) {
      return res.render('captcha', {
        siteKey: config.turnstileSiteKey,
        csrfToken: csrfToken(req),
        error: '認証チェックを完了してください。',
      });
    }

    try {
      // 2. Cloudflare の siteverify エンドポイントへ検証リクエスト
      const verifyRes = await fetch('https://challenges.cloudflare.com/turnstile/v0/siteverify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({
          secret: config.turnstileSecretKey,
          response: token,
          remoteip: req.ip,
        }),
      });
      const verifyData = await verifyRes.json();

      // 3. 検証失敗時の処理
      if (!verifyData.success) {
        return res.render('captcha', {
          siteKey: config.turnstileSiteKey,
          csrfToken: csrfToken(req),
          error: 'Turnstileの検証に失敗しました。もう一度お試しください。',
        });
      }

      // 4. 検証成功：Discordロール付与とDB更新
      await grantVerifiedRole(discordId);
      db.deleteMember(discordId);
      clearQuizPassed(req);

      res.render('success', { alreadyVerified: false });
    } catch (e) {
      console.error('[captcha] error:', e);
      res.status(500).send('検証中にエラーが発生しました。しばらくしてから再度お試しください。');
    }
  });

  return app;
}


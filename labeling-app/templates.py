"""ラベリング画面の HTML/CSS/JS（従来の INDEX_HTML そのまま）。"""

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>教師データ入力 - NENELoBo</title>
<style>
  /* 色味はダッシュボード（nenelobo.wamom.f5.si）と共通 */
  :root {
    --bg: #f2f3f7; --surface: #ffffff; --surface-2: #eef0f5;
    --text: #1c1e26; --muted: #5b6070; --border: #d8dbe4;
    --accent: #5865f2; --accent-hover: #4752c4;
    --ok-bg: #e6f4ea; --ok-text: #1e6b34;
    --warn-bg: #fff4e0; --warn-text: #8a5a00;
    color-scheme: light;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      --bg: #16171d; --surface: #21232d; --surface-2: #2a2d3a;
      --text: #eceef4; --muted: #a6abbd; --border: #383c4d;
      --accent: #6b78ff; --accent-hover: #7d89ff;
      --ok-bg: #1d3325; --ok-text: #8fd6a4;
      --warn-bg: #3a2f1a; --warn-text: #f2c979;
      color-scheme: dark;
    }
  }
  :root[data-theme="dark"] {
    --bg: #16171d; --surface: #21232d; --surface-2: #2a2d3a;
    --text: #eceef4; --muted: #a6abbd; --border: #383c4d;
    --accent: #6b78ff; --accent-hover: #7d89ff;
    --ok-bg: #1d3325; --ok-text: #8fd6a4;
    --warn-bg: #3a2f1a; --warn-text: #f2c979;
    color-scheme: dark;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    font-family: sans-serif; margin: 0; background: var(--bg); color: var(--text);
    display: flex; flex-direction: column; height: 100dvh; overflow: hidden;
  }
  header {
    display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
    padding: 8px 14px; background: var(--surface); border-bottom: 1px solid var(--border);
  }
  header h1 { font-size: 16px; margin: 0; white-space: nowrap; }
  #progress {
    font-weight: bold; font-size: 13px;
    display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 8px;
  }
  #progress .progress-sub {
    font-weight: normal; font-size: 12px; color: var(--muted);
  }
  #stats {
    display: none; flex-basis: 100%; font-size: 12px; color: var(--muted);
    background: var(--surface-2); border-radius: 6px; padding: 6px 10px;
  }
  #stats.open { display: block; }
  .replay-controls { display: flex; gap: 6px; align-items: center; }
  .replay-controls select { padding: 5px; font-size: 13px; }
  .layout { flex: 1; min-height: 0; display: flex; gap: 10px; padding: 10px; }
  #list {
    width: 252px; flex-shrink: 0; background: var(--surface);
    border-radius: 8px; padding: 6px 8px;
    display: flex; flex-direction: column; overflow: hidden;
  }
  /* 画像一覧は上に寄せて高さを抑え、余った下をランキング枠にする */
  #listScroll { flex: 0 1 auto; max-height: 58%; overflow-y: auto; }
  #rankingBox {
    flex: 1 1 auto; min-height: 96px; overflow-y: auto;
    border-top: 1px solid var(--border); margin-top: 6px;
  }
  #list h2 { font-size: 13px; margin: 8px 4px 4px; color: var(--muted); }
  .thumb { display: flex; gap: 8px; align-items: center; padding: 4px; border-radius: 6px; cursor: pointer; }
  .thumb:hover { background: var(--surface-2); }
  .thumb.selected { background: color-mix(in srgb, var(--accent) 22%, var(--surface)); }
  .thumb img { width: 56px; height: 34px; object-fit: cover; border-radius: 4px; flex-shrink: 0; }
  .thumb .nm {
    font-size: 11px; color: var(--muted); white-space: nowrap;
    overflow: hidden; text-overflow: ellipsis; max-width: 168px;
  }
  .thumb .meta { min-width: 0; }
  #main {
    flex: 1; min-width: 0; background: var(--surface); border-radius: 8px;
    display: flex; flex-direction: column; overflow: hidden;
  }
  #empty { padding: 24px; color: var(--muted); }
  #editor { flex: 1; min-height: 0; display: flex; flex-direction: column; }
  #imageWrap {
    flex: 1; min-height: 0; background: #23232e; display: flex;
    align-items: center; justify-content: center; position: relative;
  }
  #view { max-width: 100%; max-height: 100%; object-fit: contain; cursor: zoom-in; }
  #fname {
    position: absolute; left: 8px; bottom: 6px; font-size: 11px; color: #fff;
    background: rgba(0,0,0,.55); padding: 2px 8px; border-radius: 4px;
  }
  #zoomHint {
    position: absolute; right: 8px; bottom: 6px; font-size: 11px; color: #ddd;
    background: rgba(0,0,0,.45); padding: 2px 8px; border-radius: 4px;
  }
  #rotateBtn {
    position: absolute; right: 8px; top: 6px; font-size: 12px;
    background: rgba(0,0,0,.55); color: #fff; padding: 6px 10px;
    border-radius: 6px; z-index: 2;
  }
  #view { transition: transform .2s; }
  #overlayImg { transition: transform .2s; max-width: 96vw; max-height: 96dvh; }
  #form { padding: 10px 14px 12px; border-top: 1px solid var(--border); }
  .row { display: flex; gap: 10px; align-items: flex-end; flex-wrap: wrap; }
  .field { display: flex; flex-direction: column; gap: 3px; }
  .field.grow { flex: 2; min-width: 180px; }
  .field label { font-size: 12px; font-weight: bold; color: var(--muted); }
  input[type=text], input[type=date], select {
    padding: 7px 8px; font-size: 15px; border: 1px solid var(--border); border-radius: 5px;
    background: var(--surface); color: var(--text);
  }
  .field input, .field select { width: 100%; }
  .field { position: relative; }
  #titleSuggest {
    position: absolute; bottom: 100%; left: 0; right: 0; z-index: 30;
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 6px; max-height: 220px; overflow-y: auto; display: none;
    box-shadow: 0 8px 24px rgba(0,0,0,.3);
  }
  #titleSuggest.open { display: block; }
  #titleSuggest div {
    padding: 8px 10px; cursor: pointer; font-size: 14px;
    display: flex; justify-content: space-between; gap: 10px;
  }
  #titleSuggest div:hover, #titleSuggest div.active { background: var(--surface-2); }
  #titleSuggest .reading { color: var(--muted); font-size: 12px; }
  .tableWrap { overflow-x: auto; max-width: 100%; }
  table { border-collapse: collapse; }
  th, td { border: 1px solid var(--border); padding: 2px 3px; font-size: 12px; text-align: center; }
  th { background: var(--surface-2); font-weight: bold; white-space: nowrap; }
  td select { min-width: 98px; padding: 5px 2px; font-size: 13px; border: none; background: transparent; color: var(--text); }
  td input { width: 62px; padding: 5px 4px; font-size: 15px; text-align: right; border: none; background: transparent; color: var(--text); }
  button { padding: 9px 16px; font-size: 14px; border: none; border-radius: 6px; cursor: pointer; }
  #save { background: var(--accent); color: #fff; }
  #confirm { background: #0a7d2c; color: #fff; }
  #confirm:disabled { background: #9db8a4; cursor: default; }
  .badge { display: inline-block; font-size: 10px; font-weight: bold; padding: 1px 6px; border-radius: 8px; margin-top: 2px; }
  .badge.pred { background: var(--warn-bg); color: var(--warn-text); }
  .badge.conf { background: var(--ok-bg); color: var(--ok-text); }
  #hint { font-size: 12px; color: var(--warn-text); }
  #progressBarWrap {
    flex: 1 1 220px; min-width: 160px; height: 14px; border-radius: 7px;
    background: var(--surface-2); overflow: hidden;
  }
  #progressBar {
    height: 100%; width: 0%; border-radius: 7px;
    background: linear-gradient(90deg, var(--accent), #0a7d2c);
    transition: width .4s ease;
  }
  .sub { background: var(--surface-2); color: var(--text); font-size: 12px; padding: 6px 10px; }
  #msg { font-size: 13px; color: var(--ok-text); font-weight: bold; }
  #overlay {
    position: fixed; inset: 0; background: rgba(10,10,16,.94); z-index: 50;
    display: none; align-items: center; justify-content: center; cursor: zoom-out;
  }
  #busy {
    position: fixed; inset: 0; background: rgba(10,10,16,.45); z-index: 60;
    display: none; align-items: center; justify-content: center;
  }
  #busy.open { display: flex; }
  #busyBox {
    background: var(--surface); color: var(--text); border-radius: 10px;
    padding: 18px 28px; font-size: 15px; font-weight: bold;
    display: flex; align-items: center; gap: 12px;
    box-shadow: 0 8px 30px rgba(0,0,0,.35);
  }
  .spinner {
    width: 20px; height: 20px; border-radius: 50%;
    border: 3px solid var(--surface-2); border-top-color: var(--accent);
    animation: spin .8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  #bulkPanel {
    position: fixed; inset: 0; z-index: 55; background: var(--bg);
    display: none; flex-direction: column; padding: 12px;
  }
  #bulkPanel.open { display: flex; }
  #bulkHead {
    display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
    padding-bottom: 10px;
  }
  #bulkSubmit { background: var(--accent); color: #fff; }
  #bulkGrid {
    flex: 1; overflow-y: auto; display: grid; gap: 8px;
    grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
    align-content: start;
  }
  .bulkItem {
    border: 3px solid transparent; border-radius: 8px; cursor: pointer;
    background: var(--surface); padding: 4px; position: relative;
  }
  .bulkItem img { width: 100%; height: 84px; object-fit: cover; border-radius: 4px; }
  .bulkItem .nm { font-size: 11px; color: var(--muted); }
  .bulkItem.selected { border-color: var(--accent); }
  .bulkItem.selected::after {
    content: "✓"; position: absolute; top: 6px; right: 8px;
    background: var(--accent); color: #fff; border-radius: 50%;
    width: 22px; height: 22px; text-align: center; line-height: 22px;
    font-weight: bold;
  }
  /* 入力済み検索・最近の編集パネル */
  #searchPanel {
    display: none; flex-direction: column; gap: 6px;
    min-height: 0; overflow: hidden;
  }
  #list.search-open #searchPanel { display: flex; flex: 1 1 auto; }
  #list.search-open #listScroll, #list.search-open #rankingBox { display: none; }
  #searchHead {
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
  }
  #searchHead h2 { margin: 2px 4px; }
  #searchControls {
    display: flex; flex-direction: column; gap: 6px; padding: 0 2px 6px;
    border-bottom: 1px solid var(--border);
  }
  #searchControls input[type=date] { width: 100%; font-size: 13px; padding: 5px 6px; }
  #searchBtns { display: flex; gap: 4px; flex-wrap: wrap; }
  #searchBtns button { flex: 1 1 auto; padding: 6px 8px; font-size: 12px; }
  #searchRun { background: var(--accent); color: #fff; }
  #searchBody { flex: 1 1 auto; min-height: 0; overflow-y: auto; }
  .search-sub {
    font-size: 11px; color: var(--muted); padding: 2px 4px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  /* PERFECT/MISS 入れ替え確認ダイアログ */
  #boxOrderDialog {
    position: fixed; inset: 0; background: rgba(10,10,16,.55); z-index: 70;
    display: none; align-items: center; justify-content: center; padding: 14px;
  }
  #boxOrderDialog.open { display: flex; }
  #boxOrderCard {
    background: var(--surface); color: var(--text);
    border: 1px solid var(--border); border-radius: 10px;
    padding: 16px 18px; max-width: 360px; width: 100%;
    box-shadow: 0 10px 30px rgba(0,0,0,.35);
  }
  #boxOrderMsg { font-size: 14px; font-weight: bold; line-height: 1.5; }
  #boxOrderActions {
    display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px;
  }
  #boxOrderActions button { flex: 1 1 auto; font-size: 13px; padding: 8px 12px; }
  #boxOrderSwap { background: var(--accent); color: #fff; }
  #overlay img { max-width: 100%; max-height: 100%; object-fit: contain; }
  /* 座標入力: 画像の表示矩形に重ねるレイヤー。矩形は%配置なので
     表示サイズが変わっても正規化座標のままズレない */
  #boxLayer {
    position: absolute; display: none; touch-action: none;
    cursor: crosshair; z-index: 3;
  }
  #boxLayer.open { display: block; }
  .labelBox {
    position: absolute; border: 2px solid; border-radius: 2px;
    cursor: move; touch-action: none;
  }
  .labelBox.perfect { border-color: #ffb020; background: rgba(255,176,32,.14); }
  .labelBox.miss { border-color: #ff5c7a; background: rgba(255,92,122,.14); }
  .labelBox.selected { outline: 2px solid #fff; outline-offset: 1px; }
  .labelBox .boxTag {
    position: absolute; left: -2px; top: -18px; font-size: 10px;
    font-weight: bold; color: #fff; padding: 1px 5px; border-radius: 3px;
    pointer-events: none; white-space: nowrap;
  }
  .labelBox.perfect .boxTag { background: #b97a00; }
  .labelBox.miss .boxTag { background: #c22e4a; }
  .labelBox .boxHandle {
    position: absolute; right: -9px; bottom: -9px; width: 18px; height: 18px;
    border-radius: 50%; background: #fff; border: 2px solid var(--accent);
    cursor: nwse-resize; touch-action: none;
  }
  #boxPanel {
    display: none; margin-top: 10px; padding: 8px 10px;
    background: var(--surface-2); border-radius: 8px;
  }
  #boxPanel.open { display: block; }
  #boxPanel .row { align-items: center; }
  #boxPanel button { min-height: 40px; }
  .boxClassBtn.active-perfect { background: #b97a00; color: #fff; }
  .boxClassBtn.active-miss { background: #c22e4a; color: #fff; }
  #boxStatus { font-size: 12px; color: var(--muted); }
  #boxDraftSummary { font-size: 12px; color: var(--muted); }
  .boxShortcuts {
    display: flex; flex-wrap: wrap; gap: 4px 12px;
    font-size: 11px; color: var(--muted); margin-top: 4px;
  }
  #saveBoxes { background: var(--accent); color: #fff; }
  /* 座標入力中は全幅で通常フォームを畳み、空いた縦スペースを画像表示に回す */
  body.box-mode #form > .row { display: none; }
  body.box-mode #form { padding: 8px 12px; flex-shrink: 0; }
  body.box-mode #boxPanel { margin-top: 0; }
  body.box-mode #imageWrap { flex: 1 1 auto; min-height: 0; }
  @media (max-width: 760px) {
    .layout { flex-direction: column; padding: 6px; gap: 6px; }
    /* 作業画面を先に出し、キュー・ランキングは下へ回す */
    #main { order: -1; }
    #list { width: auto; flex-shrink: 0; }
    #list.search-open { order: -2; max-height: 62dvh; }
    #listScroll { max-height: 176px; }
    #rankingBox { max-height: 168px; min-height: 0; }
    #pending { display: flex; gap: 6px; overflow-x: auto; padding-bottom: 4px; }
    #pending .thumb {
      flex-direction: column; align-items: stretch; width: 112px;
      flex-shrink: 0; padding: 4px;
    }
    #pending .thumb img { width: 100%; height: 56px; }
    #pending .thumb .nm { max-width: 104px; }
    #imageWrap { min-height: 26dvh; }
    #form { padding: 8px 10px 10px; }
    .field.grow { min-width: 0; flex-basis: 100%; }
    /* 判定数テーブルを画面幅に収める（列幅を割合で固定） */
    #players { width: 100%; table-layout: fixed; }
    #players th {
      font-size: 10px; padding: 2px 0; overflow: hidden;
      text-overflow: ellipsis;
    }
    #players th:nth-child(1) { width: 8%; font-size: 9px; }
    #players th:nth-child(2) { width: 20%; }
    #players th:nth-child(3) { width: 16%; }
    #players th:nth-child(n+4):nth-child(-n+7) { width: 12.5%; }
    #players th:nth-child(8) { width: 6%; }
    #players td { padding: 1px; overflow: hidden; }
    #players td button { padding: 4px 2px; width: 100%; font-size: 12px; }
    #fname {
      max-width: 64%; white-space: nowrap; overflow: hidden;
      text-overflow: ellipsis;
    }
    #zoomHint { font-size: 10px; padding: 2px 6px; }
    #progress { white-space: normal; font-size: 13px; }
    #players td select { min-width: 0; width: 100%; font-size: 12px; padding: 5px 0; }
    #players td input {
      width: 100%; min-width: 0; padding: 5px 1px; font-size: 13px;
      box-sizing: border-box;
    }
    /* 数値スピナーが4桁表示を圧迫するためスマホでは消す */
    #players td input::-webkit-outer-spin-button,
    #players td input::-webkit-inner-spin-button {
      -webkit-appearance: none; margin: 0;
    }
    #players td input[type=number] { -moz-appearance: textfield; }
    button { padding: 10px 14px; }
    /* 座標入力中はスマホ幅でも画像と座標パネルを扱いやすくする。
       ヘッダー＋画像＋パネル＋リストが1画面に収まらないため、
       座標モードだけ全体スクロールにしてパネルへ届くようにする */
    body.box-mode { height: auto; min-height: 100dvh; overflow: auto; }
    body.box-mode .layout { flex: none; }
    body.box-mode #main { overflow: visible; flex: none; }
    body.box-mode #editor { flex: none; }
    body.box-mode #imageWrap { min-height: 44dvh; flex: none; }
    body.box-mode #form { padding: 6px 8px; }
    body.box-mode #boxPanel { padding: 6px 8px; }
    body.box-mode #boxPanel .row { gap: 6px; }
  }
  /* スマホ横画面: 高さが足りず画像が潰れるため、全体をスクロール可能に */
  @media (orientation: landscape) and (max-height: 560px) {
    body { height: auto; min-height: 100dvh; overflow: auto; }
    .layout { flex: none; }
    #main { overflow: visible; }
    #imageWrap { min-height: 52dvh; flex: none; }
    body.box-mode #imageWrap { min-height: 60dvh; flex: none; }
    #list { max-height: 92dvh; }
    header { padding: 4px 10px; }
    #form { padding: 6px 10px 8px; }
  }
</style>
</head>
<body>
<header>
  <h1>教師データ入力</h1>
  <div id="headerRanking" style="display:none;font-size:12px;color:var(--muted)"></div>
  <div id="progress">読み込み中…</div>
  <div id="progressBarWrap"><div id="progressBar"></div></div>
  <div id="whoami" style="font-size:12px;color:var(--muted)"></div>
  <button class="sub" id="themeToggle" type="button">テーマ</button>
  <button class="sub" id="bulkReportBtn" type="button">一括申告</button>
  <button class="sub" id="boxModeBtn" type="button">座標入力</button>
  <button class="sub" id="searchToggle" type="button">入力済み検索</button>
  <button class="sub" id="orderToggle" type="button">新しい順で進める</button>
  <button class="sub" id="statsToggle" type="button">精度</button>
  <button class="sub" id="statsCopy" type="button">精度をコピー</button>
  <div id="stats"></div>
  <div class="replay-controls" id="replayControls">
    <select id="replayLimit" title="リプレイ件数（手入力ラベル優先）">
      <option value="50" selected>50件・手入力優先</option>
      <option value="100">100件・手入力優先</option>
      <option value="500">全件</option>
    </select>
    <button class="sub" id="replay" type="button">現在のコードで再計測（リプレイ）</button>
  </div>
</header>
<div class="layout">
  <div id="list">
    <div id="searchPanel">
      <div id="searchHead">
        <h2>入力済み検索</h2>
        <button class="sub" id="searchClose" type="button">閉じる</button>
      </div>
      <div id="searchControls">
        <input type="date" id="searchDate">
        <div id="searchBtns">
          <button class="sub" id="searchPrevDay" type="button">前日</button>
          <button class="sub" id="searchNextDay" type="button">翌日</button>
          <button id="searchRun" type="button">検索</button>
        </div>
      </div>
      <div id="searchBody">
        <div id="searchSummary" class="search-sub"></div>
        <div id="searchResults"></div>
        <h2>最近の編集</h2>
        <div id="historyList"></div>
      </div>
    </div>
    <div id="listScroll">
      <h2 id="pendingTitle">未入力</h2>
      <div id="pending"></div>
      <h2 id="doneTitle">入力済み</h2>
      <div id="done"></div>
      <h2>リザルトでない申告</h2>
      <div id="notResult"></div>
      <h2 id="discardedTitle" style="cursor:pointer">対象外（クリックで表示）</h2>
      <div id="discarded" style="display:none"></div>
    </div>
    <div id="rankingBox">
      <h2>貢献ランキング（随時更新）</h2>
      <div id="ranking" style="font-size:12px;color:var(--muted);padding:0 4px"></div>
    </div>
  </div>
  <div id="main">
    <div id="empty">左のリストから画像を選んでね</div>
    <div id="editor" style="display:none">
      <div id="imageWrap">
        <img id="view" alt="">
        <div id="boxLayer"></div>
        <div id="fname"></div>
        <div id="zoomHint">クリックで拡大</div>
        <button id="rotateBtn" type="button" title="画像を90度回転">⟳ 回転</button>
      </div>
      <div id="form">
        <div class="row">
          <div class="field grow">
            <label>曲名</label>
            <input type="text" id="song_title" placeholder="曲名（ひらがな読みでも検索可）" autocomplete="off">
            <div id="titleSuggest"></div>
            <div id="comboRef" style="font-size:12px;color:var(--muted);min-height:16px"></div>
            <label>譜面種別</label>
            <select id="chart_type">
              <option value="unknown">不明</option>
              <option value="official">公式譜面</option>
              <option value="custom">創作譜面</option>
            </select>
            <div id="chartTypeHint" style="font-size:12px;color:var(--muted)"></div>
          </div>
          <div class="field">
            <label>判定数（難易度はプレイヤーごと）</label>
            <div class="tableWrap">
            <table id="players">
              <thead><tr><th>Player</th><th>難易度</th><th>PERFECT</th><th>GREAT</th><th>GOOD</th><th>BAD</th><th>MISS</th><th></th></tr></thead>
              <tbody></tbody>
            </table>
            </div>
          </div>
          <button class="sub" id="addPlayer" type="button">＋ プレイヤー追加</button>
        </div>
        <div class="row" style="margin-top:10px; align-items:center;">
          <button id="confirm" type="button" style="display:none">✓ 予測のまま確定</button>
          <button id="save" type="button">保存して次へ</button>
          <button class="sub" id="skip" type="button">スキップ</button>
          <button class="sub" id="notResultBtn" type="button">リザルトでないと申告</button>
          <button class="sub" id="unlabel" type="button">ラベルを消す</button>
          <button class="sub" id="discard" type="button">リザルトじゃない（対象外）</button>
          <span id="hint" style="display:none"></span>
          <span id="msg"></span>
        </div>
        <div id="boxPanel">
          <div class="row">
            <b style="font-size:13px">PERFECT / MISS の範囲</b>
            <button class="sub boxClassBtn" id="boxClassPerfect" type="button">PERFECT</button>
            <button class="sub boxClassBtn" id="boxClassMiss" type="button">MISS</button>
            <button class="sub" id="boxDelete" type="button">選択を削除</button>
            <button id="saveBoxes" type="button">座標を保存して次へ</button>
            <span id="boxStatus"></span>
            <span id="boxDraftSummary"></span>
          </div>
          <div style="font-size:12px;color:var(--muted);margin-top:4px">
            画像をドラッグで範囲指定。矩形はドラッグで移動、右下の丸でサイズ変更。
          </div>
          <div class="boxShortcuts">
            <span>Tab/P/M: クラス切替</span>
            <span>Enter: 保存して次へ</span>
            <span>N: スキップ</span>
            <span>Del: 削除</span>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>
<div id="overlay"><img id="overlayImg" alt=""></div>
<div id="busy"><div id="busyBox"><div class="spinner"></div>通信中…</div></div>
<div id="bulkPanel">
  <div id="bulkHead">
    <b id="bulkTitle">リザルトでないものを一括選択</b>
    <span id="bulkCount"></span>
    <button class="sub" id="bulkClose" type="button">閉じる</button>
    <button id="bulkSubmit" type="button">選択したものを申告</button>
  </div>
  <div id="bulkGrid"></div>
</div>
<div id="boxOrderDialog" role="dialog" aria-modal="true" aria-labelledby="boxOrderMsg">
  <div id="boxOrderCard">
    <div id="boxOrderMsg">PERFECTがMISSより下にあります。入れ替わっていませんか？</div>
    <div id="boxOrderActions">
      <button id="boxOrderSwap" type="button">入れ替えて保存</button>
      <button class="sub" id="boxOrderKeep" type="button">このまま保存</button>
      <button class="sub" id="boxOrderCancel" type="button">戻って直す</button>
    </div>
  </div>
</div>
<script>
// テーマ: 既定はOS設定、ボタンで切替えて保存する
try {
  const savedTheme = localStorage.getItem('labeling-theme');
  if (savedTheme) document.documentElement.dataset.theme = savedTheme;
} catch (e) {}
document.getElementById('themeToggle').onclick = () => {
  const root = document.documentElement;
  const dark = root.dataset.theme === 'dark'
    || (!root.dataset.theme
        && matchMedia('(prefers-color-scheme: dark)').matches);
  root.dataset.theme = dark ? 'light' : 'dark';
  try { localStorage.setItem('labeling-theme', root.dataset.theme); } catch (e) {}
};
let rotation = 0;
let boxScale = 1;
function applyRotation() {
  const view = document.getElementById('view');
  const wrap = document.getElementById('imageWrap');
  let scale = 1;
  if (rotation % 180 !== 0 && view.naturalWidth && view.naturalHeight) {
    const ratio = view.naturalWidth / view.naturalHeight;
    const wrapRatio = wrap.clientWidth / Math.max(1, wrap.clientHeight);
    scale = Math.min(1, wrapRatio / ratio, ratio / wrapRatio) ** 0.5;
    scale = Math.min(1, scale * 1.4);
  }
  boxScale = scale;
  view.style.transform = `rotate(${rotation}deg) scale(${scale})`;
  // 矩形レイヤーも画像と一緒に回す（座標は原画像基準のまま）
  const layer = document.getElementById('boxLayer');
  if (layer) layer.style.transform = view.style.transform;
  document.getElementById('overlayImg').style.transform =
    `rotate(${rotation}deg)`;
}
document.getElementById('rotateBtn').onclick = (ev) => {
  ev.stopPropagation();
  rotation = (rotation + 90) % 360;
  applyRotation();
};
let current = null;
let baseVersion = null;
let myRole = 'owner';
let queueItems = [];
let queueOrder = localStorage.getItem('labelingQueueOrder') || 'default';
// 座標入力モード: キューが座標未入力優先（不一致・例外レイアウト先行）に
// 切り替わり、画像上に矩形レイヤーが出る。対象は通常入力済みの画像だけ。
let boxMode = false;
let labelBoxes = [];        // 編集中の矩形（原画像正規化座標）
let boxBaseVersion = null;
let boxDraft = null;        // 自動生成の下書き（あれば）
let boxDraftCount = null;   // 座標未入力キュー内の下書きあり件数
let boxSavedSource = null;  // 保存済みの source
let boxSavedDraftOrigin = null; // 保存済みの下書き由来（あれば）
let selectedBox = -1;
let drawClass = 'PERFECT';
let boxOrderWarnIgnoredFor = null;
let boxOrderResolver = null;
let searchOpen = false;
let searchLoadedOnce = false;
function queueUrl() {
  if (boxMode) return '/api/boxes-queue?limit=100';
  return '/api/queue?limit=100' +
    (queueOrder === 'newest' ? '&order=newest' : '');
}
function syncOrderToggle() {
  document.getElementById('orderToggle').textContent =
    queueOrder === 'newest' ? '現行の順番に戻す' : '新しい順で進める';
}
// dashboard 配下（/labeling/）でも直接アクセスでも動くよう相対化する
const BASE = location.pathname.startsWith('/labeling/') ? '/labeling/' : '/';
let csrfToken = '';
async function loadCsrf() {
  if (BASE === '/') return;
  try {
    const r = await fetch(BASE + 'csrf-token');
    if (r.ok) csrfToken = (await r.json()).csrf_token || '';
  } catch (e) { /* CSRF 取得失敗時は書き込みでエラーになる */ }
}
async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (opts.method && opts.method !== 'GET' && csrfToken) {
    headers['X-CSRF-Token'] = csrfToken;
  }
  return fetch(BASE + path.replace(/^\//, ''), Object.assign({}, opts, { headers }));
}
const KEYS = ['perfect','great','good','bad','miss'];
const DIFFS = ['EASY','NORMAL','HARD','EXPERT','MASTER','APPEND'];
let prefilled = false;

// ファイル名先頭の投稿日時（YYYY-MM-DDTHH-MM-...）を短く表示する
function displayDate(name) {
  const m = String(name).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2})-(\d{2})/);
  return m ? `${m[1]}/${m[2]}/${m[3]} ${m[4]}:${m[5]}` : name;
}
function draftLabel(origin) {
  if (origin === 'exact') return '下書き（完全一致）';
  if (origin === 'mismatch') return '下書き（要確認）';
  return '下書きあり';
}
function boxesDraftBreakdown(data) {
  const by = (data && data.boxes_draft_by_origin) || {};
  const parts = [];
  if (by.exact) parts.push(`完全一致 ${by.exact}`);
  if (by.mismatch) parts.push(`要確認 ${by.mismatch}`);
  if (by.unknown) parts.push(`その他 ${by.unknown}`);
  return parts.length ? `［${parts.join('・')}］` : '';
}
function badge(i) {
  if (boxMode && Array.isArray(i.reasons)) {
    const tags = i.reasons.concat(i.has_draft ? [draftLabel(i.draft_origin)] : []);
    return tags.map(t => `<span class="badge pred">${t}</span>`).join(' ');
  }
  if (i.has_boxes) return '<span class="badge conf">座標済</span>';
  if (i.labeled && i.source === 'ocr-confirmed') return '<span class="badge conf">予測で確定</span>';
  if (!i.labeled && i.has_prediction) return '<span class="badge pred">予測あり</span>';
  return '';
}

let titleList = [];
function normalizeSearch(s) {
  return (s || '').toLowerCase()
    .replace(/[ァ-ヶ]/g, c => String.fromCharCode(c.charCodeAt(0) - 0x60))
    .replace(/[\s・!！?？.,、。'’"“”\-ー〜~]/g, '');
}
async function loadTitles() {
  const data = await (await api('/api/titles')).json();
  const titles = Array.isArray(data) ? data : (data.titles || []);
  titleList = titles.map(t => typeof t === 'string'
    ? { title: t, reading: '' } : t);
}
function setupTitleSuggest() {
  const input = document.getElementById('song_title');
  const box = document.getElementById('titleSuggest');
  let active = -1;
  function render() {
    const q = normalizeSearch(input.value);
    if (!q) { box.classList.remove('open'); return; }
    const hits = titleList.filter(t =>
      normalizeSearch(t.title).includes(q)
      || normalizeSearch(t.reading).includes(q)).slice(0, 30);
    if (!hits.length) { box.classList.remove('open'); return; }
    box.innerHTML = hits.map((t, i) =>
      `<div data-i="${i}" class="${i === active ? 'active' : ''}">`
      + `<span>${t.title}</span>`
      + (t.reading ? `<span class="reading">${t.reading}</span>` : '')
      + `</div>`).join('');
    box.classList.add('open');
    box.querySelectorAll('div[data-i]').forEach(el => {
      el.onmousedown = (ev) => {
        ev.preventDefault();
        input.value = hits[Number(el.dataset.i)].title;
        box.classList.remove('open');
        input.dispatchEvent(new Event('input'));
      };
    });
    box._hits = hits;
  }
  input.addEventListener('input', () => { active = -1; render(); });
  input.addEventListener('focus', render);
  input.addEventListener('blur', () => setTimeout(
    () => box.classList.remove('open'), 150));
  input.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') { box.classList.remove('open'); return; }
    const hits = box._hits || [];
    if (!box.classList.contains('open') || !hits.length) return;
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault();
      active = (active + (ev.key === 'ArrowDown' ? 1 : -1) + hits.length)
        % hits.length;
      render();
    } else if (ev.key === 'Enter' && active >= 0) {
      ev.preventDefault();
      input.value = hits[active].title;
      box.classList.remove('open');
    }
  });
}
setupTitleSuggest();
function updateComboRef() {
  const el = document.getElementById('comboRef');
  const title = document.getElementById('song_title').value.trim();
  const song = titleList.find(t => t.title === title);
  if (!song || !song.notes || !Object.keys(song.notes).length) {
    el.textContent = '';
    return;
  }
  const parts = [];
  document.querySelectorAll('#players tbody tr').forEach((tr, i) => {
    const diff = tr.querySelector('[data-k="difficulty"]').value;
    if (!diff || !(diff in song.notes)) return;
    const official = song.notes[diff];
    let sum = 0, filled = false;
    KEYS.forEach(k => {
      const v = tr.querySelector(`[data-k="${k}"]`).value;
      if (v !== '') { filled = true; sum += Number(v) || 0; }
    });
    let s = `P${i + 1} ${diff} 公式コンボ数 ${official}`;
    if (filled) s += sum === official ? '（合計一致）' : `（合計 ${sum}・差 ${sum - official}）`;
    parts.push(s);
  });
  el.textContent = parts.join('　');
}
document.getElementById('song_title').addEventListener('input', updateComboRef);
document.querySelector('#players tbody').addEventListener('input', updateComboRef);
document.querySelector('#players tbody').addEventListener('change', updateComboRef);
async function loadRanking() {
  try {
    const data = await (await api('/api/ranking')).json();
    const list = data.ranking || [];
    const el = document.getElementById('ranking');
    el.textContent = '';
    if (!list.length) {
      el.textContent = '（まだなし）';
    } else {
      list.slice(0, 20).forEach((r, i) => {
        const div = document.createElement('div');
        const name = r.username || r.user_id;
        const labelCount = r.label_images ?? r.images ?? 0;
        const boxesCount = r.boxes_images ?? 0;
        div.textContent =
          `${i + 1}. ${name} — ${r.images}件（通常${labelCount}・座標${boxesCount}）`;
        el.appendChild(div);
      });
    }
    const top = list.slice(0, 3)
      .map((r, i) => `${i + 1}. ${r.username || r.user_id} ${r.images}件`)
      .join(' / ');
    document.getElementById('headerRanking').textContent =
      top ? '🏆 ' + top : '';
  } catch (e) { /* ランキングは補助表示 */ }
}
async function loadNotResult() {
  try {
    const data = await (await api('/api/not-result')).json();
    document.getElementById('notResult').innerHTML = (data.items || []).slice(0, 20).map(i => `
      <div class="thumb">
        <img src="${BASE}thumbs/${encodeURIComponent(i.name)}" loading="lazy">
        <div class="meta"><div class="nm" title="${i.name}">${displayDate(i.name)}</div>
        <div class="nm">申告: ${(i.reported_by || {}).username || ''}</div>
        <button class="sub" data-unreport="${i.name}" type="button">申告を取り消す</button>
        ${myRole === 'owner' ? `<button class="sub" data-discard-reported="${i.name}" type="button">対象外へ</button>` : ''}
        </div>
      </div>`).join('') || '<div class="nm">（なし）</div>';
    document.querySelectorAll('[data-unreport]').forEach(b => b.onclick = async () => {
      await api('/api/not-result/' + encodeURIComponent(b.dataset.unreport), { method: 'DELETE' });
      refresh();
    });
    document.querySelectorAll('[data-discard-reported]').forEach(b => b.onclick = async () => {
      await api('/api/discard/' + encodeURIComponent(b.dataset.discardReported), { method: 'POST' });
      refresh();
    });
  } catch (e) { /* 申告一覧は補助表示 */ }
}
function setProgress(labeled, boxesDone, total, boxesTotal, extra = '') {
  const l = Number(labeled) || 0;
  const b = Number(boxesDone) || 0;
  const t = Number(total) || 0;
  // 座標の対象は通常入力済みだけなので分母は boxesTotal（=通常入力済み件数）
  const bt = Number(boxesTotal) || 0;
  const pct = t > 0 ? ((l / t + (bt > 0 ? b / bt : 0)) / 2 * 100) : 0;
  document.getElementById('progressBar').style.width = pct.toFixed(1) + '%';
  const el = document.getElementById('progress');
  el.textContent = '';
  const main = document.createElement('span');
  main.textContent = `総合進捗: ${pct.toFixed(1)}%`;
  el.appendChild(main);
  const detail = document.createElement('span');
  detail.className = 'progress-sub';
  detail.textContent = `（通常 ${l}/${t}件・座標 ${b}/${bt}件）`;
  el.appendChild(detail);
  if (extra) {
    const ex = document.createElement('span');
    ex.className = 'progress-sub';
    ex.textContent = extra;
    el.appendChild(ex);
  }
}
async function refresh(opts = {}) {
  // ランキングは残量・進捗と同じタイミングで更新する。サーバー側は
  // 監査ログの追記分だけを集計するので、保存直後のlight更新でも軽い。
  // 申告・対象外・精度評価は重いので通常更新だけに回す。
  loadRanking();
  if (!opts.light) {
    loadNotResult();
  }
  if (myRole === 'owner') {
    document.getElementById('bulkReportBtn').textContent = '申告確認';
  }
  if (myRole !== 'owner') {
    // member は優先キュー中心。オーナー専用一覧・評価は出さない
    const data = await (await api(queueUrl())).json();
    queueItems = data.queue || [];
    if (boxMode) {
      boxDraftCount = data.boxes_draft || 0;
      setProgress(data.labeled || 0, data.boxes_done || 0, data.total || 0,
        data.boxes_total || 0,
        `座標未入力 ${data.queue_total} 件（下書きあり ${data.boxes_draft || 0} 件${boxesDraftBreakdown(data)}）`);
    } else {
      setProgress(data.labeled || 0, data.boxes_done || 0, data.total || 0,
        data.boxes_total || 0,
        `未入力 ${data.total_unlabeled} 件`);
    }
    // リストは非表示（開いたら先頭画像を即表示）なので描画しない。
    // サムネイル100件分の取得を初回から省ける
    return data;
  }
  const [data, queueData] = await Promise.all([
    (await api('/api/images')).json(),
    (await api(queueUrl())).json(),
  ]);
  if (boxMode) {
    boxDraftCount = queueData.boxes_draft || 0;
    setProgress(queueData.labeled ?? data.labeled ?? 0,
      queueData.boxes_done ?? data.boxes_done ?? 0,
      queueData.total || data.total || 0,
      queueData.boxes_total ?? data.boxes_total ?? 0,
      `座標未入力 ${queueData.queue_total} 件（下書きあり ${queueData.boxes_draft || 0} 件${boxesDraftBreakdown(queueData)}）`);
  } else {
    setProgress(data.labeled || 0,
      data.boxes_done ?? queueData.boxes_done ?? 0,
      data.total || 0,
      data.boxes_total ?? queueData.boxes_total ?? 0,
      `未入力 ${queueData.total_unlabeled} 件`);
  }
  queueItems = queueData.queue || [];
  const mk = (items) => items.map(i => `
    <div class="thumb ${i.name===current?'selected':''}" data-name="${i.name}" title="${i.name}">
      <img src="${BASE}thumbs/${encodeURIComponent(i.name)}" loading="lazy">
      <div><div class="nm">${displayDate(i.name)}</div>${badge(i)}</div>
    </div>`).join('') || '<div class="nm">（なし）</div>';
  // 全件を並べるとスクロール地獄になるため、未入力は優先キュー先頭100件、
  // 入力済みは直近30件だけ表示する
  const byName = Object.fromEntries(data.images.map(i => [i.name, i]));
  const pendingItems = (queueData.queue || [])
    .map(q => ({ ...(byName[q.name] || {}), ...q,
                 labeled: boxMode ? !!q.labeled : false }));
  document.getElementById('pendingTitle').textContent = boxMode
    ? `座標未入力（優先キュー ${pendingItems.length} / ${queueData.queue_total} 件）`
    : `未入力（優先キュー ${pendingItems.length} / ${queueData.queue_total} 件）`;
  document.getElementById('pending').innerHTML = mk(pendingItems);
  const doneItems = data.images.filter(i => i.labeled)
    .sort((a, b) => b.name.localeCompare(a.name)).slice(0, 30);
  document.getElementById('doneTitle').textContent =
    `入力済み（直近 ${doneItems.length} / ${data.labeled} 件）`;
  document.getElementById('done').innerHTML = mk(doneItems);
  document.querySelectorAll('#pending .thumb, #done .thumb').forEach(
    el => el.onclick = () => withBusy(() => select(el.dataset.name)));
  if (opts.light) return data;
  // 対象外は開いたときだけ取得・描画する（通信量削減）
  if (document.getElementById('discarded').style.display !== 'none') {
    await loadDiscarded();
  }
  loadStats();
  return data;
}
async function loadDiscarded() {
  const disc = await (await api('/api/discarded')).json();
  document.getElementById('discardedTitle').textContent =
    `対象外（${disc.count} 件・クリックで隠す）`;
  document.getElementById('discarded').innerHTML = disc.images.slice(-20).reverse().map(i => `
    <div class="thumb">
      <img src="${BASE}thumbs/${encodeURIComponent(i.name)}" loading="lazy">
      <div class="meta"><div class="nm" title="${i.name}">${displayDate(i.name)}</div>
      <button class="sub" data-restore="${i.name}" type="button">戻す</button></div>
    </div>`).join('') || '<div class="nm">（なし）</div>';
  document.querySelectorAll('[data-restore]').forEach(b => b.onclick = async () => {
    await api('/api/restore/' + encodeURIComponent(b.dataset.restore), { method: 'POST' });
    refresh();
  });
}
document.getElementById('discardedTitle').onclick = async () => {
  const el = document.getElementById('discarded');
  if (el.style.display === 'none') {
    el.style.display = '';
    await loadDiscarded();
  } else {
    el.style.display = 'none';
    el.innerHTML = '';
    document.getElementById('discardedTitle').textContent =
      '対象外（クリックで表示）';
  }
};
function addPlayerRow(values = {}) {
  const tbody = document.querySelector('#players tbody');
  if (tbody.rows.length >= 5) return;
  const tr = document.createElement('tr');
  // 難易度はプレイヤーごと。不明（切断・逆引き不能）は空欄で保存され null になる
  const current = String(values.difficulty ?? values.song_difficulty ?? '').toUpperCase();
  const options = ['<option value="">不明</option>']
    .concat(DIFFS.map(d => `<option value="${d}"${d === current ? ' selected' : ''}>${d}</option>`))
    .join('');
  tr.innerHTML = `<td>P${tbody.rows.length+1}</td>` +
    `<td><select data-k="difficulty">${options}</select></td>` +
    KEYS.map(k => `<td><input type="number" min="0" data-k="${k}" value="${values[k] ?? ''}"></td>`).join('') +
    `<td><button class="sub" type="button">✕</button></td>`;
  tr.querySelector('button').onclick = () => { tr.remove(); renumber(); updateComboRef(); };
  tbody.appendChild(tr);
  if (typeof updateComboRef === 'function') updateComboRef();
}
function renumber() {
  document.querySelectorAll('#players tbody tr').forEach((tr, i) => tr.cells[0].textContent = 'P' + (i+1));
}
// ---- 座標入力（PERFECT / MISS 矩形） ----
function syncBoxLayer() {
  const view = document.getElementById('view');
  const layer = document.getElementById('boxLayer');
  if (!view || !layer) return;
  // img 要素の表示矩形にレイヤーを重ねる。矩形は%配置なので
  // ウィンドウサイズが変わっても正規化座標のまま追従する
  layer.style.left = view.offsetLeft + 'px';
  layer.style.top = view.offsetTop + 'px';
  layer.style.width = view.offsetWidth + 'px';
  layer.style.height = view.offsetHeight + 'px';
}
function boxStatusText() {
  const counts = { PERFECT: 0, MISS: 0 };
  labelBoxes.forEach(b => { counts[b.class] = (counts[b.class] || 0) + 1; });
  let state = '座標未入力・下書きなし（予測が完全一致した画像だけ自動生成されます）';
  if (boxSavedSource) {
    if (boxSavedSource === 'auto-confirmed') {
      if (boxSavedDraftOrigin === 'exact') {
        state = '保存済み（下書き確定・完全一致）';
      } else if (boxSavedDraftOrigin === 'mismatch') {
        state = '保存済み（下書き確定・要確認）';
      } else {
        state = '保存済み（下書き確定）';
      }
    } else {
      state = '保存済み';
    }
  } else if (boxDraft) {
    if (boxDraft.draft_origin === 'exact') {
      state = '下書き（完全一致）・確認して保存';
    } else if (boxDraft.draft_origin === 'mismatch') {
      state = '下書き（要確認）・位置を確認して保存';
    } else {
      state = '自動生成の下書きを表示中（確認して保存）';
    }
  }
  document.getElementById('boxStatus').textContent =
    `${state} / PERFECT ${counts.PERFECT}・MISS ${counts.MISS}`;
  const draftSummary = document.getElementById('boxDraftSummary');
  if (draftSummary) {
    draftSummary.textContent = boxDraftCount === null
      ? '' : `キュー内: 下書きあり ${boxDraftCount} 件`;
  }
}
function renderBoxes() {
  const layer = document.getElementById('boxLayer');
  layer.innerHTML = labelBoxes.map((b, i) => `
    <div class="labelBox ${b.class.toLowerCase()} ${i === selectedBox ? 'selected' : ''}"
         data-box="${i}"
         style="left:${b.x0 * 100}%;top:${b.y0 * 100}%;
                width:${(b.x1 - b.x0) * 100}%;height:${(b.y1 - b.y0) * 100}%">
      <span class="boxTag">${b.class}</span>
      <span class="boxHandle" data-handle="${i}"></span>
    </div>`).join('');
  boxStatusText();
  document.getElementById('boxClassPerfect').className =
    'sub boxClassBtn' + (drawClass === 'PERFECT' ? ' active-perfect' : '');
  document.getElementById('boxClassMiss').className =
    'sub boxClassBtn' + (drawClass === 'MISS' ? ' active-miss' : '');
  syncBoxLayer();
}
async function loadBoxes(name) {
  labelBoxes = [];
  boxBaseVersion = null;
  boxDraft = null;
  boxSavedSource = null;
  boxSavedDraftOrigin = null;
  selectedBox = -1;
  try {
    const data = await (await api('/api/boxes/' + encodeURIComponent(name))).json();
    if (current !== name) return;
    boxBaseVersion = data.version ?? null;
    boxDraft = data.draft || null;
    if (data.saved && Array.isArray(data.saved.boxes)) {
      labelBoxes = data.saved.boxes;
      boxSavedSource = data.saved.source || 'manual';
      boxSavedDraftOrigin = data.saved.draft_origin || null;
    } else if (boxDraft && Array.isArray(boxDraft.boxes)) {
      labelBoxes = boxDraft.boxes.map(b => ({ ...b }));
    }
  } catch (e) { /* 座標取得失敗時は空から入力できる */ }
  renderBoxes();
}
function pointerToNormalized(ev) {
  syncBoxLayer();
  const layer = document.getElementById('boxLayer');
  const rect = layer.getBoundingClientRect();
  // 回転・拡大が掛かっていても中心からの逆回転で原画像座標に戻す
  let dx = ev.clientX - (rect.left + rect.width / 2);
  let dy = ev.clientY - (rect.top + rect.height / 2);
  const rad = -rotation * Math.PI / 180;
  const rx = dx * Math.cos(rad) - dy * Math.sin(rad);
  const ry = dx * Math.sin(rad) + dy * Math.cos(rad);
  const w = Math.max(1, layer.offsetWidth * boxScale);
  const h = Math.max(1, layer.offsetHeight * boxScale);
  return {
    x: Math.min(1, Math.max(0, 0.5 + rx / w)),
    y: Math.min(1, Math.max(0, 0.5 + ry / h)),
  };
}
let boxDrag = null;
let boxSelectedViaClick = false;
function setupBoxLayer() {
  const layer = document.getElementById('boxLayer');
  const applyBoxDrag = (ev) => {
    const b = labelBoxes[boxDrag.index];
    if (!b) return null;
    const p = pointerToNormalized(ev);
    if (boxDrag.mode === 'draw') {
      b.x0 = Math.min(boxDrag.sx, p.x); b.x1 = Math.max(boxDrag.sx, p.x);
      b.y0 = Math.min(boxDrag.sy, p.y); b.y1 = Math.max(boxDrag.sy, p.y);
    } else if (boxDrag.mode === 'move') {
      b.x0 = Math.min(1 - boxDrag.w, Math.max(0, p.x - boxDrag.dx));
      b.y0 = Math.min(1 - boxDrag.h, Math.max(0, p.y - boxDrag.dy));
      b.x1 = b.x0 + boxDrag.w; b.y1 = b.y0 + boxDrag.h;
    } else if (boxDrag.mode === 'resize') {
      b.x1 = Math.max(b.x0 + 0.002, p.x);
      b.y1 = Math.max(b.y0 + 0.002, p.y);
    }
    return b;
  };
  layer.addEventListener('pointerdown', (ev) => {
    if (!boxMode || !current) return;
    ev.preventDefault();
    layer.setPointerCapture(ev.pointerId);
    const p = pointerToNormalized(ev);
    const handle = ev.target.closest('[data-handle]');
    const boxEl = ev.target.closest('[data-box]');
    if (handle) {
      selectedBox = Number(handle.dataset.handle);
      boxSelectedViaClick = true;
      boxDrag = { mode: 'resize', index: selectedBox };
    } else if (boxEl) {
      selectedBox = Number(boxEl.dataset.box);
      boxSelectedViaClick = true;
      const b = labelBoxes[selectedBox];
      boxDrag = { mode: 'move', index: selectedBox,
                  dx: p.x - b.x0, dy: p.y - b.y0,
                  w: b.x1 - b.x0, h: b.y1 - b.y0 };
      drawClass = b.class;
    } else {
      labelBoxes.push({ class: drawClass, x0: p.x, y0: p.y, x1: p.x, y1: p.y });
      selectedBox = labelBoxes.length - 1;
      boxSelectedViaClick = false;
      boxDrag = { mode: 'draw', index: selectedBox, sx: p.x, sy: p.y };
    }
    renderBoxes();
  });
  layer.addEventListener('pointermove', (ev) => {
    if (!boxDrag) return;
    if (!applyBoxDrag(ev)) return;
    renderBoxes();
  });
  const finish = (ev) => {
    if (!boxDrag) return;
    const dragMode = boxDrag.mode;
    if (ev && ev.type === 'pointerup'
        && Number.isFinite(ev.clientX) && Number.isFinite(ev.clientY)) {
      applyBoxDrag(ev);
    }
    const b = labelBoxes[boxDrag.index];
    let discarded = false;
    // クリックだけの極小矩形は捨てる
    if (b && (b.x1 - b.x0 < 0.004 || b.y1 - b.y0 < 0.004)) {
      labelBoxes.splice(boxDrag.index, 1);
      selectedBox = -1;
      discarded = true;
    }
    // 新規描画が有効な矩形として確定したら、次に描くクラスを自動で交互切替する
    if (ev && ev.type === 'pointerup' && dragMode === 'draw' && b && !discarded) {
      drawClass = drawClass === 'PERFECT' ? 'MISS' : 'PERFECT';
    }
    boxDrag = null;
    renderBoxes();
  };
  layer.addEventListener('pointerup', finish);
  layer.addEventListener('pointercancel', finish);
  const view = document.getElementById('view');
  const imageWrap = document.getElementById('imageWrap');
  if (view) {
    view.addEventListener('load', () => {
      syncBoxLayer();
      applyRotation();
    });
  }
  window.addEventListener('resize', syncBoxLayer);
  if (typeof ResizeObserver === 'function') {
    const ro = new ResizeObserver(() => syncBoxLayer());
    if (view) ro.observe(view);
    if (imageWrap) ro.observe(imageWrap);
  }
}
function setNextDrawClass(cls) {
  drawClass = cls;
  renderBoxes();
}
function setDrawClass(cls) {
  drawClass = cls;
  // 既存矩形をクリックして選んだ直後だけ、その矩形のクラス変更として扱う。
  // 描いた直後のクラス切替は「次に描く矩形」の指定（描いた分は変えない）
  if (boxSelectedViaClick && selectedBox >= 0 && labelBoxes[selectedBox]) {
    labelBoxes[selectedBox].class = cls;
  }
  renderBoxes();
}
function findInvertedPerfectMissPairs(boxes) {
  if (!Array.isArray(boxes) || boxes.length < 2) return [];
  const meta = boxes.map((b, idx) => ({
    idx,
    cls: b.class,
    cx: (b.x0 + b.x1) / 2,
    cy: (b.y0 + b.y1) / 2,
    w: Math.max(0.001, b.x1 - b.x0),
  }));
  const perfects = meta.filter(m => m.cls === 'PERFECT');
  const misses = meta.filter(m => m.cls === 'MISS');
  if (!perfects.length || !misses.length) return [];
  const maxDx = (a, b) => Math.min(0.12, Math.max(0.03, Math.max(a.w, b.w) * 0.9));
  const uniqueNearest = (item, others) => {
    const cands = others
      .map(o => ({ o, dx: Math.abs(item.cx - o.cx) }))
      .filter(c => c.dx <= maxDx(item, c.o))
      .sort((a, b) => a.dx - b.dx);
    if (!cands.length) return null;
    if (cands.length > 1 && cands[1].dx <= cands[0].dx * 1.5 + 0.01) return null;
    return cands[0].o;
  };
  const inverted = [];
  for (const p of perfects) {
    const m = uniqueNearest(p, misses);
    if (!m) continue;
    const back = uniqueNearest(m, perfects);
    if (!back || back.idx !== p.idx) continue;
    if (p.cy > m.cy) inverted.push([p.idx, m.idx]);
  }
  return inverted;
}
function closeBoxOrderDialog(choice) {
  document.getElementById('boxOrderDialog').classList.remove('open');
  const resolve = boxOrderResolver;
  boxOrderResolver = null;
  if (resolve) resolve(choice);
}
function askBoxOrderConfirm() {
  document.getElementById('boxOrderDialog').classList.add('open');
  return new Promise(resolve => { boxOrderResolver = resolve; });
}
document.getElementById('boxOrderSwap').onclick = () => closeBoxOrderDialog('swap');
document.getElementById('boxOrderKeep').onclick = () => closeBoxOrderDialog('keep');
document.getElementById('boxOrderCancel').onclick = () => closeBoxOrderDialog('cancel');
async function saveBoxesWithCheck() {
  if (!current) return;
  if (!labelBoxes.length
      && !confirm('矩形が0件だよ。「ラベルなし」として保存していい？')) return;
  if (boxOrderWarnIgnoredFor !== current) {
    const inverted = findInvertedPerfectMissPairs(labelBoxes);
    if (inverted.length > 0) {
      const choice = await askBoxOrderConfirm();
      if (choice === 'cancel') return;
      if (choice === 'keep') {
        boxOrderWarnIgnoredFor = current;
      } else if (choice === 'swap') {
        inverted.forEach(([pIdx, mIdx]) => {
          labelBoxes[pIdx].class = 'MISS';
          labelBoxes[mIdx].class = 'PERFECT';
        });
        renderBoxes();
      }
    }
  }
  await withBusy(saveBoxes);
}
async function saveBoxes() {
  if (!current) return;
  const r = await api('/api/boxes/' + encodeURIComponent(current), {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ boxes: labelBoxes, base_version: boxBaseVersion }),
  });
  const j = await r.json();
  if (!r.ok) {
    document.getElementById('msg').textContent =
      'エラー: ' + (j.error || r.status);
    if (r.status === 409) await loadBoxes(current);
    return;
  }
  boxBaseVersion = j.version ?? boxBaseVersion;
  boxSavedSource = j.saved.source;
  boxSavedDraftOrigin = j.saved.draft_origin || null;
  document.getElementById('msg').textContent =
    j.saved.source === 'auto-confirmed'
      ? '下書きのまま座標を確定したよ' : '座標を保存したよ';
  renderBoxes();
  await goNext();
}
document.getElementById('boxClassPerfect').onclick = () => setDrawClass('PERFECT');
document.getElementById('boxClassMiss').onclick = () => setDrawClass('MISS');
document.getElementById('boxDelete').onclick = () => {
  if (selectedBox >= 0) {
    labelBoxes.splice(selectedBox, 1);
    selectedBox = -1;
    renderBoxes();
  }
};
document.getElementById('saveBoxes').onclick = () => saveBoxesWithCheck();
document.addEventListener('keydown', (ev) => {
  if (document.getElementById('boxOrderDialog').classList.contains('open')) {
    if (ev.key === 'Escape') {
      ev.preventDefault();
      closeBoxOrderDialog('cancel');
    }
    return;
  }
  if (!boxMode) return;
  if (ev.isComposing || ev.ctrlKey || ev.metaKey || ev.altKey) return;
  const active = document.activeElement;
  const tag = active ? active.tagName : '';
  if (/INPUT|SELECT|TEXTAREA/.test(tag) || (active && active.isContentEditable)) return;
  if (document.getElementById('bulkPanel').classList.contains('open')) return;
  if (ev.key === 'Tab') {
    ev.preventDefault();
    setNextDrawClass(drawClass === 'PERFECT' ? 'MISS' : 'PERFECT');
    return;
  }
  const lower = ev.key.length === 1 ? ev.key.toLowerCase() : '';
  if (lower === 'p') {
    ev.preventDefault();
    setNextDrawClass('PERFECT');
    return;
  }
  if (lower === 'm') {
    ev.preventDefault();
    setNextDrawClass('MISS');
    return;
  }
  if (ev.key === 'Enter') {
    ev.preventDefault();
    if (ev.repeat || busyDepth > 0 || !current) return;
    saveBoxesWithCheck();
    return;
  }
  if (lower === 'n') {
    ev.preventDefault();
    if (ev.repeat || busyDepth > 0 || !current) return;
    withBusy(skipCurrent);
    return;
  }
  if (ev.key === 'Delete' || ev.key === 'Backspace') {
    if (selectedBox >= 0) {
      ev.preventDefault();
      labelBoxes.splice(selectedBox, 1);
      selectedBox = -1;
      renderBoxes();
    }
  }
});
document.getElementById('boxModeBtn').onclick = () => withBusy(async () => {
  boxMode = !boxMode;
  document.body.classList.toggle('box-mode', boxMode);
  document.getElementById('boxModeBtn').textContent =
    boxMode ? '通常入力に戻る' : '座標入力';
  document.getElementById('boxPanel').classList.toggle('open', boxMode);
  document.getElementById('boxLayer').classList.toggle('open', boxMode);
  document.getElementById('zoomHint').textContent =
    boxMode ? 'ドラッグで範囲指定' : 'クリックで拡大';
  await refresh({ light: true });
  if (queueItems.length > 0
      && !queueItems.some(i => i.name === current)) {
    await select(queueItems[0].name);
  } else if (current) {
    await loadBoxes(current);
  }
  renderBoxes();
});
setupBoxLayer();

async function select(name, opts = {}) {
  if (name !== current) boxOrderWarnIgnoredFor = null;
  current = name;
  // 担当ロック（他の人が作業中なら知らせる。表示自体は止めない）
  try {
    const cr = await api('/api/claims/' + encodeURIComponent(name), { method: 'POST' });
    if (cr.status === 409) {
      const cj = await cr.json();
      document.getElementById('msg').textContent =
        '注意: ' + (cj.claimed_by || '他の人') + ' が作業中だよ';
      if (opts.failOnClaim) return false;
    }
  } catch (e) { /* ロック失敗は保存時の版チェックで守る */ }
  prefilled = false;
  document.getElementById('empty').style.display = 'none';
  document.getElementById('editor').style.display = 'flex';
  rotation = 0;
  applyRotation();
  document.getElementById('view').src = BASE + 'medium/' + encodeURIComponent(name);
  document.getElementById('fname').textContent = name;
  document.getElementById('msg').textContent = '';
  const confirmBtn = document.getElementById('confirm');
  const hint = document.getElementById('hint');
  confirmBtn.style.display = 'none';
  hint.style.display = 'none';
  const res = await (await api('/api/labels/' + encodeURIComponent(name))).json();
  baseVersion = res.version ?? null;
  const tbody = document.querySelector('#players tbody');
  tbody.innerHTML = '';
  if (res.labeled) {
    document.getElementById('song_title').value = res.label.song_title || '';
    document.getElementById('chart_type').value =
      res.label.chart_type || 'unknown';
    document.getElementById('chartTypeHint').textContent =
      res.label.chart_type_source === 'auto' ? '自動判定で入力済み' : '';
    (res.label.players || [{}]).forEach(p => addPlayerRow(p));
  } else {
    document.getElementById('song_title').value = '';
    const pr = await (await api('/api/predictions/' + encodeURIComponent(name))).json();
    const results = (pr.has_prediction && pr.prediction && Array.isArray(pr.prediction.results)) ? pr.prediction.results : [];
    if (results.length > 0) {
      const first = results[0];
      document.getElementById('chart_type').value =
        first.chart_type || pr.prediction.chart_type || 'unknown';
      document.getElementById('chartTypeHint').textContent =
        first.custom_chart_confirmed
          ? '自動検知で創作譜面確定（公式に変えてもランキング対象外）'
          : '';
      if (first.song_title) document.getElementById('song_title').value = first.song_title;
      // 難易度は各行の song_difficulty をそのままプリフィルする
      results.slice(0, 5).forEach(p => addPlayerRow(p));
      prefilled = true;
      confirmBtn.style.display = 'inline-block';
      confirmBtn.disabled = false;
      hint.style.display = 'inline';
      hint.textContent = '予測を入力済み。合っていたら「予測のまま確定」、違ったら直して「保存して次へ」。';
    } else {
      document.getElementById('chart_type').value = 'unknown';
      document.getElementById('chartTypeHint').textContent = '';
      addPlayerRow();
    }
  }
  if (boxMode) await loadBoxes(name);
  // 一覧の再取得はしない（サムネイル再読み込みの原因になる）
}
let autoRefreshCount = 0;
// 自動更新は5分間隔で残量・進捗・ランキングを更新し、フル更新
// （申告・精度含む）は6回に1回（30分ごと）まで落とす。
// 非表示タブでは回さない。
// 保存直後のrefreshは従来通り即時。
setInterval(() => {
  if (document.hidden) return;
  autoRefreshCount += 1;
  refresh({ light: autoRefreshCount % 6 !== 0 }).catch(() => {});
}, 5 * 60 * 1000);
// 担当ロックは編集中に定期更新する（15分で切れて他人に回らないように）
setInterval(() => {
  if (current) api('/api/claims/' + encodeURIComponent(current),
    { method: 'POST' }).catch(() => {});
}, 5 * 60 * 1000);
document.getElementById('editor').addEventListener('input', () => {
  if (prefilled) document.getElementById('confirm').disabled = true;
});
document.getElementById('addPlayer').onclick = () => addPlayerRow();
// 画像クリックで全画面拡大（細部確認用）、もう一度クリックで戻る
const overlay = document.getElementById('overlay');
document.getElementById('view').onclick = () => {
  if (boxMode) return;  // 座標入力中は拡大しない（ドラッグと競合するため）
  document.getElementById('overlayImg').src = BASE + 'images/' + encodeURIComponent(current);
  overlay.style.display = 'flex';
};
overlay.onclick = () => { overlay.style.display = 'none'; };
async function submit(source) {
  const players = [...document.querySelectorAll('#players tbody tr')].map(tr => {
    const o = {};
    tr.querySelectorAll('input').forEach(inp => o[inp.dataset.k] = inp.value === '' ? 0 : Number(inp.value));
    const diff = tr.querySelector('select[data-k="difficulty"]').value;
    o.difficulty = diff === '' ? null : diff;
    return o;
  });
  const body = {
    song_title: document.getElementById('song_title').value,
    chart_type: document.getElementById('chart_type').value,
    players,
    source,
    base_version: baseVersion
  };
  const r = await api('/api/labels/' + encodeURIComponent(current), {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  });
  const j = await r.json();
  if (!r.ok) {
    document.getElementById('msg').textContent = 'エラー: ' + (j.error || r.status);
    if (r.status === 409) select(current);
    return;
  }
  baseVersion = j.version ?? baseVersion;
  let msg = '保存したよ';
  if (j.discord_edit === 'ok') msg += '（Discord のメッセージも更新したよ）';
  else if (j.discord_edit && j.discord_edit.startsWith('ok')) msg += '（Discord のメッセージは更新したけど注意あり: ' + j.discord_edit + '）';
  else if (j.discord_edit) msg += '（Discord のメッセージは更新できてないよ: ' + j.discord_edit + '）';
  document.getElementById('msg').textContent = msg;
  await goNext();
}
let busyDepth = 0;
async function withBusy(fn) {
  busyDepth += 1;
  document.getElementById('busy').classList.add('open');
  try {
    return await fn();
  } finally {
    busyDepth -= 1;
    if (busyDepth <= 0) {
      busyDepth = 0;
      document.getElementById('busy').classList.remove('open');
    }
  }
}
async function goNext() {
  const data = await refresh({ light: true });
  // 左一覧の一番上（優先キューの先頭）を選ぶ。
  // 同時に同じ先頭を取った人がいたら（担当ロック409）次点へ進む
  for (const item of queueItems) {
    if (item.name === current) continue;
    const ok = await select(item.name,
      { skipRefresh: true, failOnClaim: true });
    if (ok !== false) break;
  }
}
// 一括画面:
//  鯖民: 未確認画像から「リザルトでない」ものを選んで申告
//  オーナー: 申告済み画像から「リザルトである」ものを選ぶと、
//            選択分は申告取り下げ、残りは対象外へ移る
const bulkSelected = new Set();
let bulkItems = [];
function bulkUpdateCount() {
  document.getElementById('bulkCount').textContent =
    bulkSelected.size ? `${bulkSelected.size} 件選択中` : '';
  document.getElementById('bulkSubmit').disabled =
    myRole === 'owner' ? !bulkItems.length : !bulkSelected.size;
}
async function openBulk() {
  const panel = document.getElementById('bulkPanel');
  const grid = document.getElementById('bulkGrid');
  const owner = myRole === 'owner';
  document.getElementById('bulkTitle').textContent = owner
    ? '申告済みから「リザルトである」ものを選択（残りは対象外へ）'
    : 'リザルトでないものを選択して申告';
  document.getElementById('bulkSubmit').textContent = owner
    ? '選択分を取り下げ、残りを対象外へ' : '選択したものを申告';
  bulkSelected.clear();
  bulkItems = [];
  bulkUpdateCount();
  grid.innerHTML = '読み込み中…';
  panel.classList.add('open');
  if (owner) {
    const data = await (await api('/api/not-result')).json();
    bulkItems = data.items || [];
  } else {
    const data = await (await api(queueUrl())).json();
    bulkItems = data.queue || [];
  }
  grid.innerHTML = bulkItems.map(i => `
    <div class="bulkItem" data-name="${i.name}">
      <img src="${BASE}thumbs/${encodeURIComponent(i.name)}" loading="lazy" draggable="false">
      <div class="nm">${displayDate(i.name)}</div>
    </div>`).join('') || '（対象なし）';
  bulkUpdateCount();
  grid.querySelectorAll('.bulkItem').forEach(el => {
    let timer = null;
    let longPressed = false;
    el.addEventListener('pointerdown', () => {
      longPressed = false;
      timer = setTimeout(() => {
        longPressed = true;
        document.getElementById('overlayImg').src =
          BASE + 'images/' + encodeURIComponent(el.dataset.name);
        document.getElementById('overlay').style.display = 'flex';
      }, 500);
    });
    ['pointerup', 'pointerleave', 'pointercancel'].forEach(ev =>
      el.addEventListener(ev, () => clearTimeout(timer)));
    el.addEventListener('contextmenu', ev => ev.preventDefault());
    el.onclick = () => {
      if (longPressed) { longPressed = false; return; }
      const name = el.dataset.name;
      if (bulkSelected.has(name)) bulkSelected.delete(name);
      else bulkSelected.add(name);
      el.classList.toggle('selected', bulkSelected.has(name));
      bulkUpdateCount();
    };
  });
}
document.getElementById('bulkReportBtn').onclick = openBulk;
document.getElementById('orderToggle').onclick = () => withBusy(async () => {
  queueOrder = queueOrder === 'newest' ? 'default' : 'newest';
  localStorage.setItem('labelingQueueOrder', queueOrder);
  syncOrderToggle();
  await refresh({ light: true });
  if (queueItems.length > 0) await select(queueItems[0].name);
});
document.getElementById('bulkClose').onclick = () =>
  document.getElementById('bulkPanel').classList.remove('open');
document.getElementById('bulkSubmit').onclick = () => withBusy(async () => {
  let ok = 0;
  if (myRole === 'owner') {
    const keep = bulkItems.filter(i => bulkSelected.has(i.name));
    const drop = bulkItems.filter(i => !bulkSelected.has(i.name));
    if (!confirm(`選択した ${keep.length} 件の申告を取り下げ、`
        + `残り ${drop.length} 件を対象外へ移すよ。いい？`)) return;
    for (const i of keep) {
      const r = await api('/api/not-result/' + encodeURIComponent(i.name),
        { method: 'DELETE' });
      if (r.ok) ok += 1;
    }
    for (const i of drop) {
      const r = await api('/api/discard/' + encodeURIComponent(i.name),
        { method: 'POST' });
      if (r.ok) ok += 1;
    }
    document.getElementById('msg').textContent =
      `${keep.length} 件を取り下げ、${drop.length} 件を対象外へ移したよ`;
  } else {
    for (const name of bulkSelected) {
      const r = await api('/api/not-result/' + encodeURIComponent(name),
        { method: 'POST' });
      if (r.ok) ok += 1;
    }
    document.getElementById('msg').textContent = `${ok} 件を申告したよ`;
  }
  document.getElementById('bulkPanel').classList.remove('open');
  await refresh();
});
async function skipCurrent() {
  if (!current) return;
  await api('/api/queue/skip', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ name: current }) });
  await goNext();
}
document.getElementById('skip').onclick = () => {
  if (!current) return;
  withBusy(skipCurrent);
};
document.getElementById('notResultBtn').onclick = () => {
  if (!current) return;
  withBusy(async () => {
    const r = await api('/api/not-result/' + encodeURIComponent(current), { method: 'POST' });
    if (r.ok) {
      document.getElementById('msg').textContent =
        '申告したよ（左の「リザルトでない申告」から取り消せる）';
      await goNext();
    }
  });
};
document.getElementById('save').onclick = () => withBusy(() => submit('manual'));
document.getElementById('confirm').onclick = () => withBusy(() => submit('ocr-confirmed'));
document.getElementById('unlabel').onclick = () => withBusy(async () => {
  const r = await api('/api/labels/' + encodeURIComponent(current), { method: 'DELETE' });
  const j = await r.json();
  await select(current);
  if (j.discord_edit === 'ok') document.getElementById('msg').textContent = 'ラベルを消して、Discord のメッセージも元の表示に戻したよ';
  else if (j.discord_edit) document.getElementById('msg').textContent = 'ラベルは消したけど、Discord のメッセージは戻せてないよ: ' + j.discord_edit;
});
document.getElementById('discard').onclick = () => {
  if (!current) return;
  withBusy(async () => {
    await api('/api/discard/' + encodeURIComponent(current), { method: 'POST' });
    await goNext();
  });
};
function fmtRate(x) { return x.rate === null ? 'n/a' : (x.rate * 100).toFixed(1) + '%'; }
function renderStats(m, label) {
  const c = m.counts;
  const counts = ['perfect','great','good','bad','miss'].map(k => `${k.toUpperCase()} ${fmtRate(c[k])}`).join(' / ');
  let text =
    `<b>精度（${label}・評価 ${m.evaluated} 件）</b>: 完全一致 ${fmtRate(m.images_full_match)}` +
    ` / 曲名 ${fmtRate(m.title)}（null ${m.title.null_predictions}件）` +
    ` / 難易度 ${fmtRate(m.difficulty)}（プレイヤー単位・予測null ${m.difficulty.null_predictions}人` +
    `・真値不明 ${m.difficulty.unknown_truth}人・カバー率 ${fmtRate(m.difficulty.coverage)}）` +
    ` / 判定数 ${counts}` +
    (m.without_prediction ? ` / 予測なしのラベル ${m.without_prediction} 件` : '');
  if (m.replay && m.replay.skipped > 0) {
    text += `（全${m.replay.total_labels}件中 手入力${m.replay.manual_selected}件＋予測確定${m.replay.confirmed_selected}件を選別）`;
  }
  document.getElementById('stats').innerHTML = text;
  statsPlainText = document.getElementById('stats').textContent;
}
let statsPlainText = '';
document.getElementById('statsToggle').onclick = () => {
  document.getElementById('stats').classList.toggle('open');
};
document.getElementById('statsCopy').onclick = async (ev) => {
  const btn = ev.currentTarget;
  try {
    await navigator.clipboard.writeText(statsPlainText || '精度データなし');
    btn.textContent = 'コピーしたよ';
  } catch (e) {
    btn.textContent = 'コピー失敗';
  }
  setTimeout(() => { btn.textContent = '精度をコピー'; }, 1500);
};
async function loadStats() {
  try {
    const m = await (await api('/api/evaluate')).json();
    renderStats(m, '保存済み予測');
  } catch (e) { /* 精度表示は補助機能なので失敗しても無視 */ }
}
document.getElementById('replay').onclick = async () => {
  const btn = document.getElementById('replay');
  btn.disabled = true;
  btn.textContent = '計測中…（画像1件ごとに数秒かかります）';
  try {
    const limit = Number(document.getElementById('replayLimit').value);
    const r = await api('/api/evaluate/replay', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ limit })
    });
    const m = await r.json();
    if (!r.ok) { alert('エラー: ' + (m.error || r.status)); return; }
    renderStats(m, 'リプレイ・現在のコード');
  } finally {
    btn.disabled = false;
    btn.textContent = '現在のコードで再計測（リプレイ）';
  }
};
function todayYmd() {
  const d = new Date();
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}
function shiftYmd(ymd, delta) {
  const m = String(ymd || '').match(/^(\d{4})-(\d{2})-(\d{2})$/);
  const base = m
    ? new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])))
    : new Date();
  base.setUTCDate(base.getUTCDate() + delta);
  const y = base.getUTCFullYear();
  const mo = String(base.getUTCMonth() + 1).padStart(2, '0');
  const da = String(base.getUTCDate()).padStart(2, '0');
  return `${y}-${mo}-${da}`;
}
function displayHistoryTime(iso) {
  const m = String(iso || '').match(/^\d{4}-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
  return m ? `${m[1]}/${m[2]} ${m[3]}:${m[4]}` : String(iso || '');
}
function makeSearchThumb(name, lines, badges) {
  const row = document.createElement('div');
  row.className = 'thumb' + (name === current ? ' selected' : '');
  row.title = name;
  const img = document.createElement('img');
  img.src = BASE + 'thumbs/' + encodeURIComponent(name);
  img.loading = 'lazy';
  row.appendChild(img);
  const meta = document.createElement('div');
  meta.className = 'meta';
  lines.forEach(text => {
    const div = document.createElement('div');
    div.className = 'nm';
    div.textContent = text;
    meta.appendChild(div);
  });
  if (badges && badges.length) {
    const wrap = document.createElement('div');
    badges.forEach(([label, cls]) => {
      const sp = document.createElement('span');
      sp.className = 'badge ' + cls;
      sp.textContent = label;
      wrap.appendChild(sp);
      wrap.appendChild(document.createTextNode(' '));
    });
    meta.appendChild(wrap);
  }
  row.appendChild(meta);
  row.onclick = () => withBusy(() => select(name));
  return row;
}
async function runLabeledSearch() {
  const input = document.getElementById('searchDate');
  const date = input.value || todayYmd();
  input.value = date;
  const summary = document.getElementById('searchSummary');
  const box = document.getElementById('searchResults');
  summary.textContent = '検索中…';
  box.textContent = '';
  try {
    const r = await api('/api/labeled?date=' + encodeURIComponent(date) + '&days=2');
    const data = await r.json();
    if (!r.ok) {
      summary.textContent = 'エラー: ' + (data.error || r.status);
      return;
    }
    const items = data.images || [];
    summary.textContent =
      `${data.from}〜${data.to}（${items.length} / ${data.total} 件）`;
    if (!items.length) {
      const empty = document.createElement('div');
      empty.className = 'nm';
      empty.textContent = '（該当なし）';
      box.appendChild(empty);
      return;
    }
    items.forEach(i => {
      const lines = [displayDate(i.name)];
      if (i.song_title) lines.push(i.song_title);
      const badges = [];
      if (i.has_boxes) badges.push(['座標済', 'conf']);
      if (i.labeled && i.source === 'ocr-confirmed') badges.push(['予測で確定', 'conf']);
      box.appendChild(makeSearchThumb(i.name, lines, badges));
    });
  } catch (e) {
    summary.textContent = '検索に失敗しました';
  }
}
async function loadHistory() {
  const box = document.getElementById('historyList');
  box.textContent = '読み込み中…';
  try {
    const r = await api('/api/history?limit=50');
    const data = await r.json();
    const items = data.items || [];
    box.textContent = '';
    if (!items.length) {
      const empty = document.createElement('div');
      empty.className = 'nm';
      empty.textContent = '（履歴なし）';
      box.appendChild(empty);
      return;
    }
    items.forEach(h => {
      const kind = h.kind || (h.action === 'boxes_save' ? '座標' : '通常');
      const who = (myRole === 'owner' && h.username) ? ` ${h.username}` : '';
      const lines = [
        displayDate(h.image),
        `${displayHistoryTime(h.at)}${who}`,
      ];
      const badges = [[kind, h.action === 'boxes_save' ? 'conf' : 'pred']];
      box.appendChild(makeSearchThumb(h.image, lines, badges));
    });
  } catch (e) {
    box.textContent = '履歴の取得に失敗しました';
  }
}
function setSearchOpen(open) {
  searchOpen = !!open;
  const listEl = document.getElementById('list');
  listEl.classList.toggle('search-open', searchOpen);
  document.getElementById('searchToggle').textContent =
    searchOpen ? '検索を閉じる' : '入力済み検索';
  if (myRole !== 'owner') {
    listEl.style.display = searchOpen ? 'flex' : 'none';
  }
  if (searchOpen) {
    const input = document.getElementById('searchDate');
    if (!input.value) input.value = todayYmd();
    loadHistory();
    if (!searchLoadedOnce) {
      searchLoadedOnce = true;
      runLabeledSearch();
    }
  }
}
document.getElementById('searchToggle').onclick = () => setSearchOpen(!searchOpen);
document.getElementById('searchClose').onclick = () => setSearchOpen(false);
document.getElementById('searchRun').onclick = () => runLabeledSearch();
document.getElementById('searchDate').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter') { ev.preventDefault(); runLabeledSearch(); }
});
document.getElementById('searchPrevDay').onclick = () => {
  const input = document.getElementById('searchDate');
  input.value = shiftYmd(input.value || todayYmd(), -1);
  runLabeledSearch();
};
document.getElementById('searchNextDay').onclick = () => {
  const input = document.getElementById('searchDate');
  input.value = shiftYmd(input.value || todayYmd(), 1);
  runLabeledSearch();
};
async function init() {
  syncOrderToggle();
  const mePromise = api('/api/me').then(r => r.json()).catch(() => null);
  await loadCsrf();
  try {
    const me = await mePromise;
    if (!me) throw new Error('me failed');
    myRole = me.role || 'owner';
    const roleLabel = myRole === 'owner' ? 'オーナー' : '鯖民';
    document.getElementById('whoami').textContent =
      (me.username ? me.username + '（' + roleLabel + '）' : roleLabel);
  } catch (e) { /* me 取得失敗時は owner 表示のまま */ }
  if (myRole === 'owner') {
    document.getElementById('bulkReportBtn').textContent = '申告確認';
  }
  if (myRole !== 'owner') {
    document.getElementById('replayControls').style.display = 'none';
    document.getElementById('stats').style.display = 'none';
    document.getElementById('statsToggle').style.display = 'none';
    document.getElementById('statsCopy').style.display = 'none';
    document.getElementById('doneTitle').style.display = 'none';
    document.getElementById('done').style.display = 'none';
    document.getElementById('discardedTitle').style.display = 'none';
    document.getElementById('discarded').style.display = 'none';
    document.getElementById('unlabel').style.display = 'none';
    document.getElementById('discard').style.display = 'none';
    document.getElementById('pendingTitle').textContent = '優先キュー';
    // 鯖民はリストから選ばせず、開いたらすぐ先頭の画像と入力欄を出す
    document.getElementById('list').style.display = 'none';
    document.getElementById('headerRanking').style.display = '';
  }
  const data = await refresh({ light: true });
  // 曲名候補・申告・精度は初回描画の後で読み込む。ランキングは
  // refresh側で残量・進捗と一緒に取得済み。
  setTimeout(() => {
    loadTitles();
    if (myRole === 'owner') { loadNotResult(); loadStats(); }
  }, 0);
  if (myRole !== 'owner' && queueItems.length > 0) select(queueItems[0].name);
}
init();
</script>
</body>
</html>
"""

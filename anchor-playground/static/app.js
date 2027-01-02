"use strict";

/* 直撮りアンカー検出 あそび場 フロントエンド。
 * 画角シミュレーターの透視変換はクライアント側で完結する。
 * 変換数学（homography 等）は Node から単体確認できるよう export する。
 */

// ---------------------------------------------------------------------------
// 透視変換の数学（画角シミュレーター）
// ---------------------------------------------------------------------------

function solveLinearSystem(matrix, vector) {
  const n = vector.length;
  const a = matrix.map((row, i) => row.concat([vector[i]]));
  for (let col = 0; col < n; col++) {
    let pivot = col;
    for (let row = col + 1; row < n; row++) {
      if (Math.abs(a[row][col]) > Math.abs(a[pivot][col])) pivot = row;
    }
    if (Math.abs(a[pivot][col]) < 1e-12) return null;
    [a[col], a[pivot]] = [a[pivot], a[col]];
    const div = a[col][col];
    for (let j = col; j <= n; j++) a[col][j] /= div;
    for (let row = 0; row < n; row++) {
      if (row === col) continue;
      const factor = a[row][col];
      for (let j = col; j <= n; j++) a[row][j] -= factor * a[col][j];
    }
  }
  return a.map((row) => row[n]);
}

/* 対応点4組からホモグラフィ行列（3x3、行優先）を求める。 */
function homographyFromPoints(src, dst) {
  const matrix = [];
  const vector = [];
  for (let i = 0; i < 4; i++) {
    const [x, y] = src[i];
    const [u, v] = dst[i];
    matrix.push([x, y, 1, 0, 0, 0, -u * x, -u * y]);
    vector.push(u);
    matrix.push([0, 0, 0, x, y, 1, -v * x, -v * y]);
    vector.push(v);
  }
  const h = solveLinearSystem(matrix, vector);
  if (!h) return null;
  return [h[0], h[1], h[2], h[3], h[4], h[5], h[6], h[7], 1];
}

function applyHomography(h, x, y) {
  const w = h[6] * x + h[7] * y + h[8];
  return [
    (h[0] * x + h[1] * y + h[2]) / w,
    (h[3] * x + h[4] * y + h[5]) / w,
  ];
}

function invert3x3(m) {
  const [a, b, c, d, e, f, g, h, i] = m;
  const det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g);
  if (Math.abs(det) < 1e-15) return null;
  return [
    (e * i - f * h) / det, (c * h - b * i) / det, (b * f - c * e) / det,
    (f * g - d * i) / det, (a * i - c * g) / det, (c * d - a * f) / det,
    (d * h - e * g) / det, (b * g - a * h) / det, (a * e - b * d) / det,
  ];
}

/*
 * 画面（幅 width・高さ height の矩形）を yaw/pitch/roll 回転させて
 * 透視投影したときの4隅座標を返す。
 * occupancy は回転なし時に画面がフレーム高さに占める割合（距離の代理）。
 * 座標系: x右・y下・z手前。回転順は roll -> pitch -> yaw。
 */
function projectCorners(width, height, yawDeg, pitchDeg, rollDeg, occupancy) {
  const aspect = width / height;
  const focal = 1.4; // フレーム高さ=1 としたときの焦点距離
  const distance = focal / Math.max(0.1, occupancy);
  const yaw = (yawDeg * Math.PI) / 180;
  const pitch = (pitchDeg * Math.PI) / 180;
  const roll = (rollDeg * Math.PI) / 180;
  const corners = [
    [-aspect / 2, -0.5], [aspect / 2, -0.5],
    [aspect / 2, 0.5], [-aspect / 2, 0.5],
  ];
  return corners.map(([x0, y0]) => {
    // roll（z軸回転）
    let x = x0 * Math.cos(roll) - y0 * Math.sin(roll);
    let y = x0 * Math.sin(roll) + y0 * Math.cos(roll);
    let z = 0;
    // pitch（x軸回転）
    const y2 = y * Math.cos(pitch) - z * Math.sin(pitch);
    const z2 = y * Math.sin(pitch) + z * Math.cos(pitch);
    y = y2; z = z2;
    // yaw（y軸回転）
    const x3 = x * Math.cos(yaw) + z * Math.sin(yaw);
    const z3 = -x * Math.sin(yaw) + z * Math.cos(yaw);
    x = x3; z = z3;
    const scale = focal / (distance + z);
    return [
      width / 2 + x * scale * height,
      height / 2 + y * scale * height,
    ];
  });
}

/* sourceCanvas に透視変換をかけた新しい canvas を返す（背景は暗い単色）。 */
function warpPerspective(sourceCanvas, yawDeg, pitchDeg, rollDeg, occupancy) {
  const width = sourceCanvas.width;
  const height = sourceCanvas.height;
  const srcCorners = [[0, 0], [width, 0], [width, height], [0, height]];
  const dstCorners = projectCorners(
    width, height, yawDeg, pitchDeg, rollDeg, occupancy);
  const forward = homographyFromPoints(srcCorners, dstCorners);
  const inverse = forward && invert3x3(forward);
  const out = document.createElement("canvas");
  out.width = width;
  out.height = height;
  const ctx = out.getContext("2d");
  ctx.fillStyle = "#191919";
  ctx.fillRect(0, 0, width, height);
  if (!inverse) return out;

  const srcCtx = sourceCanvas.getContext("2d");
  const srcData = srcCtx.getImageData(0, 0, width, height);
  const dstData = ctx.getImageData(0, 0, width, height);
  const src = srcData.data;
  const dst = dstData.data;
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const [sx, sy] = applyHomography(inverse, x + 0.5, y + 0.5);
      if (sx < 0 || sx >= width || sy < 0 || sy >= height) continue;
      // バイリニア補間
      const x0 = Math.floor(sx - 0.5);
      const y0 = Math.floor(sy - 0.5);
      const fx = sx - 0.5 - x0;
      const fy = sy - 0.5 - y0;
      const di = (y * width + x) * 4;
      for (let ch = 0; ch < 3; ch++) {
        let value = 0;
        for (let dy = 0; dy <= 1; dy++) {
          for (let dx = 0; dx <= 1; dx++) {
            const px = Math.min(width - 1, Math.max(0, x0 + dx));
            const py = Math.min(height - 1, Math.max(0, y0 + dy));
            const weight = (dx ? fx : 1 - fx) * (dy ? fy : 1 - fy);
            value += src[(py * width + px) * 4 + ch] * weight;
          }
        }
        dst[di + ch] = value;
      }
      dst[di + 3] = 255;
    }
  }
  ctx.putImageData(dstData, 0, 0);
  return out;
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    homographyFromPoints, applyHomography, invert3x3, projectCorners,
  };
}

// ---------------------------------------------------------------------------
// ブラウザ UI
// ---------------------------------------------------------------------------

if (typeof document !== "undefined") {
  const $ = (id) => document.getElementById(id);
  const state = {
    models: [],
    sourceBlob: null,      // アップロード/撮影した元画像
    sourceCanvas: null,    // シミュレーター用（長辺1280まで）
    sourceKind: "unknown",
    lastSentBlob: null,    // 直近の推論に送った画像（提出用）
    lastSourceKind: "unknown",
    lastResults: null,
    inferring: false,
    cameraStream: null,
    cameraTimer: null,
  };
  const COLORS = { PERFECT: "#ffb020", MISS: "#38bdf8" };

  function setStatus(id, message, isError) {
    const el = $(id);
    el.textContent = message || "";
    el.classList.toggle("error", Boolean(isError));
  }

  function modelLabel(model) {
    let label = model.label;
    const f1 = model.val_metrics && model.val_metrics.f1;
    if (typeof f1 === "number") label += `（val F1 ${f1.toFixed(3)}）`;
    return label;
  }

  async function loadModels() {
    try {
      const resp = await fetch("api/models");
      const data = await resp.json();
      state.models = data.models || [];
      for (const selectId of ["model-a", "model-b"]) {
        const select = $(selectId);
        select.innerHTML = "";
        for (const model of state.models) {
          const option = document.createElement("option");
          option.value = model.id;
          option.textContent = modelLabel(model);
          select.appendChild(option);
        }
      }
      if (state.models.length === 0) {
        setStatus("model-status",
          "モデルがまだ配置されていないよ。配置されたらここで試せるようになるよ。",
          true);
        $("infer-button").disabled = true;
        return;
      }
      $("model-a").value = data.default_model_id;
      // 比較側は一番古いエポックを既定にする
      $("model-b").value = state.models[0].id;
      setStatus("model-status",
        `モデル ${state.models.length} 件が使えるよ（${state.models.map((m) => m.label).join(" / ")}）`);
      updateInferButton();
    } catch (e) {
      setStatus("model-status", "モデル一覧を取得できなかったよ。", true);
    }
  }

  function updateInferButton() {
    $("infer-button").disabled =
      !state.sourceBlob || state.models.length === 0 || state.inferring;
  }

  function canvasFromBitmap(bitmap, maxSide) {
    const scale = Math.min(1, maxSide / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    return canvas;
  }

  function canvasToBlob(canvas, quality) {
    return new Promise((resolve) =>
      canvas.toBlob(resolve, "image/jpeg", quality || 0.92));
  }

  async function setSource(blob, kind) {
    let bitmap;
    try {
      bitmap = await createImageBitmap(blob);
    } catch (e) {
      setStatus("infer-status",
        "画像を読み取れなかったよ（HEIC は非対応。JPEG / PNG / WebP で送ってね）",
        true);
      return;
    }
    state.sourceKind = kind;
    state.sourceCanvas = canvasFromBitmap(bitmap, 1280);
    const pixels = bitmap.width * bitmap.height;
    if (blob.size > 11 * 1024 * 1024 || pixels > 40_000_000) {
      // サーバー上限に当たる大きな写真は縮小してから送る
      state.sourceBlob = await canvasToBlob(canvasFromBitmap(bitmap, 2560), 0.92);
    } else {
      state.sourceBlob = blob;
    }
    updateInferButton();
    setStatus("infer-status", "画像を用意したよ。「検出する」を押してね。");
  }

  async function currentInferBlob() {
    if ($("simulator-enabled").checked && state.sourceCanvas) {
      const warped = warpPerspective(
        state.sourceCanvas,
        Number($("yaw").value), Number($("pitch").value),
        Number($("roll").value), Number($("occupancy").value) / 100);
      return { blob: await canvasToBlob(warped, 0.92), kind: "simulator" };
    }
    return { blob: state.sourceBlob, kind: state.sourceKind };
  }

  function pairPeaks(peaks) {
    // PERFECT と MISS を近い順に貪欲ペアリング（表示用）
    const perfects = peaks.filter((p) => p.class === "PERFECT");
    const misses = peaks.filter((p) => p.class === "MISS");
    const pairs = [];
    const used = new Set();
    const candidates = [];
    perfects.forEach((p, i) => misses.forEach((m, j) => {
      candidates.push([Math.hypot(p.x - m.x, p.y - m.y), i, j]);
    }));
    candidates.sort((a, b) => a[0] - b[0]);
    const usedP = new Set();
    for (const [, i, j] of candidates) {
      if (usedP.has(i) || used.has(j)) continue;
      usedP.add(i);
      used.add(j);
      pairs.push([perfects[i], misses[j]]);
    }
    return pairs;
  }

  async function drawResult(card, bitmap, result) {
    const canvas = card.querySelector("canvas");
    const maxSide = 1280;
    const scale = Math.min(1, maxSide / Math.max(bitmap.width, bitmap.height));
    canvas.width = Math.round(bitmap.width * scale);
    canvas.height = Math.round(bitmap.height * scale);
    const ctx = canvas.getContext("2d");
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);

    if (result.heatmaps) {
      const lb = result.letterbox;
      const dx = (-lb.pad_left / lb.new_w) * canvas.width;
      const dy = (-lb.pad_top / lb.new_h) * canvas.height;
      const dw = (lb.input_size / lb.new_w) * canvas.width;
      const dh = (lb.input_size / lb.new_h) * canvas.height;
      ctx.save();
      ctx.globalAlpha = 0.55;
      for (const cls of ["PERFECT", "MISS"]) {
        const uri = result.heatmaps[cls];
        if (!uri) continue;
        const img = new Image();
        await new Promise((resolve) => {
          img.onload = resolve;
          img.onerror = resolve;
          img.src = uri;
        });
        ctx.drawImage(img, dx, dy, dw, dh);
      }
      ctx.restore();
    }

    ctx.lineWidth = Math.max(2, canvas.width / 400);
    ctx.strokeStyle = "rgba(255,255,255,0.75)";
    for (const [p, m] of pairPeaks(result.peaks)) {
      ctx.beginPath();
      ctx.moveTo(p.x * canvas.width, p.y * canvas.height);
      ctx.lineTo(m.x * canvas.width, m.y * canvas.height);
      ctx.stroke();
    }
    const radius = Math.max(7, canvas.width / 90);
    ctx.font = `bold ${Math.max(13, canvas.width / 42)}px sans-serif`;
    for (const peak of result.peaks) {
      const x = peak.x * canvas.width;
      const y = peak.y * canvas.height;
      ctx.beginPath();
      ctx.arc(x, y, radius, 0, Math.PI * 2);
      ctx.fillStyle = COLORS[peak.class];
      ctx.fill();
      ctx.strokeStyle = "#10131a";
      ctx.stroke();
      ctx.fillStyle = COLORS[peak.class];
      ctx.fillText(
        `${peak.class} ${peak.score.toFixed(2)}`,
        Math.min(x + radius + 4, canvas.width - 150), y - radius);
    }
  }

  async function renderResults(data, sentBlob) {
    const bitmap = await createImageBitmap(sentBlob);
    const container = $("results");
    container.innerHTML = "";
    for (const result of data.results) {
      const card = document.createElement("div");
      card.className = "result-card";
      const title = document.createElement("h3");
      title.textContent = result.label;
      const meta = document.createElement("p");
      meta.className = "result-meta";
      meta.textContent =
        `推論 ${result.inference_ms.toFixed(0)} ms / 検出 ${result.peaks.length} 点`;
      const wrap = document.createElement("div");
      wrap.className = "canvas-wrap";
      const canvas = document.createElement("canvas");
      wrap.appendChild(canvas);
      const list = document.createElement("ul");
      list.className = "peak-list";
      if (result.peaks.length === 0) {
        const li = document.createElement("li");
        li.textContent = "検出なし（しきい値を下げると出るかも）";
        list.appendChild(li);
      }
      for (const peak of result.peaks) {
        const li = document.createElement("li");
        const name = document.createElement("span");
        name.className = peak.class.toLowerCase();
        name.textContent = peak.class;
        li.appendChild(name);
        li.appendChild(document.createTextNode(
          ` 信頼度 ${peak.score.toFixed(3)} / 位置 (${(peak.x * 100).toFixed(1)}%, ${(peak.y * 100).toFixed(1)}%)`));
        list.appendChild(li);
      }
      card.append(title, meta, wrap, list);
      container.appendChild(card);
      await drawResult(card, bitmap, result);
    }
    $("result-panel").hidden = false;
  }

  async function runInfer() {
    if (!state.sourceBlob || state.inferring) return;
    state.inferring = true;
    updateInferButton();
    setStatus("infer-status", "検出中…");
    try {
      const { blob, kind } = await currentInferBlob();
      const form = new FormData();
      form.append("image", blob, "image.jpg");
      form.append("model_id", $("model-a").value);
      if ($("compare-enabled").checked && $("model-b").value !== $("model-a").value) {
        form.append("model_id", $("model-b").value);
      }
      form.append("threshold", $("threshold").value);
      if ($("heatmap-enabled").checked) form.append("heatmap", "1");
      const resp = await fetch("api/infer", { method: "POST", body: form });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        setStatus("infer-status", data.error || `検出に失敗したよ（${resp.status}）`, true);
        return;
      }
      state.lastSentBlob = blob;
      state.lastSourceKind = kind;
      state.lastResults = data.results;
      await renderResults(data, blob);
      $("submit-button").disabled = !$("submit-consent").checked;
      setStatus("infer-status", "検出できたよ。角度やモデルを変えて比べてみてね。");
      setStatus("submit-status", "");
    } catch (e) {
      setStatus("infer-status", "通信に失敗したよ。少し待って試してね。", true);
    } finally {
      state.inferring = false;
      updateInferButton();
    }
  }

  // ---- 入力まわり ----
  const dropZone = $("drop-zone");
  const fileInput = $("file-input");
  dropZone.addEventListener("click", () => fileInput.click());
  dropZone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") fileInput.click();
  });
  fileInput.addEventListener("change", () => {
    if (fileInput.files[0]) setSource(fileInput.files[0], "upload");
  });
  for (const eventName of ["dragover", "dragenter"]) {
    dropZone.addEventListener(eventName, (e) => {
      e.preventDefault();
      dropZone.classList.add("dragging");
    });
  }
  for (const eventName of ["dragleave", "drop"]) {
    dropZone.addEventListener(eventName, (e) => {
      e.preventDefault();
      dropZone.classList.remove("dragging");
    });
  }
  dropZone.addEventListener("drop", (e) => {
    const file = e.dataTransfer.files[0];
    if (file) setSource(file, "upload");
  });

  // ---- カメラ ----
  async function toggleCamera() {
    if (state.cameraStream) {
      stopCamera();
      return;
    }
    try {
      state.cameraStream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: "environment" }, audio: false,
      });
    } catch (e) {
      setStatus("infer-status",
        "カメラを使えなかったよ（許可と HTTPS 接続を確認してね）", true);
      return;
    }
    const video = $("camera-video");
    video.srcObject = state.cameraStream;
    video.hidden = false;
    await video.play();
    $("camera-toggle").textContent = "カメラを止める";
    $("camera-capture").disabled = false;
    $("camera-auto").disabled = false;
  }

  function stopCamera() {
    if (state.cameraTimer) clearInterval(state.cameraTimer);
    state.cameraTimer = null;
    $("camera-auto").checked = false;
    if (state.cameraStream) {
      for (const track of state.cameraStream.getTracks()) track.stop();
    }
    state.cameraStream = null;
    $("camera-video").hidden = true;
    $("camera-toggle").textContent = "カメラを使う";
    $("camera-capture").disabled = true;
    $("camera-auto").disabled = true;
  }

  async function captureAndInfer() {
    const video = $("camera-video");
    if (!state.cameraStream || video.videoWidth === 0) return;
    const canvas = document.createElement("canvas");
    const scale = Math.min(1, 1280 / Math.max(video.videoWidth, video.videoHeight));
    canvas.width = Math.round(video.videoWidth * scale);
    canvas.height = Math.round(video.videoHeight * scale);
    canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
    const blob = await canvasToBlob(canvas, 0.92);
    await setSource(blob, "camera");
    await runInfer();
  }

  $("camera-toggle").addEventListener("click", toggleCamera);
  $("camera-capture").addEventListener("click", captureAndInfer);
  $("camera-auto").addEventListener("change", (e) => {
    if (e.target.checked) {
      state.cameraTimer = setInterval(() => {
        if (!state.inferring) captureAndInfer();
      }, 1500);
    } else if (state.cameraTimer) {
      clearInterval(state.cameraTimer);
      state.cameraTimer = null;
    }
  });

  // ---- シミュレーター ----
  let simulatorTimer = null;
  function refreshSimulatorLabels() {
    $("yaw-value").textContent = `${$("yaw").value}°`;
    $("pitch-value").textContent = `${$("pitch").value}°`;
    $("roll-value").textContent = `${$("roll").value}°`;
    $("occupancy-value").textContent = `${$("occupancy").value}%`;
  }
  for (const id of ["yaw", "pitch", "roll", "occupancy"]) {
    $(id).addEventListener("input", () => {
      refreshSimulatorLabels();
      if ($("simulator-enabled").checked && state.sourceBlob) {
        clearTimeout(simulatorTimer);
        simulatorTimer = setTimeout(runInfer, 600);
      }
    });
  }
  $("simulator-reset").addEventListener("click", () => {
    $("yaw").value = 0;
    $("pitch").value = 0;
    $("roll").value = 0;
    $("occupancy").value = 85;
    refreshSimulatorLabels();
  });
  refreshSimulatorLabels();

  // ---- 操作まわり ----
  $("compare-enabled").addEventListener("change", (e) => {
    $("model-b-wrap").hidden = !e.target.checked;
  });
  $("threshold").addEventListener("input", (e) => {
    $("threshold-value").textContent = Number(e.target.value).toFixed(2);
  });
  $("infer-button").addEventListener("click", runInfer);

  $("submit-consent").addEventListener("change", (e) => {
    $("submit-button").disabled = !e.target.checked || !state.lastSentBlob;
  });
  $("submit-button").addEventListener("click", async () => {
    if (!state.lastSentBlob) return;
    $("submit-button").disabled = true;
    setStatus("submit-status", "送信中…");
    try {
      const form = new FormData();
      form.append("image", state.lastSentBlob, "image.jpg");
      form.append("consent", "1");
      form.append("model_id",
        state.lastResults && state.lastResults[0]
          ? state.lastResults[0].model_id : "");
      form.append("source", state.lastSourceKind);
      form.append("comment", $("submit-comment").value);
      form.append("peaks", JSON.stringify(state.lastResults || []));
      const resp = await fetch("api/submit", { method: "POST", body: form });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        setStatus("submit-status",
          data.error || `送信に失敗したよ（${resp.status}）`, true);
        $("submit-button").disabled = false;
        return;
      }
      setStatus("submit-status", "送れたよ。ありがとう、改善に使わせてもらうね。");
      $("submit-consent").checked = false;
    } catch (e) {
      setStatus("submit-status", "通信に失敗したよ。", true);
      $("submit-button").disabled = false;
    }
  });

  loadModels();
}

/* foxshuoInstaller v2 GUI client — no frameworks, no external resources, token in header only */
(function () {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const params = new URLSearchParams(window.location.search);
  const state = {
    token: params.get("token") || "",
    status: null,
    mode: "A",
    modal: null,
    modalSig: "",
    demoRunning: false,
    demoStop: false,
    polling: false,
    lastLogs: "",
    booted: false,
    capacity: null,
    appleDirEdited: false
  };

  const GIB = 1024 * 1024 * 1024;
  const MIN_GIB = 64;
  const HARD_MAX_GIB = 1024;
  const GIB_PRESETS = [64, 96, 128, 160];

  // keep the session token out of the address bar / history once loaded
  if (state.token && window.history && window.history.replaceState) {
    try { window.history.replaceState(null, "", window.location.pathname); } catch (e) {}
  }

  const STEP_LABELS = {
    A: ["连接检测", "完整备份", "无损分区与准备", "写入与校验", "完成"],
    B: ["连接检测", "完整备份", "检查系统盘", "写入与校验", "完成"],
    C: ["连接检测", "完整备份", "检查系统盘（不改动）", "写入与校验", "完成"]
  };

  async function api(path, method, body) {
    const opts = { method: method || "GET", headers: { "X-Foxshuo-Token": state.token } };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (e) {
      throw { title: "连接不上本机安装器服务", message: "程序可能已经关闭。", hint: "请回到终端重新启动图形界面，然后用新链接打开。" };
    }
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (!res.ok || !data || data.ok === false) {
      const err = (data && data.error) || {
        title: "操作没有完成",
        message: "服务返回了意外结果（HTTP " + res.status + "）。",
        hint: "请刷新页面后重试。"
      };
      throw err;
    }
    return data;
  }

  // ------------------------------------------------------------------ rendering
  function renderStatus(st) {
    state.status = st;
    if (st.version) $("#ver").textContent = "v" + st.version;
    const badge = st.badge || { kind: "idle", label: "未连接" };
    const db = $("#device-badge");
    db.className = "badge " + badge.kind;
    $("#device-badge-text").textContent = badge.label;
    const env = st.env || { ok: false, label: "检查中…", items: [], ports: [] };
    const eb = $("#env-badge");
    eb.className = "badge " + (env.ok ? "ok" : "warn");
    $("#env-badge-text").textContent = env.ok ? "环境正常" : "需要处理";
    renderEnv(env);
    renderPorts(env.ports || []);
    renderBootCandidates(st.boot_candidates || [], st.pending_boot || null, st.busy);
    if (st.apple) renderApple(st.apple);
    renderJob(st.job);
  }

  function renderBootCandidates(candidates, pending, busy) {
    const banner = $("#pending-banner");
    if (banner) {
      if (pending && !busy) {
        banner.hidden = false;
        const txt = $("#pending-banner-text");
        if (txt) txt.textContent = "已找到上次生成的引导镜像：" + pending.path + "（" + pending.mtime + "）。重启进安装器后可直接固化。";
        banner.dataset.pendingPath = pending.path;
      } else {
        banner.hidden = true;
      }
    }
    const sel = $("#boot-candidate-select");
    if (sel) {
      const cur = $("#opt-boot-image").value.trim();
      sel.innerHTML = "";
      const empty = document.createElement("option");
      empty.value = "";
      empty.textContent = candidates.length
        ? "不选（留空即自动就地更新），或选用已扫描到的引导镜像…"
        : "默认留空（自动平板就地更新）；未扫描到现有 .img";
      sel.appendChild(empty);
      candidates.forEach((c) => {
        const opt = document.createElement("option");
        opt.value = c.path;
        opt.textContent = c.label + "（" + c.size_mib + " MiB · " + c.mtime + "）";
        sel.appendChild(opt);
      });
      if (cur && candidates.some((c) => c.path === cur)) sel.value = cur;
    }
  }

  function renderApple(apple) {
    const dirInput = $("#opt-apple-dir");
    if (dirInput && !state.appleDirEdited && document.activeElement !== dirInput && apple.dir) {
      dirInput.value = apple.dir;
    }
    const st = apple.status || {};
    const job = apple.job || null;
    const badge = $("#apple-badge");
    const btext = $("#apple-badge-text");
    const dlBtn = $("#apple-dl-btn");
    const cancelBtn = $("#apple-cancel-btn");
    const pickBtn = $("#apple-pick-btn");
    const bar = $("#apple-progress");
    const fill = $("#apple-progress-fill");
    const desc = $("#apple-status-text");
    const running = !!(job && job.status === "running");

    if (running) {
      badge.className = "badge serial";
      btext.textContent = "下载中 " + (job.percent || 0) + "%";
      bar.hidden = false;
      fill.style.width = Math.max(2, job.percent || 0) + "%";
      desc.textContent = job.detail || job.message || "正在下载 macOS 26C91…";
    } else if (st.ready) {
      badge.className = "badge ok";
      btext.textContent = "已就绪 " + st.present_count + "/" + st.total_count;
      bar.hidden = true;
      const gib = st.bytes_done ? (st.bytes_done / GIB).toFixed(2) + " GiB" : "";
      desc.textContent = "目录已验证完整（" + st.present_count + "/" + st.total_count + (gib ? "，" + gib : "") + "），安装时将直接复用、零重复下载。";
    } else {
      badge.className = "badge warn";
      btext.textContent = "未就绪 " + (st.present_count || 0) + "/" + (st.total_count || 7);
      bar.hidden = true;
      if (job && job.status === "error" && job.error) {
        desc.textContent = "下载中断：" + (job.error.message || "") + "（可点右侧按钮继续断点续传）";
      } else if (job && job.status === "stopped") {
        desc.textContent = job.message || "已暂停下载（断点已保留）";
      } else {
        desc.textContent = "当前目录尚未备齐（" + (st.present_count || 0) + "/" + (st.total_count || 7) + "）；点“下载 / 校验 macOS 26C91”即可提前下好备用。";
      }
    }
    dlBtn.disabled = running;
    pickBtn.disabled = running;
    dirInput.disabled = running;
    cancelBtn.hidden = !running;
  }

  function renderEnv(env) {
    const panel = $("#env-panel");
    const list = $("#env-list");
    $("#env-summary").textContent = env.label || "";
    list.innerHTML = "";
    (env.items || []).forEach((item) => {
      const li = document.createElement("li");
      const dot = document.createElement("span");
      dot.className = "env-dot" + (item.ok ? "" : " bad");
      dot.textContent = item.ok ? "✓" : "!";
      const text = document.createElement("div");
      const strong = document.createElement("strong");
      strong.textContent = item.title;
      const span = document.createElement("span");
      span.textContent = item.detail;
      text.appendChild(strong);
      text.appendChild(span);
      li.appendChild(dot);
      li.appendChild(text);
      list.appendChild(li);
    });
    panel.hidden = false;
  }

  function renderPorts(ports) {
    const sel = $("#opt-port-select");
    const current = sel.value;
    sel.innerHTML = "";
    const auto = document.createElement("option");
    auto.value = "";
    auto.textContent = ports.length ? "自动检测" : "自动检测（暂未发现串口）";
    sel.appendChild(auto);
    ports.forEach((p) => {
      const o = document.createElement("option");
      o.value = p;
      o.textContent = p;
      sel.appendChild(o);
    });
    if (current && ports.indexOf(current) >= 0) sel.value = current;
    else sel.value = "";
  }

  // ------------------------------------------------------------------ macOS size (mode A)
  function maxMacosGib() {
    const cap = state.capacity;
    if (cap && Number.isFinite(cap.max_macos_gib) && cap.max_macos_gib > 0) {
      return Math.min(HARD_MAX_GIB, Math.floor(cap.max_macos_gib));
    }
    return HARD_MAX_GIB;
  }

  function selectedGib() {
    const raw = parseInt($("#opt-gib").value, 10);
    return Number.isFinite(raw) ? raw : null;
  }

  function renderGibUI() {
    const num = $("#opt-gib");
    const range = $("#opt-gib-range");
    if (!num || !range) return;
    const max = maxMacosGib();
    const value = selectedGib();
    range.min = String(MIN_GIB);
    range.max = String(Math.max(MIN_GIB, max));
    if (value !== null && value >= MIN_GIB && value <= Math.max(MIN_GIB, max)) {
      range.value = String(value);
    }
    $$("#gib-presets .gib-preset").forEach((btn) => {
      const g = parseInt(btn.getAttribute("data-gib"), 10);
      btn.classList.toggle("selected", value === g);
      btn.disabled = g > max;
    });
    const warn = $("#gib-warning");
    let message = "";
    if (value === null) {
      message = "请填写整数 GiB（至少 " + MIN_GIB + " GiB）。";
    } else if (value < MIN_GIB) {
      message = "macOS 分区至少需要 " + MIN_GIB + " GiB（当前 " + value + " GiB）。";
    } else if (value > max) {
      if (state.capacity && Number.isFinite(state.capacity.max_macos_gib)) {
        message = "这台平板当前最多只能给 macOS 分 " + max + " GiB（再多会挤压安卓数据与系统空间）。";
      } else {
        message = "macOS 分区最多 " + HARD_MAX_GIB + " GiB。";
      }
    }
    if (warn) {
      warn.hidden = !message;
      warn.textContent = message;
    }
    const chosen = value !== null && value > 0 ? value : 0;
    let remainText = "--";
    const estimate = $("#gib-estimate");
    const capacityLine = $("#gib-capacity");
    const cap = state.capacity;
    if (cap && Number.isFinite(cap.userdata_total_bytes) && cap.userdata_total_bytes > 0) {
      const totalGib = cap.userdata_total_bytes / GIB;
      const remain = Math.max(0, totalGib - chosen);
      remainText = remain.toFixed(1);
      let line = "安卓数据分区共约 " + totalGib.toFixed(1) + " GiB";
      if (Number.isFinite(cap.required_keep_bytes) && cap.required_keep_bytes > 0) {
        line += "，其中安卓需保留约 " + (cap.required_keep_bytes / GIB).toFixed(1) + " GiB";
      }
      if (Number.isFinite(cap.max_macos_gib)) {
        line += "；安全上限 " + cap.max_macos_gib + " GiB";
      }
      line += "。";
      if (capacityLine) capacityLine.textContent = line;
    } else if (capacityLine) {
      capacityLine.textContent = "完成连接体检后，会按这台平板 userdata 的实际容量和已用空间，实时显示安卓剩余空间与 macOS 的安全上限。";
    }
    if (estimate) {
      const suffix = remainText === "--" ? "-- GiB（体检后显示）" : remainText + " GiB";
      estimate.textContent = "macOS 分得 " + chosen + " GiB / 安卓剩余约 " + suffix;
      estimate.classList.toggle("bad", !!message);
    }
    num.setAttribute("aria-invalid", message ? "true" : "false");
  }

  function setGib(value, clamp) {
    const num = $("#opt-gib");
    const max = maxMacosGib();
    let v = parseInt(value, 10);
    if (!Number.isFinite(v)) v = 128;
    if (clamp) v = Math.max(MIN_GIB, Math.min(Math.max(MIN_GIB, max), v));
    if (v < 0) v = 0;
    num.value = String(v);
    renderGibUI();
  }

  function renderJob(job) {
    const eraseChecked = !!($("#opt-erase-userdata") && $("#opt-erase-userdata").checked);
    const labels = (state.mode === "A" && eraseChecked)
      ? ["连接检测", "完整备份", "重划分区与准备", "写入与校验", "完成"]
      : (STEP_LABELS[state.mode] || STEP_LABELS.A);
    const lis = $$("#timeline li");
    lis.forEach((li, i) => {
      const lbl = li.querySelector(".tl-label");
      if (lbl) lbl.textContent = labels[i];
    });
    if (!job) { resetRunUI(); return; }

    const status = job.status;
    const busy = status === "running" || status === "paused";
    let done = 0, active = 0;
    if (status === "done") { done = 5; }
    else if (status === "running") { done = Math.max(0, job.step - 1); active = job.step; }
    else if (status === "paused") { done = Math.max(0, job.step - 1); active = job.step; }
    else if (status === "error" || status === "stopped") { done = Math.max(0, job.step - 1); }

    lis.forEach((li, i) => {
      const n = i + 1;
      li.classList.toggle("done", n <= done);
      li.classList.toggle("active", n === active && status !== "done");
      const dot = li.querySelector(".dot");
      if (dot) dot.textContent = n <= done ? "✓" : String(n);
    });

    const pct = Math.max(0, Math.min(100, Number(job.percent || 0)));
    $("#progress-num").textContent = pct + "%";
    const fill = $("#progress-fill");
    fill.style.width = pct + "%";
    fill.classList.toggle("active", status === "running");
    $("#progressbar").setAttribute("aria-valuenow", String(pct));

    const titles = {
      running: job.demo ? "演示进行中（合成盘）" : "正在执行",
      paused: job.pending === "confirm_write" ? "只读体检完成" : "等待你确认",
      done: "全部完成",
      error: "没有完成",
      stopped: "已安全停止"
    };
    $("#run-title").textContent = titles[status] || "准备就绪";
    $("#run-message").textContent = job.message || "";
    const detail = $("#run-detail");
    let detailText = job.detail || "";
    if (status === "running" && job.started_at) {
      const secs = Math.max(0, Math.floor(Date.now() / 1000 - job.started_at));
      const mm = String(Math.floor(secs / 60)).padStart(2, "0");
      const ss = String(secs % 60).padStart(2, "0");
      detailText = (detailText ? detailText + " · " : "") + `已耗时 ${mm}:${ss}（进行中）`;
    }
    if (detailText) { detail.textContent = detailText; detail.hidden = false; }
    else { detail.hidden = true; }

    // result card
    const rc = $("#result-card");
    if (status === "done") {
      rc.hidden = false;
      $("#result-title").textContent = job.demo ? "演示流程全部完成" : "全部完成";
      const ul = $("#result-list");
      ul.innerHTML = "";
      (job.summary || []).forEach((line) => {
        const li = document.createElement("li");
        li.textContent = line;
        ul.appendChild(li);
      });
      const creds = $("#result-creds");
      const rbtn = $("#reboot-tablet-btn");
      if (creds) creds.hidden = !!job.demo;
      if (rbtn) rbtn.hidden = !!job.demo;
    } else {
      rc.hidden = true;
    }

    // error box
    const eb = $("#error-box");
    if (status === "error" && job.error) {
      renderErrorBox(job.error);
      if (!$("#logs").open) $("#logs").open = true;
    } else {
      eb.hidden = true;
    }

    // logs
    const text = (job.logs || []).join("\n") || "还没有日志。";
    if (text !== state.lastLogs) {
      state.lastLogs = text;
      const pre = $("#log-pre");
      pre.textContent = text;
      if ($("#logs").open) pre.scrollTop = pre.scrollHeight;
    }

    // checkup result: pick up userdata capacity / safe ceiling for the mode A size card
    if (job && job.result && job.result.capacity) {
      state.capacity = job.result.capacity;
      const cur = selectedGib();
      if (cur === null || cur < MIN_GIB || cur > maxMacosGib()) {
        if (cur !== null) setGib(cur, true);
        else renderGibUI();
      } else {
        renderGibUI();
      }
    }
    if (job && job.result && job.result.requires_erase_userdata) {
      const capEl = $("#gib-capacity");
      if (capEl && !$("#opt-erase-userdata")?.checked) {
        capEl.textContent += "（检测到 Android userdata 已加密：正式写入前请勾选下方“允许清空已加密的 Android userdata”）";
      }
    }

    // buttons
    const startBtn = $("#start-btn");
    const demoBtn = $("#demo-btn");
    const cancelBtn = $("#cancel-btn");
    const readonly = $("#opt-readonly").checked;
    const gibBad = state.mode === "A" && (selectedGib() === null || selectedGib() < MIN_GIB || selectedGib() > maxMacosGib());
    startBtn.disabled = busy || state.demoRunning || gibBad;
    startBtn.textContent = readonly ? "开始只读体检" : "开始安装…";
    demoBtn.disabled = busy || state.demoRunning;
    demoBtn.textContent = state.demoRunning ? "演示进行中…" : "观看 A→B→C 演示（合成盘，不连真机）";
    cancelBtn.hidden = !(status === "paused" || (status === "running" && job.demo) || state.demoRunning);
    cancelBtn.disabled = status === "running" && !job.demo && !state.demoRunning;

    // modals driven by paused state
    if (status === "paused" && job.pending) {
      const sig = job.id + ":" + job.pending;
      if (state.modalSig !== sig && !state.modal) {
        state.modalSig = sig;
        if (job.pending === "confirm_write") openCheckupModal(job);
        else if (job.pending === "confirm_flash") openFlashModal(job);
      }
    } else if (status !== "paused") {
      state.modalSig = "";
    }
  }

  function resetRunUI() {
    $("#progress-num").textContent = "0%";
    $("#progress-fill").style.width = "0%";
    $("#progress-fill").classList.remove("active");
    $("#run-title").textContent = "准备就绪";
    $("#run-message").textContent = "选好安装方式后，点击下面的按钮开始。";
    $("#run-detail").hidden = true;
    $("#result-card").hidden = true;
    $("#error-box").hidden = true;
    $("#cancel-btn").hidden = true;
    $$("#timeline li").forEach((li, i) => {
      li.classList.remove("done", "active");
      const dot = li.querySelector(".dot");
      if (dot) dot.textContent = String(i + 1);
    });
  }

  function renderErrorBox(err) {
    $("#error-box").hidden = false;
    $("#error-title").textContent = err.title || "操作没有完成";
    const detail = err.detail || "";
    const msg = err.message || "";
    const isTechnical = /^[a-z0-9_]+:/i.test(msg) || /Error:|Traceback/i.test(msg);
    $("#error-message").textContent = isTechnical ? "操作遇到拦截，请看下方提示与解决建议。" : msg;
    $("#error-hint").textContent = err.hint ? "下一步建议：" + err.hint : "";
    const techWrap = $("#error-tech-wrap");
    const techPre = $("#error-tech");
    const techText = detail || (isTechnical ? msg : "");
    if (techWrap && techPre) {
      techWrap.hidden = !techText;
      techPre.textContent = techText;
    }
    const retryBtn = $("#retry-erase-btn");
    if (retryBtn) {
      const needErase = state.mode === "A" && /userdata_unknown|erase_userdata/i.test(msg + " " + detail);
      retryBtn.hidden = !needErase;
    }
    const retryUnlistedBtn = $("#retry-unlisted-btn");
    if (retryUnlistedBtn) {
      const needUnlisted = /accepted digest|firmware.*(mismatch|verification)/i.test(msg + " " + detail);
      retryUnlistedBtn.hidden = !needUnlisted;
    }
  }

  function showClientError(err) {
    renderErrorBox(err);
    $("#logs").open = true;
    const pre = $("#log-pre");
    const line = "[客户端] " + (err.title || "") + " " + (err.message || "");
    pre.textContent = (pre.textContent === "还没有日志。" ? "" : pre.textContent + "\n") + line;
    state.lastLogs = "";
  }

  // ------------------------------------------------------------------ modal
  function openModal(cfg) {
    state.modal = cfg;
    const modal = $("#modal");
    const card = modal.querySelector(".modal");
    card.classList.toggle("danger", !!cfg.danger);
    $("#modal-icon").textContent = cfg.danger ? "!" : "?";
    $("#modal-title").textContent = cfg.title || "确认";
    $("#modal-body").textContent = cfg.body || "";
    const ul = $("#modal-list");
    ul.innerHTML = "";
    if (cfg.list && cfg.list.length) {
      ul.hidden = false;
      cfg.list.forEach((line) => {
        const li = document.createElement("li");
        li.textContent = line;
        ul.appendChild(li);
      });
    } else { ul.hidden = true; }
    const eraseRow = $("#modal-erase-row");
    const eraseAck = $("#modal-erase-ack");
    if (eraseRow && eraseAck) {
      eraseAck.checked = false;
      eraseRow.hidden = !cfg.eraseRequired;
    }
    const ackRow = $("#modal-ack-row");
    const ack = $("#modal-ack");
    ack.checked = false;
    ackRow.hidden = !cfg.ackRequired;
    const cancel = $("#modal-cancel");
    const confirm = $("#modal-confirm");
    cancel.textContent = cfg.cancelText || "取消";
    confirm.textContent = cfg.confirmText || "确认";
    confirm.classList.toggle("danger", !!cfg.danger);
    const sync = () => {
      confirm.disabled = (!!cfg.ackRequired && !ack.checked) || (!!cfg.eraseRequired && eraseAck && !eraseAck.checked);
    };
    ack.onchange = sync;
    if (eraseAck) eraseAck.onchange = sync;
    sync();
    cancel.onclick = () => { const fn = cfg.onCancel; closeModal(); if (fn) fn(); };
    confirm.onclick = () => { const fn = cfg.onConfirm; const eraseOk = !!(eraseAck && eraseAck.checked); closeModal(); if (fn) fn(eraseOk); };
    modal.hidden = false;
    if (cfg.ackRequired) setTimeout(() => ack.focus(), 30); else setTimeout(() => confirm.focus(), 30);
  }

  function closeModal() {
    $("#modal").hidden = true;
    state.modal = null;
  }

  function modalOpen() { return !!state.modal; }

  function optionsPayload() {
    const gibRaw = parseInt($("#opt-gib").value, 10);
    const mir = $("#opt-apple-mirror").value.trim();
    const adir = $("#opt-apple-dir") ? $("#opt-apple-dir").value.trim() : "";
    const eraseEl = $("#opt-erase-userdata");
    const unlistedEl = $("#opt-unlisted-firmware");
    return {
      readonly_check: $("#opt-readonly").checked,
      verify_first: $("#opt-verify").checked,
      port: $("#opt-port").value.trim(),
      boot_image: $("#opt-boot-image").value.trim(),
      macos_gib: Number.isFinite(gibRaw) ? gibRaw : 128,
      apple_dir: adir,
      apple_mirror: mir,
      prebuilt_dir: $("#opt-prebuilt-dir").value.trim(),
      work_dir: $("#opt-workdir").value.trim(),
      erase_userdata: state.mode === "A" && !!(eraseEl && eraseEl.checked),
      allow_unlisted_firmware: !!(unlistedEl && unlistedEl.checked)
    };
  }

  function openWriteConfirmModal(onConfirm, onCancel) {
    openModal({
      title: "确认开始写入平板？",
      body: "接下来会向平板写入数据。请确认数据线已经插稳、电量充足，并且已经备份好平板里的重要资料。",
      list: [
        "会先完整备份分区表和引导，备份通过后才会开始写入",
        "不会改动受保护的分区，也不会触碰备用引导槽",
        "写入过程中请不要拔线、不要合盖休眠"
      ],
      ackRequired: true,
      danger: true,
      confirmText: "我已了解，开始写入",
      onConfirm: onConfirm,
      onCancel: onCancel || (() => {})
    });
  }

  function openCheckupModal(job) {
    const res = job.result || {};
    const needEraseInline = !!(res.requires_erase_userdata && !$("#opt-erase-userdata").checked);
    openModal({
      title: needEraseInline ? "检测到加密安卓，确认后即可继续分盘" : "只读体检完成，一切正常",
      body: needEraseInline
        ? "原厂安卓默认开启全盘加密，本次新建 macOS 分区需要清空原安卓数据区。请勾选下方确认框后再点继续。"
        : "刚才只读取了设备信息，没有写入任何数据。要现在继续写入吗？",
      list: job.summary || [],
      eraseRequired: needEraseInline,
      danger: needEraseInline,
      cancelText: "先不写入，退出",
      confirmText: "继续写入…",
      onConfirm: (eraseOk) => {
        if (eraseOk && $("#opt-erase-userdata")) {
          $("#opt-erase-userdata").checked = true;
        }
        openWriteConfirmModal(async () => {
          try {
            const payload = { ack_write: true };
            if (eraseOk) payload.erase_userdata = true;
            const resp = await api("/api/confirm-write", "POST", payload);
            if (resp.job && state.status) { state.status.job = resp.job; renderJob(resp.job); }
            await refreshStatus();
          } catch (err) { showClientError(err); }
        }, () => { openCheckupModal(job); });
      },
      onCancel: async () => {
        try { await api("/api/cancel", "POST", {}); } catch (e) {}
        await refreshStatus();
      }
    });
  }

  function openFlashModal(job) {
    const isDemo = !!job.demo;
    const bodyText = isDemo
      ? "演示里现在停在“写入引导”之前。真实流程中，你可以先测试引导镜像，确认能进系统后再固化。"
      : ((job.detail ? job.detail + "\n" : "") +
         "提示：① 如果是刚编出来的未知新引导，请先关机进 Fastboot 用 fastboot boot 试启动进桌面；② 如果是已经验证能亮机的镜像，可直接点右侧蓝色按钮固化。");
    openModal({
      title: "先免刷验证：引导还没有写入",
      body: bodyText,
      list: job.summary || [],
      cancelText: "稍后再固化（保留已装系统）",
      confirmText: isDemo ? "模拟验证通过，固化引导" : "我已确认能进系统，固化引导",
      onConfirm: async () => {
        try {
          const res = await api("/api/confirm-flash", "POST", {});
          if (res.job && state.status) { state.status.job = res.job; renderJob(res.job); }
          await refreshStatus();
        } catch (err) { showClientError(err); }
      },
      onCancel: async () => {
        try { await api("/api/cancel", "POST", {}); } catch (e) {}
        await refreshStatus();
      }
    });
  }

  // ------------------------------------------------------------------ actions
  function selectMode(mode) {
    state.mode = mode;
    $$(".mode-card").forEach((card) => {
      const on = card.getAttribute("data-mode") === mode;
      card.classList.toggle("selected", on);
      card.setAttribute("aria-checked", on ? "true" : "false");
    });
    const sizeCard = $("#mode-a-size");
    if (sizeCard) sizeCard.hidden = mode !== "A";
    const bootCard = $("#mode-c-boot");
    if (bootCard) bootCard.hidden = mode !== "C";
    const gib = $("#opt-gib");
    gib.disabled = mode !== "A";
    const eraseEl = $("#opt-erase-userdata");
    if (eraseEl) eraseEl.disabled = mode !== "A";
    renderGibUI();
    renderJob(state.status && state.status.job);
  }

  async function refreshStatus() {
    if (state.polling) return;
    state.polling = true;
    try {
      const st = await api("/api/status", "GET");
      renderStatus(st);
    } catch (err) {
      if (err && err.code === "unauthorized" || (err && /权限/.test(err.title || ""))) {
        showClientError(err);
      } else if (!state.booted) {
        showClientError(err);
      }
    } finally {
      state.polling = false;
      state.booted = true;
    }
  }

  async function onStartClick() {
    const readonly = $("#opt-readonly").checked;
    if (state.mode === "A") {
      const gib = selectedGib();
      const max = maxMacosGib();
      if (gib === null || gib < MIN_GIB || gib > max) {
        renderGibUI();
        const hint = (state.capacity && Number.isFinite(state.capacity.max_macos_gib))
          ? "当前这台平板最多可给 macOS 分 " + max + " GiB，最少 " + MIN_GIB + " GiB。"
          : "请先完成只读体检，或把容量填写在 " + MIN_GIB + "–" + HARD_MAX_GIB + " GiB 之间。";
        showClientError({ title: "macOS 分区大小不在允许范围内", message: "请调整 macOS 分区大小后再开始。", hint: hint });
        return;
      }
    }
    const body = { mode: state.mode, options: optionsPayload() };
    if (state.status && state.status.demo_only) body.demo = true;
    if (readonly) {
      body.ack_write = false;
      try {
        const res = await api("/api/run", "POST", body);
        if (res.job && state.status) { state.status.job = res.job; renderJob(res.job); }
        await refreshStatus();
      } catch (err) { showClientError(err); }
    } else {
      openWriteConfirmModal(async () => {
        body.ack_write = true;
        try {
          const res = await api("/api/run", "POST", body);
          if (res.job && state.status) { state.status.job = res.job; renderJob(res.job); }
          await refreshStatus();
        } catch (err) { showClientError(err); }
      });
    }
  }

  async function onDemoClick() {
    if (state.demoRunning) return;
    state.demoRunning = true;
    state.demoStop = false;
    $("#demo-btn").disabled = true;
    $("#cancel-btn").hidden = false;
    for (const mode of ["A", "B", "C"]) {
      if (state.demoStop) break;
      selectMode(mode);
      try {
        const res = await api("/api/run", "POST", {
          mode: mode, demo: true, auto: true,
          options: { readonly_check: false, verify_first: false, macos_gib: 128 }
        });
        if (res.job && state.status) { state.status.job = res.job; renderJob(res.job); }
      } catch (err) {
        showClientError(err);
        break;
      }
      const finished = await waitForIdle();
      if (!finished || state.demoStop) break;
    }
    state.demoRunning = false;
    state.demoStop = false;
    await refreshStatus();
  }

  function waitForIdle() {
    return new Promise((resolve) => {
      const tick = async () => {
        if (state.demoStop) { resolve(false); return; }
        await refreshStatus();
        const job = state.status && state.status.job;
        if (job && (job.status === "running" || job.status === "paused")) {
          setTimeout(tick, 350);
          return;
        }
        resolve(!!(job && job.status === "done"));
      };
      setTimeout(tick, 300);
    });
  }

  async function onCancelClick() {
    if (state.demoRunning) {
      state.demoStop = true;
      try { await api("/api/cancel", "POST", {}); } catch (e) {}
      await refreshStatus();
      return;
    }
    try {
      await api("/api/cancel", "POST", {});
      await refreshStatus();
    } catch (err) { showClientError(err); }
  }

  async function onRefreshClick(ev) {
    const btn = ev.currentTarget;
    btn.disabled = true;
    try {
      await api("/api/env/refresh", "POST", {});
      await refreshStatus();
    } catch (err) { showClientError(err); }
    finally { btn.disabled = false; }
  }

  // ------------------------------------------------------------------ wiring
  function init() {
    $$(".mode-card").forEach((card) => {
      card.addEventListener("click", () => selectMode(card.getAttribute("data-mode")));
    });
    $("#start-btn").addEventListener("click", onStartClick);
    $("#demo-btn").addEventListener("click", onDemoClick);
    $("#cancel-btn").addEventListener("click", onCancelClick);
    $("#refresh-btn").addEventListener("click", onRefreshClick);
    $("#opt-readonly").addEventListener("change", () => {
      if (state.status) renderJob(state.status.job);
    });
    $("#opt-port-select").addEventListener("change", (ev) => {
      $("#opt-port").value = ev.target.value;
    });
    const bootCand = $("#boot-candidate-select");
    const modeCInput = $("#mode-c-boot-input");
    const advBootInput = $("#opt-boot-image");
    if (bootCand && modeCInput && advBootInput) {
      bootCand.addEventListener("change", (ev) => {
        modeCInput.value = ev.target.value;
        advBootInput.value = ev.target.value;
      });
      modeCInput.addEventListener("input", () => { advBootInput.value = modeCInput.value; });
      advBootInput.addEventListener("input", () => { modeCInput.value = advBootInput.value; });
    }
    const resumeBtn = $("#resume-pending-btn");
    if (resumeBtn) {
      resumeBtn.addEventListener("click", () => {
        const banner = $("#pending-banner");
        const p = banner && banner.dataset.pendingPath;
        if (!p) return;
        selectMode("C");
        if (advBootInput) advBootInput.value = p;
        if (modeCInput) modeCInput.value = p;
        if ($("#opt-readonly")) $("#opt-readonly").checked = false;
        if ($("#opt-verify")) $("#opt-verify").checked = false;
        onStartClick();
      });
    }
    const retryEraseBtn = $("#retry-erase-btn");
    if (retryEraseBtn) {
      retryEraseBtn.addEventListener("click", () => {
        if ($("#opt-erase-userdata")) $("#opt-erase-userdata").checked = true;
        selectMode("A");
        onStartClick();
      });
    }
    const retryUnlistedBtn = $("#retry-unlisted-btn");
    if (retryUnlistedBtn) {
      retryUnlistedBtn.addEventListener("click", () => {
        if ($("#opt-unlisted-firmware")) $("#opt-unlisted-firmware").checked = true;
        onStartClick();
      });
    }
    const rebootBtn = $("#reboot-tablet-btn");
    if (rebootBtn) {
      rebootBtn.addEventListener("click", async () => {
        rebootBtn.disabled = true;
        const stEl = $("#reboot-status-text");
        try {
          const res = await api("/api/device/reboot", "POST", { target: "normal" });
          if (stEl) stEl.textContent = "已发送重启指令（" + (res.method || "ok") + "）：见黄色英文按电源键，音量键选 macOS/Android。";
        } catch (err) {
          if (stEl) stEl.textContent = err.message || "未检测到连接，请长按电源键+音量减 8 秒关机后再长按开机。";
        } finally {
          rebootBtn.disabled = false;
        }
      });
    }
    const appleDirEl = $("#opt-apple-dir");
    if (appleDirEl) {
      appleDirEl.addEventListener("input", () => {
        state.appleDirEdited = true;
      });
      appleDirEl.addEventListener("change", async () => {
        const dir = appleDirEl.value.trim();
        state.appleDirEdited = false;
        try {
          const res = await api("/api/apple/select", "POST", { dir: dir });
          if (res.apple) renderApple(res.apple);
        } catch (err) { showClientError(err); }
      });
      $("#apple-pick-btn").addEventListener("click", async () => {
        const btn = $("#apple-pick-btn");
        btn.disabled = true;
        try {
          const res = await api("/api/pick-dir", "POST", { initial: appleDirEl.value.trim() });
          if (!res.cancelled && res.path) {
            appleDirEl.value = res.path;
            state.appleDirEdited = false;
            const sel = await api("/api/apple/select", "POST", { dir: res.path });
            if (sel.apple) renderApple(sel.apple);
          }
        } catch (err) { showClientError(err); }
        finally { btn.disabled = false; }
      });
      $("#apple-dl-btn").addEventListener("click", async () => {
        const dir = appleDirEl.value.trim();
        try {
          const res = await api("/api/apple/download", "POST", { dir: dir });
          state.appleDirEdited = false;
          if (res.apple) renderApple(res.apple);
          await refreshStatus();
        } catch (err) { showClientError(err); }
      });
      $("#apple-cancel-btn").addEventListener("click", async () => {
        try {
          const res = await api("/api/apple/cancel", "POST", {});
          if (res.apple) renderApple(res.apple);
        } catch (err) { showClientError(err); }
      });
    }
    $$("#gib-presets .gib-preset").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.disabled) return;
        setGib(btn.getAttribute("data-gib"), true);
      });
    });
    $("#opt-gib-range").addEventListener("input", (ev) => {
      $("#opt-gib").value = String(parseInt(ev.target.value, 10));
      renderGibUI();
    });
    $("#opt-gib").addEventListener("input", () => {
      const raw = parseInt($("#opt-gib").value, 10);
      if (Number.isFinite(raw)) {
        const range = $("#opt-gib-range");
        range.value = String(Math.max(MIN_GIB, Math.min(HARD_MAX_GIB, raw)));
      }
      renderGibUI();
    });
    $("#opt-gib").addEventListener("change", () => { setGib($("#opt-gib").value, true); });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && modalOpen()) {
        const cfg = state.modal;
        closeModal();
        if (cfg && cfg.onCancel) cfg.onCancel();
      }
    });
    selectMode("A");
    refreshStatus();
    setInterval(() => { if (!document.hidden) refreshStatus(); }, 500);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();

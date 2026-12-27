(() => {
  const statusDot = document.getElementById("statusDot");
  const statusText = document.getElementById("statusText");
  const activeSessionBtn = document.getElementById("activeSessionBtn");
  const activeBackendTag = document.getElementById("activeBackendTag");
  const activeSessionName = document.getElementById("activeSessionName");
  const sessionCountEl = document.getElementById("sessionCount");
  const walkBtn = document.getElementById("walkBtn");
  const walkBtnTitle = document.getElementById("walkBtnTitle");
  const walkBtnSub = document.getElementById("walkBtnSub");
  const meterFill = document.getElementById("meterFill");
  const interruptBtn = document.getElementById("interruptBtn");
  const sendNowBtn = document.getElementById("sendNowBtn");
  const warmupBtn = document.getElementById("warmupBtn");
  const threshSlider = document.getElementById("threshSlider");
  const threshVal = document.getElementById("threshVal");
  const silenceSlider = document.getElementById("silenceSlider");
  const silenceVal = document.getElementById("silenceVal");
  const logEl = document.getElementById("log");
  const textForm = document.getElementById("textForm");
  const textInput = document.getElementById("textInput");
  const newBackend = document.getElementById("newBackend");
  const newWorkspace = document.getElementById("newWorkspace");
  const newSessionBtn = document.getElementById("newSessionBtn");
  const refreshBtn = document.getElementById("refreshBtn");
  const unifiedSessionsEl = document.getElementById("unifiedSessions");
  const autoPullToggle = document.getElementById("autoPullToggle");
  const backendFilters = document.getElementById("backendFilters");
  const replyAudio = document.getElementById("replyAudio");

  const tabButtons = document.querySelectorAll(".tab-btn");
  const panes = {
    inbox: document.getElementById("pane-inbox"),
    walk: document.getElementById("pane-walk"),
    sessions: document.getElementById("pane-sessions"),
    advanced: document.getElementById("pane-advanced"),
  };

  let walkActive = false;
  let state = "idle"; // idle | listening | recording | thinking | speaking
  let lastEventId = -1;
  let activeFilter = "all";
  let cachedSessions = [];
  let selectedSessionId = "";
  let pinnedTextSessionId = "";
  let pinnedVoiceSessionId = "";
  let playbackPollInFlight = false;
  let activePlayback = null; // { message_id, content_version, mode, segment_index, total_segments }
  let playbackRunSeq = 0;
  let mediaStream = null;
  let audioCtx = null;
  let analyser = null;
  let vadTimer = null;
  let recorder = null;
  let recordedChunks = [];
  let speechStartMs = 0;
  let lastLoudMs = 0;
  let wakeLock = null;
  let keepaliveOsc = null;

  const SILENT_WAV =
    "data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA";

  function switchTab(name) {
    if (name === "inbox") loadInbox();
    tabButtons.forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    Object.entries(panes).forEach(([k, el]) => el.classList.toggle("active", k === name));
  }

  tabButtons.forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
  activeSessionBtn.addEventListener("click", () => switchTab("sessions"));

  backendFilters.querySelectorAll(".chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      activeFilter = chip.dataset.filter;
      backendFilters.querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === chip));
      renderSessions();
    });
  });

  function setStatus(newState, label) {
    state = newState;
    statusDot.className = "dot" + (newState !== "idle" ? " " + newState : "");
    statusText.textContent = label;
    walkBtn.className = walkActive ? newState : "";

    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
      walkBtnTitle.textContent="Dictate";
      walkBtnSub.textContent="Keyboard mic";
    } else if (!walkActive) {
      walkBtnTitle.textContent = "Start Walk";
      walkBtnSub.textContent = "Tap to listen";
    } else if (newState === "listening") {
      walkBtnTitle.textContent = "Listening";
      walkBtnSub.textContent = "Tap to stop";
    } else if (newState === "recording") {
      walkBtnTitle.textContent = "Hearing you";
      walkBtnSub.textContent = "Pause to send";
    } else if (newState === "thinking") {
      walkBtnTitle.textContent = "Thinking…";
      walkBtnSub.textContent = "Waiting on agent";
    } else if (newState === "speaking") {
      walkBtnTitle.textContent = "Speaking";
      walkBtnSub.textContent = "Auto-resumes after";
    }

    sendNowBtn.classList.toggle("hidden", newState !== "recording");
    interruptBtn.classList.toggle("hidden", !walkActive || (newState !== "speaking" && newState !== "recording"));
  }

  function addMessage(role, text, meta = "") {
    if (!text) return;
    const empty = logEl.querySelector(".empty-state");
    if (empty) empty.remove();
    const div = document.createElement("div");
    div.className = "msg " + role;
    if (meta) {
      const m = document.createElement("div");
      m.className = "meta";
      m.textContent = meta;
      div.appendChild(m);
    }
    const body = document.createElement("div");
    body.textContent = text;
    div.appendChild(body);
    logEl.appendChild(div);
    logEl.scrollTop = logEl.scrollHeight;
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function renderSessions() {
    unifiedSessionsEl.innerHTML = "";
    const filtered = activeFilter === "all"
      ? cachedSessions
      : cachedSessions.filter((s) => s.backend === activeFilter);

    filtered.forEach((s) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "session-item" + (s.is_active ? " active" : "");
      btn.innerHTML = `<span class="title"><span class="num">#${s.index}</span>${escapeHtml(s.title)}</span><span class="pill">${escapeHtml(s.backend)}</span>`;
      btn.onclick = async () => {
        if (s.id) {
          await fetch("/api/sessions/select", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ session_id: s.id }),
          });
        } else {
          await fetch("/api/sessions/attach", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(s),
          });
        }
        addMessage("assistant", `Switched to #${s.index} ${s.title}.`, "Session");
        await refreshState();
        switchTab("walk");
      };
      unifiedSessionsEl.appendChild(btn);
    });
  }

  async function refreshState() {
    const res = await fetch("/api/state");
    const data = await res.json();
    const previous = selectedSessionId;
    const active = data.active_session || {backend:"Walk", title:"Choose project"};
    if (data.mobile_only) {
      backendFilters.hidden = true;
      backendFilters.style.display = newBackend.style.display = "none";
      document.getElementById("firstRun").hidden = Boolean(active.id);
      if (!active.id) switchTab("sessions");
    }
    if (active && active.id) {
      selectedSessionId = active.id;
    }
    activeBackendTag.textContent = active.backend;
    activeSessionName.textContent = active.title;

    if (lastEventId < 0 && typeof data.latest_event_id === "number") {
      lastEventId = data.latest_event_id;
    }

    const prevWs = newWorkspace.value;
    newWorkspace.innerHTML = "";
    (data.workspaces || []).forEach((w) => {
      const opt = document.createElement("option");
      opt.value = w;
      opt.textContent = w;
      newWorkspace.appendChild(opt);
    });
    if (data.mobile_only && !active.id) {
      const choose = new Option("Select a project…", "", true, true);
      choose.disabled = true;
      newWorkspace.prepend(choose);
      newWorkspace.value = "";
    }
    if (prevWs) newWorkspace.value = prevWs;
    else if (active.cwd) {
      const folder = active.cwd.split(/[\\/]/).pop();
      if ([...newWorkspace.options].some((o) => o.value === folder)) {
        newWorkspace.value = folder;
      }
    }

    cachedSessions = data.unified_sessions || [];
    sessionCountEl.textContent = cachedSessions.length ? String(cachedSessions.length) : "";
    renderSessions();
    if (active.id && previous !== active.id) {
      if (!textInput.value.trim()) pinnedTextSessionId = "";
      await loadHistory(active.id);
    }
  }

  const nowPlaying = document.getElementById("nowPlaying");
  const togglePlay = document.getElementById("togglePlay");
  const answers = document.getElementById("answers");
  let pausedByUser = false;
  let pausedMessage = "";
  let firstHistorySeq;
  async function loadHistory(id, older = false) {
    const page = await fetch("/api/mobile/history/" + encodeURIComponent(id) +
      (older ? "?before_seq=" + firstHistorySeq : ""));
    if (!page.ok || selectedSessionId !== id) return;
    const rows = (await page.json()).messages;
    if (selectedSessionId !== id) return;
    const old = older ? [...logEl.childNodes] : [];
    logEl.replaceChildren();
    firstHistorySeq = rows[0]?.seq;
    if (rows.length === 40) {
      const more = document.createElement("button");
      more.className = "btn"; more.textContent = "Earlier messages";
      more.onclick = () => { more.remove(); loadHistory(id, true); };
      logEl.append(more);
    }
    rows.forEach(m => addMessage(m.role, m.markdown_text, m.role === "user" ? "You" : "Agent"));
    logEl.append(...old);
    if (older) logEl.scrollTop = 0;
    if (!logEl.childElementCount) addMessage("assistant","Ready for your first message.");
  }

  async function loadInbox() {
    const res = await fetch("/api/mobile/inbox");
    if (!res.ok) return;
    const items = (await res.json()).answers;
    answers.replaceChildren();
    if (!items.length) answers.textContent = "Completed Walk Codex answers will appear here.";
    for (const item of items) {
      const card = document.createElement("article");
      card.innerHTML = '<div class="answer-meta"></div><details><summary></summary><p></p></details><div class="answer-actions"><button class="btn">Listen</button><button class="btn primary">Reply</button></div>';
      card.querySelector(".answer-meta").textContent = item.title + " · " + new Date(item.created_at).toLocaleString();
      card.querySelector("summary").textContent = item.body.slice(0,100) + (item.body.length>100?"…":"");
      card.querySelector("p").textContent = item.body;
      const [listen,reply] = card.querySelectorAll("button");
      listen.onclick = async () => {
        if (state === "recording" || state === "thinking") return;
        cancelPlayback();
        replyAudio.src = SILENT_WAV; replyAudio.play().catch(()=>{});
        await postPlaybackControl("play", item.id);
        if (item.session_id !== selectedSessionId && walkActive) stopWalk();
        pausedByUser=false; setupMediaSession(); switchTab("walk"); await pollPlayback(true, item.id);
      };
      reply.onclick = async () => {
        if (textInput.value.trim() && pinnedTextSessionId && pinnedTextSessionId !== item.session_id) {
          window.alert("Send or clear the current draft before changing conversations."); return;
        }
        const selected = await fetch("/api/sessions/select",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({session_id:item.session_id})});
        if (!selected.ok) return;
        await refreshState();
        if (selectedSessionId !== item.session_id) return;
        pinnedTextSessionId = item.session_id;
        switchTab("walk"); textInput.focus();
      };
      answers.append(card);
    }
  }
  document.getElementById("reloadInbox").onclick = loadInbox;

  function cancelPlayback() {
    playbackRunSeq++;
    replyAudio.onended = replyAudio.onerror = null;
    replyAudio.pause(); activePlayback = null;
  }
  async function pauseAudio() {
    pausedByUser=true;
    const old = activePlayback;
    pausedMessage=old?.message_id || "";
    const offset = replyAudio.currentTime || 0;
    cancelPlayback();
    if (old) await postPlaybackAck(old.message_id,{event:"paused",segment_index:old.segment_index,offset_sec:offset,content_version:old.content_version});
    togglePlay.textContent="Play"; nowPlaying.textContent="Paused"; finishSpeakingState();
  }
  async function resumeAudio() {
    pausedByUser=false;
    replyAudio.src=SILENT_WAV;replyAudio.play().catch(()=>{});
    const id=pausedMessage;
    pausedMessage="";
    if (id) await postPlaybackControl("resume", id);
    else {
      const data=await (await fetch("/api/playback")).json();
      const paused=data.queue.find(q=>q.session_id===selectedSessionId && q.state==="paused");
      if (paused) await postPlaybackControl("resume",paused.message_id);
    }
    await pollPlayback(true,id);
  }
  async function skipAudio() {
    const id = activePlayback?.message_id || pausedMessage;
    if (!id) return;
    cancelPlayback(); pausedByUser=false; pausedMessage="";
    await postPlaybackControl("skip",id); finishSpeakingState(); await pollPlayback(true);
  }
  togglePlay.onclick=()=>activePlayback?pauseAudio():resumeAudio();
  document.getElementById("skipAudio").onclick=skipAudio;

  async function postPlaybackAck(messageId, payload) {
    const res = await fetch(`/api/playback/${encodeURIComponent(messageId)}/ack`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (res.status === 409) {
      return { stale: true, res };
    }
    if (!res.ok) {
      return { ok: false, res };
    }
    const data = await res.json().catch(() => ({}));
    return { ok: true, stale: false, data };
  }

  async function postPlaybackControl(action, message_id) {
    try {
      const response = await fetch("/api/playback/control", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, message_id }),
      });
      if (!response.ok) nowPlaying.textContent = "Control unavailable";
    } catch (_) {}
  }

  function finishSpeakingState() {
    if (walkActive) {
      setTimeout(() => {
        if (walkActive && !activePlayback && state !== "recording" && state !== "thinking") {
          setStatus("listening", "Listening");
        }
      }, 250);
    } else if (state === "speaking") {
      setStatus("idle", "Idle");
    }
  }

  async function playSegmentFromQueue(item, runSeq) {
    const messageId = item.message_id;
    const contentVersion = Number(item.content_version || 1);
    const mode = item.mode || "full";
    const segIndex = Number(item.segment_index || 0);

    if (runSeq !== playbackRunSeq) return;
    nowPlaying.textContent = (item.project || "Walk") + " · " + (segIndex+1) + "/" + (item.total_segments || "…");
    togglePlay.textContent = "Pause";
    setStatus("speaking", "Preparing");
    setupMediaSession(item);
    activePlayback = {
      message_id: messageId,
      content_version: contentVersion,
      mode,
      segment_index: segIndex,
      total_segments: Number(item.total_segments || 0),
    };

    try {
      const segUrl = `/api/playback/${encodeURIComponent(messageId)}/segments/${segIndex}?content_version=${encodeURIComponent(contentVersion)}&mode=${encodeURIComponent(mode)}`;
      const segRes = await fetch(segUrl);
      if (runSeq !== playbackRunSeq) return;

      if (segRes.status === 409) {
        activePlayback = null;
        await pollPlayback(true);
        return;
      }
      if (!segRes.ok) {
        activePlayback = null;
        finishSpeakingState();
        return;
      }

      const segData = await segRes.json();
      if (runSeq !== playbackRunSeq) return;

      const totalSegments = Number(segData.total_segments || item.total_segments || 1);
      if (segData.status === "failed" || !segData.audio_url) {
        activePlayback = null;
        finishSpeakingState();
        return;
      }

      activePlayback.total_segments = totalSegments;
      setStatus("speaking", "Speaking");
      replyAudio.src = segData.audio_url;
      replyAudio.onloadedmetadata = () => {
        if (item.offset_sec > 0 && runSeq === playbackRunSeq) replyAudio.currentTime = item.offset_sec;
      };

      let startedAcked = false;
      replyAudio.onended = async () => {
        if (runSeq !== playbackRunSeq) return;
        const segAck = await postPlaybackAck(messageId, {
          event: "segment_completed",
          segment_index: segIndex,
          offset_sec: 0,
          content_version: contentVersion,
        });
        if (segAck.stale) {
          activePlayback = null;
          await pollPlayback(true);
          return;
        }
        if (segIndex + 1 < totalSegments) {
          await playSegmentFromQueue(
            {
              ...item,
              segment_index: segIndex + 1, offset_sec: 0,
              total_segments: totalSegments,
              content_version: contentVersion,
              mode,
            },
            runSeq,
          );
          return;
        }
        const doneAck = await postPlaybackAck(messageId, {
          event: "answer_completed",
          segment_index: segIndex,
          offset_sec: 0,
          content_version: contentVersion,
        });
        activePlayback = null;
        togglePlay.textContent="Play"; nowPlaying.textContent="Finished";
        if (doneAck.stale) {
          await pollPlayback(true);
          return;
        }
        finishSpeakingState();
        if (!walkActive) await pollPlayback(true);
      };

      replyAudio.onerror = () => {
        if (runSeq !== playbackRunSeq) return;
        activePlayback = null;
        togglePlay.textContent="Play";nowPlaying.textContent="Audio unavailable";
        finishSpeakingState();
      };

      try {
        await replyAudio.play();
        if (runSeq !== playbackRunSeq) return;
        if (!startedAcked) {
          startedAcked = true;
          const startAck = await postPlaybackAck(messageId, {
            event: "started",
            segment_index: segIndex,
            offset_sec: 0,
            content_version: contentVersion,
          });
          if (startAck.stale) {
            replyAudio.pause();
            activePlayback = null;
            await pollPlayback(true);
            return;
          }
        }
      } catch (_) {
        // Wait for a new user gesture instead of repeatedly asking Safari to autoplay.
        if (runSeq === playbackRunSeq) {
          pausedByUser=true; pausedMessage=messageId;
          togglePlay.textContent="Play"; nowPlaying.textContent="Tap Play to hear this answer";
        }
        if (runSeq === playbackRunSeq) {
          activePlayback = null;
          finishSpeakingState();
        }
      }
    } catch (_) {
      if (runSeq === playbackRunSeq) {
        activePlayback = null;
        finishSpeakingState();
      }
    }
  }

  async function pollPlayback(force = false, preferredId = "") {
    if (!force && (!autoPullToggle || !autoPullToggle.checked)) return;
    if (pausedByUser || activePlayback || playbackPollInFlight) return;
    if (state === "recording" || state === "thinking" || (state === "speaking" && !force)) return;
    let current = null;
    playbackPollInFlight = true;
    try {
      const res = await fetch("/api/playback");
      if (!res.ok) return;
      const data = await res.json();
      current = preferredId ? data.queue.find(q => q.message_id === preferredId)
        : data.queue.find(q => q.session_id === selectedSessionId && q.state === "playing")
          || data.queue.find(q => q.session_id === selectedSessionId && q.state === "queued")
          || data.current;
    } catch (_) {
      return;
    } finally {
      playbackPollInFlight = false;
    }
    if (!current || pausedByUser || activePlayback) return;
    if (current.session_id && current.session_id !== selectedSessionId) {
      nowPlaying.textContent = "Answer in Inbox · " + (current.project || "other session");
      if (!preferredId) return;
      if (walkActive) stopWalk();
    }
    if (current.state !== "queued" && current.state !== "playing") return;
    if (
      activePlayback &&
      activePlayback.message_id === current.message_id &&
      Number(activePlayback.content_version) === Number(current.content_version || 1) &&
      state === "speaking"
    ) {
      return;
    }
    if (state === "recording" || state === "thinking") return;
    playbackRunSeq += 1;
    await playSegmentFromQueue(current, playbackRunSeq);
  }

  async function pollBackgroundAnswers() {
    if (!autoPullToggle || !autoPullToggle.checked) return;
    if (state !== "recording" && state !== "thinking" && lastEventId >= 0) {
      try {
        const res = await fetch(`/api/events?since=${lastEventId}`);
        if (res.ok) {
          const data = await res.json();
          const events = data.events || [];
          if (typeof data.latest_event_id === "number" && data.latest_event_id > lastEventId) {
            lastEventId = data.latest_event_id;
          }
          events.forEach((ev) => {
            if (ev.reply_text) {
              addMessage("assistant", ev.reply_text, (ev.backend || "AGENT").toUpperCase());
            }
          });
        }
      } catch (_) {}
    }
    await pollPlayback(false);
  }

  function pickRecorderMime() {
    const candidates = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/aac"];
    for (const m of candidates) {
      if (window.MediaRecorder && MediaRecorder.isTypeSupported(m)) return m;
    }
    return "";
  }

  async function requestWakeLock() {
    try {
      if ("wakeLock" in navigator) wakeLock = await navigator.wakeLock.request("screen");
    } catch (_) {}
  }

  function startSilentKeepalive() {
    if (!audioCtx || keepaliveOsc) return;
    try {
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.frequency.value = 180;
      gain.gain.value = 0.00005;
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.start();
      keepaliveOsc = osc;
    } catch (_) {}
  }

  function setupMediaSession(item = {}) {
    if (!("mediaSession" in navigator)) return;
    try {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: item.project || "Walk",
        artist: item.provider || "Codex",
        album: nowPlaying.textContent,
      });
    } catch (_) {}
    for (const [action, handler] of Object.entries({pause:pauseAudio,play:resumeAudio,nexttrack:skipAudio})) {
      try {navigator.mediaSession.setActionHandler(action,handler);} catch (_) {}
    }
  }

  async function startWalk() {
    if (!selectedSessionId) {switchTab("sessions");return;}
    if (activePlayback) await pauseAudio();
    pausedByUser=false;
    try {
      replyAudio.src = SILENT_WAV;
      await replyAudio.play().catch(() => {});
      replyAudio.pause();

      audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      if (audioCtx.state === "suspended") await audioCtx.resume();
      startSilentKeepalive();
      await requestWakeLock();
      setupMediaSession();

      mediaStream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      const src = audioCtx.createMediaStreamSource(mediaStream);
      analyser = audioCtx.createAnalyser();
      analyser.fftSize = 1024;
      src.connect(analyser);

      walkActive = true;
      setStatus("listening", "Listening");
      startVadLoop();
    } catch (err) {
      addMessage("assistant", `Mic error: ${err.message}`, "Error");
      stopWalk();
    }
  }

  function stopWalk() {
    if(activePlayback) pauseAudio();
    walkActive = false;
    if (vadTimer) { clearInterval(vadTimer); vadTimer = null; }
    if (recorder && recorder.state === "recording") {
      try { recorder.stop(); } catch (_) {}
    }
    recorder = null;
    if (mediaStream) {
      mediaStream.getTracks().forEach((t) => t.stop());
      mediaStream = null;
    }
    if (keepaliveOsc) {
      try { keepaliveOsc.stop(); } catch (_) {}
      keepaliveOsc = null;
    }
    if (wakeLock) {
      wakeLock.release().catch(() => {});
      wakeLock = null;
    }
    replyAudio.pause();
    meterFill.style.width = "0%";
    setStatus("idle", "Idle");
  }

  function interruptSpeaking() {
    playbackRunSeq += 1;
    const interrupted = activePlayback;
    activePlayback = null;
    replyAudio.pause();
    replyAudio.currentTime = 0;
    if (interrupted) {
      postPlaybackControl("interrupt");
    }
    if (recorder && recorder.state === "recording") {
      recorder.onstop = null;
      try { recorder.stop(); } catch (_) {}
    }
    if (walkActive) setStatus("listening", "Listening");
  }

  function startRecording() {
    if (!selectedSessionId) return;
    if (!mediaStream || state !== "listening") return;
    pinnedVoiceSessionId = selectedSessionId;
    recordedChunks = [];
    const mime = pickRecorderMime();
    recorder = mime ? new MediaRecorder(mediaStream, { mimeType: mime }) : new MediaRecorder(mediaStream);
    recorder.ondataavailable = (e) => {
      if (e.data && e.data.size > 0) recordedChunks.push(e.data);
    };
    recorder.onstop = async () => {
      const blob = new Blob(recordedChunks, { type: recorder.mimeType || "audio/webm" });
      recordedChunks = [];
      if (!walkActive || blob.size < 1200) {
        if (walkActive) setStatus("listening", "Listening");
        return;
      }
      await submitVoiceBlob(blob);
    };
    recorder.start(200);
    speechStartMs = performance.now();
    lastLoudMs = speechStartMs;
    setStatus("recording", "Hearing you");
  }

  function finishRecording() {
    if (recorder && recorder.state === "recording") recorder.stop();
  }

  function startVadLoop() {
    const buf = new Float32Array(analyser.fftSize);
    let loudStreak = 0;

    vadTimer = setInterval(() => {
      if (!walkActive || !analyser) return;
      analyser.getFloatTimeDomainData(buf);
      let sum = 0;
      for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
      const rms = Math.sqrt(sum / buf.length);
      meterFill.style.width = Math.min(100, Math.round(rms * 650)) + "%";

      const threshold = parseFloat(threshSlider.value);
      const silenceMs = parseFloat(silenceSlider.value) * 1000;
      const now = performance.now();

      if (state === "listening") {
        if (rms >= threshold) {
          loudStreak++;
          if (loudStreak >= 3) {
            loudStreak = 0;
            startRecording();
          }
        } else {
          loudStreak = 0;
        }
      } else if (state === "recording") {
        if (rms >= threshold * 0.85) lastLoudMs = now;
        const elapsed = now - speechStartMs;
        const quietFor = now - lastLoudMs;
        if ((quietFor >= silenceMs && elapsed >= 500) || elapsed >= 45000) {
          finishRecording();
        }
      }
    }, 60);
  }

  async function submitVoiceBlob(blob) {
    const targetSessionId = pinnedVoiceSessionId || selectedSessionId;
    pinnedVoiceSessionId = "";
    setStatus("thinking", "Thinking…");
    try {
      const fd = new FormData();
      const ext = (blob.type || "").includes("mp4") ? "mp4" : "webm";
      fd.append("audio", blob, `turn.${ext}`);
      if (targetSessionId) {
        fd.append("session_id", targetSessionId);
      }
      const res = await fetch("/api/voice-turn", { method: "POST", body: fd });
      const rawText = await res.text();
      let data;
      try {
        data = JSON.parse(rawText);
      } catch (_) {
        throw new Error(`HTTP ${res.status}: ${rawText.slice(0, 120)}`);
      }
      if (!res.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
      await handleTurnResponse(data);
    } catch (err) {
      addMessage("assistant", `Voice error: ${err.message}`, "Error");
      if (walkActive) setStatus("listening", "Listening");
    }
  }

  async function handleTurnResponse(data) {
    if (data.transcript) {
      addMessage("user", data.transcript, data.session_title);
    }
    if (data.reply_text) {
      const t = data.timing_ms || {};
      const timingStr = [
        data.auto_pulled ? "Auto-pulled" : "",
        t.stt_ms ? `STT ${(t.stt_ms / 1000).toFixed(1)}s` : "",
        t.agent_ms ? `Agent ${(t.agent_ms / 1000).toFixed(1)}s` : "",
        t.tts_ms ? `TTS ${(t.tts_ms / 1000).toFixed(1)}s` : "",
      ].filter(Boolean).join(" · ");
      addMessage("assistant", data.reply_text, timingStr || data.backend.toUpperCase());
    }
    await refreshState();

    if (data.audio_url) {
      setStatus("speaking", "Speaking");
      replyAudio.src = data.audio_url;
      replyAudio.onended = () => {
        if (walkActive) {
          setTimeout(() => {
            if (walkActive) setStatus("listening", "Listening");
          }, 250);
        } else {
          setStatus("idle", "Idle");
        }
      };
      replyAudio.onerror = () => setStatus(walkActive ? "listening" : "idle", walkActive ? "Listening" : "Idle");
      try {
        await replyAudio.play();
      } catch (_) {
        if (walkActive) setStatus("listening", "Listening");
      }
    } else {
      setStatus(walkActive ? "listening" : "idle", walkActive ? "Listening" : "Idle");
      await pollPlayback(true);
    }
  }

  walkBtn.addEventListener("click", () => (walkActive ? stopWalk() : startWalk()));
  interruptBtn.addEventListener("click", interruptSpeaking);
  sendNowBtn.addEventListener("click", finishRecording);

  warmupBtn.addEventListener("click", async () => {
    warmupBtn.disabled = true;
    warmupBtn.textContent = "Warming…";
    try {
      await fetch("/api/warmup", { method: "POST" });
      warmupBtn.textContent = "Voice ready";
    } catch (_) {
      warmupBtn.textContent = "Warmup failed";
    } finally {
      setTimeout(() => {
        warmupBtn.disabled = false;
        warmupBtn.textContent = "Warm up voice";
      }, 1500);
    }
  });

  threshSlider.addEventListener("input", () => {
    threshVal.textContent = parseFloat(threshSlider.value).toFixed(3);
  });
  silenceSlider.addEventListener("input", () => {
    silenceVal.textContent = parseFloat(silenceSlider.value).toFixed(1) + "s";
  });

  textInput.addEventListener("focus", () => {
    if (!pinnedTextSessionId && selectedSessionId) {
      pinnedTextSessionId = selectedSessionId;
    }
  });
  textInput.addEventListener("input", () => {
    if (!textInput.value.trim()) {pinnedTextSessionId = ""; return;}
    if (!pinnedTextSessionId && selectedSessionId) {
      pinnedTextSessionId = selectedSessionId;
    }
  });

  textForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = textInput.value.trim();
    if (!text) return;
    if (!selectedSessionId) {switchTab("sessions");return;}
    if (pinnedTextSessionId && pinnedTextSessionId !== selectedSessionId) {
      window.alert("This draft belongs to a different conversation. Switch back or clear the draft.");return;
    }
    const targetSessionId = pinnedTextSessionId || selectedSessionId;
    pinnedTextSessionId = "";
    textInput.value = "";
    if (activePlayback) await pauseAudio();
    pausedByUser = false;
    replyAudio.src = SILENT_WAV;
    replyAudio.play().catch(() => {});
    setStatus("thinking", "Thinking…");
    try {
      const res = await fetch("/api/text-turn", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text,
          speak: true,
          ...(targetSessionId ? { session_id: targetSessionId } : {}),
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Send failed");
      await handleTurnResponse(data);
    } catch (err) {
      if (!textInput.value) {textInput.value=text; pinnedTextSessionId=targetSessionId;}
      addMessage("assistant", "Check history before retrying. " + err.message, "Delivery uncertain");
      setStatus(walkActive ? "listening" : "idle", walkActive ? "Listening" : "Idle");
    }
  });

  newSessionBtn.addEventListener("click", async () => {
    if (!newWorkspace.value) { newWorkspace.focus(); return; }
    const direct = newBackend.value === "walk-app-server";
    const post = async (url, body) => {
      const res = await fetch(url, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Session request failed");
      return data;
    };
    newSessionBtn.disabled = true;
    try {
      const cwd = newWorkspace.value;
      if (direct) {
        const { session } = await post("/api/direct/sessions", { cwd });
        await post("/api/sessions/select", { session_id: session.id });
      } else {
        await post("/api/sessions/new", { backend: newBackend.value, cwd });
      }
      await refreshState();
      switchTab("walk");
    } catch (err) {
      window.alert(err.message);
    } finally {
      newSessionBtn.disabled = false;
    }
  });

  refreshBtn.addEventListener("click", refreshState);
  if (!navigator.mediaDevices?.getUserMedia) {
    walkBtnTitle.textContent="Dictate";
    walkBtnSub.textContent="Keyboard mic";
    walkBtn.addEventListener("click", e => {
      e.stopImmediatePropagation();textInput.focus();
    },true);
  }
  refreshState();
  setInterval(pollBackgroundAnswers, 2500);
})();

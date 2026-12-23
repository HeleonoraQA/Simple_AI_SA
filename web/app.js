(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const feedEl = $("event-feed");
  const answerEl = $("answer");
  const requirementsEl = $("requirements");
  const statusBox = $("status-box");
  const statusText = $("status-text");
  const lastIdEl = $("last-event-id");
  const runBtn = $("run-btn");

  // Локальное состояние одного прогона: аргументы инструментов и текст источников.
  const toolArgs = new Map();
  const sourceCache = new Map();

  function setStatus(text, state) {
    statusText.textContent = text;
    statusBox.dataset.state = state;
  }

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    })[ch]);
  }

  function pretty(value) {
    try {
      return JSON.stringify(value, null, 2);
    } catch (_) {
      return String(value);
    }
  }

  function clearPlaceholder(container) {
    const placeholder = container.querySelector(".empty");
    if (placeholder) placeholder.remove();
  }

  function summarize(name, data) {
    const d = data && typeof data === "object" ? data : {};
    switch (name) {
      case "meta":
        return `model: ${d.model ?? "—"} · request_id: ${d.request_id ?? "—"}`;
      case "tool_start":
        return `вызов ${d.name ?? "?"} · ${pretty(d.arguments ?? {})}`;
      case "tool_end": {
        const result = d.result ?? {};
        const quote = toolArgs.get(d.tool_call_id)?.quote;
        const parts = [
          `${d.name ?? "?"} → ${result.status ?? "?"}`,
          result.source_id ? `source_id: ${result.source_id}` : "",
          Number.isFinite(result.char_start)
            ? `char_start: ${result.char_start}, char_end: ${result.char_end}`
            : "",
          quote ? `цитата: «${quote}»` : "",
          d.sop ? `SOP: ${d.sop}` : "",
        ];
        return parts.filter(Boolean).join(" · ");
      }
      case "requirements":
        return `получено требований: ${(d.requirements ?? []).length}`;
      case "token":
        return `+${(d.delta ?? "").length} символов · ${(d.delta ?? "").slice(0, 60)}`;
      case "comment":
        return `heartbeat: ${d.text ?? "ping"}`;
      case "error":
        return `${d.error_class ?? "error"}: ${d.message ?? ""}`;
      case "done":
        return `finish_reason: ${d.finish_reason ?? "—"}`;
      default:
        return pretty(d).slice(0, 240);
    }
  }

  function addFeedItem(name, data, eventId) {
    clearPlaceholder(feedEl);

    const item = document.createElement("article");
    item.className = "event-card";
    item.dataset.event = name;

    const head = document.createElement("div");
    head.className = "event-head";
    head.innerHTML =
      `<span class="badge">${escapeHtml(name)}</span>` +
      (eventId ? `<span class="event-id">${escapeHtml(eventId)}</span>` : "") +
      `<span class="time">${new Date().toLocaleTimeString()}</span>`;

    const summary = document.createElement("div");
    summary.className = "event-summary";
    summary.textContent = summarize(name, data);

    const details = document.createElement("details");
    const detailsSummary = document.createElement("summary");
    detailsSummary.textContent = "JSON события";
    const pre = document.createElement("pre");
    pre.className = "json";
    pre.textContent = pretty(data);
    details.append(detailsSummary, pre);

    item.append(head, summary, details);
    feedEl.appendChild(item);
    feedEl.scrollTop = feedEl.scrollHeight;
  }

  function appendToken(delta) {
    answerEl.textContent += delta;
    answerEl.scrollTop = answerEl.scrollHeight;
  }

  async function attachSourceExcerpt(card, trace) {
    const box = document.createElement("div");
    box.className = "trace";
    box.innerHTML = '<div class="muted">Загрузка фрагмента источника…</div>';
    card.appendChild(box);

    const start = Number(trace.char_start);
    const end = Number(trace.char_end);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) {
      box.innerHTML = '<div class="muted">Нет корректных char_start/char_end.</div>';
      return;
    }

    try {
      if (!sourceCache.has(trace.source_id)) {
        const response = await fetch(`/sources/${encodeURIComponent(trace.source_id)}`);
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        sourceCache.set(trace.source_id, await response.json());
      }

      const source = sourceCache.get(trace.source_id);
      const text = source.content ?? "";
      const actual = text.slice(start, end);
      const declared = trace.quote ?? "";
      const matches = actual === declared;
      const contextStart = Math.max(0, start - 120);
      const contextEnd = Math.min(text.length, end + 120);
      const before = text.slice(contextStart, start);
      const after = text.slice(end, contextEnd);

      box.innerHTML =
        `<div class="trace-title">Трассировка · ${escapeHtml(trace.source_id)}</div>` +
        `<div>char_start: <code>${start}</code> · char_end: <code>${end}</code></div>` +
        `<div class="quote">цитата из события: «${escapeHtml(declared)}»</div>` +
        `<div class="chip ${matches ? "ok" : "bad"}">` +
        `${matches ? "совпадает со срезом" : "НЕ совпадает со срезом"}</div>` +
        `<div class="source-text">…${escapeHtml(before)}<mark>${escapeHtml(actual)}</mark>${escapeHtml(after)}…</div>`;
    } catch (error) {
      box.innerHTML = `<div class="chip bad">не удалось загрузить источник: ${escapeHtml(error.message)}</div>`;
    }
  }

  function renderRequirement(req) {
    clearPlaceholder(requirementsEl);

    const card = document.createElement("article");
    card.className = "req-card";
    const us = req.user_story ?? {};
    const ac = req.acceptance_criteria ?? {};
    const trace = req.traceability ?? {};
    const verified = String(trace.verification ?? "").toUpperCase() === "OK";

    const questions = (req.open_questions ?? [])
      .map((q) => {
        const owner = q.owner ? ` — <b>Кому:</b> ${escapeHtml(q.owner)}` : "";
        const reason = q.reason ? ` — <b>Почему:</b> ${escapeHtml(q.reason)}` : "";
        return `<li>${escapeHtml(q.question)}${owner}${reason}</li>`;
      })
      .join("");

    card.innerHTML =
      `<h3>${escapeHtml(req.id)} — ${escapeHtml(req.title)}</h3>` +
      `<div class="req-meta">` +
      `<span class="chip">приоритет: ${escapeHtml(req.priority)}</span>` +
      `<span class="chip">статус: ${escapeHtml(req.status)}</span>` +
      `<span class="chip ${verified ? "ok" : "bad"}">verify: ${escapeHtml(trace.verification)}</span>` +
      `</div>` +
      `<div><b>User story:</b> Как ${escapeHtml(us.role)}, я хочу ${escapeHtml(us.goal)}, чтобы ${escapeHtml(us.value)}.</div>` +
      `<ul>` +
      `<li><b>Given</b> ${escapeHtml(ac.given)}</li>` +
      `<li><b>When</b> ${escapeHtml(ac.when)}</li>` +
      `<li><b>Then</b> ${escapeHtml(ac.then)}</li>` +
      `</ul>` +
      (questions ? `<div><b>Открытые вопросы:</b><ul>${questions}</ul></div>` : "");

    requirementsEl.appendChild(card);
    requirementsEl.scrollTop = requirementsEl.scrollHeight;
    void attachSourceExcerpt(card, trace);
  }

  function dispatch(name, data, eventId) {
    const d = data && typeof data === "object" ? data : {};

    if (eventId) lastIdEl.textContent = eventId;

    if (name === "comment") {
      setStatus("Пауза между событиями · heartbeat", "work");
    } else if (name === "tool_start") {
      toolArgs.set(d.tool_call_id, d.arguments ?? {});
      setStatus(`Инструмент: ${d.name ?? "?"}`, "work");
    } else if (name === "token") {
      appendToken(d.delta ?? "");
    } else if (name === "requirements") {
      (d.requirements ?? []).forEach(renderRequirement);
      setStatus(`Требований получено: ${(d.requirements ?? []).length}`, "work");
    } else if (name === "error") {
      setStatus(`Ошибка: ${d.message ?? ""}`, "error");
    } else if (name === "done") {
      const ok = d.finish_reason === "stop";
      setStatus(`Завершено: ${d.finish_reason ?? "—"}`, ok ? "done" : "error");
    }

    addFeedItem(name, data, eventId);
  }

  function handleFrame(frame, lastId) {
    let name = null;
    let id = lastId;
    const dataLines = [];

    for (const rawLine of frame.split("\n")) {
      const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
      if (!line) continue;

      if (line.startsWith(":")) {
        dispatch("comment", { text: line.slice(1).trim() }, null);
        continue;
      }
      if (line.startsWith("id:")) {
        id = line.slice(3).trim();
        continue;
      }
      if (line.startsWith("event:")) {
        name = line.slice(6).trim();
        continue;
      }
      if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).replace(/^ /, ""));
      }
    }

    if (!name && dataLines.length === 0) return id;

    const rawData = dataLines.join("\n");
    let data = rawData;
    try {
      data = JSON.parse(rawData);
    } catch (_) {
      // Оставляем текст как есть, если сервер прислал не JSON.
    }
    dispatch(name || "message", data, id);
    return id;
  }

  function reset() {
    toolArgs.clear();
    sourceCache.clear();
    lastIdEl.textContent = "—";
    answerEl.textContent = "";
    feedEl.innerHTML = '<p class="empty">Ожидание первого события…</p>';
    requirementsEl.innerHTML = '<p class="empty">Требования появятся после события requirements.</p>';
    setStatus("Готов к запуску", "idle");
  }

  async function run() {
    const message = $("message").value.trim();
    if (!message) {
      setStatus("Введите вопрос агенту", "error");
      return;
    }

    runBtn.disabled = true;
    reset();
    setStatus("Подключение к /chat/stream…", "work");

    const payload = {
      message,
      mock: $("mock").checked,
      include_context: true,
    };
    // Замедление выдерживает случайную паузу 2–5 с между ЛЮБЫМИ событиями.
    // Heartbeat появится, только если тишина превысит 15 с (в этом режиме — нет).
    if ($("slow").checked) {
      payload.event_delay_min_ms = 2000;
      payload.event_delay_max_ms = 5000;
    }

    const requestId = $("request-id").value.trim();
    if (requestId) payload.request_id = requestId;

    try {
      const response = await fetch("/chat/stream", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "text/event-stream",
        },
        body: JSON.stringify(payload),
      });

      if (!response.ok) {
        setStatus(`HTTP ${response.status}: ${await response.text()}`, "error");
        return;
      }
      if (!response.body) {
        setStatus("Браузер не поддерживает потоковое чтение ответа", "error");
        return;
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      let lastId = null;

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
        let separator;
        while ((separator = buffer.indexOf("\n\n")) !== -1) {
          const frame = buffer.slice(0, separator);
          buffer = buffer.slice(separator + 2);
          lastId = handleFrame(frame, lastId);
        }
      }

      buffer += decoder.decode();
      if (buffer.trim()) lastId = handleFrame(buffer, lastId);

      if (statusBox.dataset.state === "work") {
        setStatus("Поток закрыт", "done");
      }
    } catch (error) {
      setStatus(`Ошибка чтения потока: ${error.message}`, "error");
      addFeedItem("client_error", { message: error.message }, null);
    } finally {
      runBtn.disabled = false;
    }
  }

  runBtn.addEventListener("click", run);
  reset();
})();

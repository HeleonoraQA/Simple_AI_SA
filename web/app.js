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
  const uploadFileEl = $("upload-file");
  const uploadBtn = $("upload-btn");
  const sourceSelect = $("source-select");
  const extractBtn = $("extract-btn");
  const viewBtn = $("view-btn");
  const resetMemoryBtn = $("reset-memory-btn");
  const sourceInfoEl = $("source-info");
  const storedRequirementsEl = $("stored-requirements");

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

  function setEmpty(container, text) {
    container.innerHTML = `<p class="empty">${escapeHtml(text)}</p>`;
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
      case "conflicts":
        return `последний источник: ${d.latest_source_id ?? "—"} · противоречий: ${(d.conflicts ?? []).length}`;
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

  function renderRequirement(req, container = requirementsEl) {
    clearPlaceholder(container);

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

    const story = [us.role, us.goal, us.value].some(Boolean)
      ? `<div><b>User story:</b> Как ${escapeHtml(us.role)}, я хочу ${escapeHtml(us.goal)}, чтобы ${escapeHtml(us.value)}.</div>`
      : "";
    const criteria = [ac.given, ac.when, ac.then].some(Boolean)
      ? `<ul>` +
        (ac.given ? `<li><b>Given</b> ${escapeHtml(ac.given)}</li>` : "") +
        (ac.when ? `<li><b>When</b> ${escapeHtml(ac.when)}</li>` : "") +
        (ac.then ? `<li><b>Then</b> ${escapeHtml(ac.then)}</li>` : "") +
        `</ul>`
      : "";

    card.innerHTML =
      `<h3>${escapeHtml(req.id)} — ${escapeHtml(req.title)}</h3>` +
      `<div class="req-meta">` +
      `<span class="chip">приоритет: ${escapeHtml(req.priority)}</span>` +
      `<span class="chip">статус: ${escapeHtml(req.status)}</span>` +
      `<span class="chip ${verified ? "ok" : "bad"}">verify: ${escapeHtml(trace.verification)}</span>` +
      (req.attributed_to ? `<span class="chip">автор: ${escapeHtml(req.attributed_to)}</span>` : "") +
      (req.owned_by ? `<span class="chip">ответственный: ${escapeHtml(req.owned_by)}</span>` : "") +
      `</div>` +
      story +
      criteria +
      (questions ? `<div><b>Открытые вопросы:</b><ul>${questions}</ul></div>` : "");

    container.appendChild(card);
    container.scrollTop = container.scrollHeight;
    void attachSourceExcerpt(card, trace);
  }

  function renderConflict(item, container = requirementsEl) {
    clearPlaceholder(container);

    const card = document.createElement("article");
    card.className = "req-card";
    const renderSide = (side, label) =>
      `<div><b>${label}:</b> ${escapeHtml(side.source_id)} ` +
      `[${escapeHtml(side.char_start)}..${escapeHtml(side.char_end)}]` +
      ` · <b>кому принадлежит:</b> ${escapeHtml(side.attributed_to ?? "автор не указан")}` +
      `<div class="quote">«${escapeHtml(side.quote)}»</div></div>`;

    card.innerHTML =
      `<h3>Противоречие — ${escapeHtml(item.reason)}</h3>` +
      `<div class="req-meta"><span class="chip bad">verify: OK (обе стороны)</span></div>` +
      renderSide(item.new, "Последний источник") +
      renderSide(item.old, "Ранее подтверждённое требование");

    container.appendChild(card);
    container.scrollTop = container.scrollHeight;
    void attachSourceExcerpt(card, item.new);
    void attachSourceExcerpt(card, item.old);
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
    } else if (name === "conflicts") {
      (d.conflicts ?? []).forEach(renderConflict);
      setStatus(`Противоречий найдено: ${(d.conflicts ?? []).length}`, "work");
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

  async function refreshSources(selected) {
    const response = await fetch("/sources");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    const items = data.sources ?? [];
    sourceSelect.innerHTML = "";
    for (const item of items) {
      const option = document.createElement("option");
      option.value = item.source_id;
      option.textContent = `${item.source_id} (${item.size_bytes} байт)`;
      sourceSelect.appendChild(option);
    }
    if (selected && items.some((item) => item.source_id === selected)) {
      sourceSelect.value = selected;
    }
    sourceInfoEl.textContent = items.length
      ? `Файлов в sources/: ${items.length}. Выберите источник и нажмите «Извлечь требования».`
      : "Каталог sources/ пуст — добавьте файл meeting.";
    return items;
  }

  async function uploadFile() {
    const file = uploadFileEl.files?.[0];
    if (!file) {
      setStatus("Выберите файл meeting (.txt или .md)", "error");
      return;
    }
    uploadBtn.disabled = true;
    setStatus(`Загрузка ${file.name}…`, "work");
    try {
      const content = await file.text();
      let response = await fetch("/sources", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source_id: file.name, content, overwrite: false }),
      });
      if (response.status === 409 && window.confirm(`Файл ${file.name} уже существует. Перезаписать?`)) {
        response = await fetch("/sources", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ source_id: file.name, content, overwrite: true }),
        });
      }
      const body = await response.json();
      if (!response.ok) {
        setStatus(`Ошибка загрузки: ${body.detail ?? response.status}`, "error");
        return;
      }
      sourceCache.clear();
      await refreshSources(body.source_id);
      sourceInfoEl.textContent =
        `Добавлен ${body.source_id} (${body.size_bytes} байт) · последний источник: ${body.latest_source_id}`;
      setStatus(`Файл добавлен: ${body.source_id}`, "done");
      uploadFileEl.value = "";
    } catch (error) {
      setStatus(`Ошибка загрузки: ${error.message}`, "error");
    } finally {
      uploadBtn.disabled = false;
    }
  }

  async function extractRequirements() {
    const sourceId = sourceSelect.value;
    if (!sourceId) {
      setStatus("Выберите источник для извлечения требований", "error");
      return;
    }
    extractBtn.disabled = true;
    setEmpty(storedRequirementsEl, `Извлечение требований из ${sourceId}…`);
    setStatus(`Извлечение требований из ${sourceId}…`, "work");
    try {
      const response = await fetch(`/sources/${encodeURIComponent(sourceId)}/extract`, { method: "POST" });
      const body = await response.json();
      if (!response.ok) {
        setEmpty(storedRequirementsEl, "Не удалось извлечь требования.");
        setStatus(`Ошибка извлечения: ${body.detail ?? response.status}`, "error");
        return;
      }
      sourceCache.clear();
      setEmpty(storedRequirementsEl, "");
      const items = body.requirements ?? [];
      items.forEach((req) => renderRequirement(req, storedRequirementsEl));
      if (!items.length) setEmpty(storedRequirementsEl, "В источнике не найдено подтверждённых реплик.");
      sourceInfoEl.textContent = `Из ${sourceId} извлечено и сохранено требований: ${items.length}.`;
      setStatus(`Извлечено требований: ${items.length}`, "done");
    } catch (error) {
      setStatus(`Ошибка извлечения: ${error.message}`, "error");
    } finally {
      extractBtn.disabled = false;
    }
  }

  async function viewStoredRequirements() {
    viewBtn.disabled = true;
    setStatus("Загрузка сохранённых требований…", "work");
    try {
      const response = await fetch("/requirements");
      const body = await response.json();
      if (!response.ok) throw new Error(body.detail ?? `HTTP ${response.status}`);
      const items = body.requirements ?? [];
      setEmpty(storedRequirementsEl, "");
      items.forEach((req) => renderRequirement(req, storedRequirementsEl));
      if (!items.length) setEmpty(storedRequirementsEl, "Сохранённых требований пока нет — извлеките их из источника.");
      setStatus(`Сохранённых требований: ${items.length}`, "done");
    } catch (error) {
      setStatus(`Ошибка просмотра: ${error.message}`, "error");
    } finally {
      viewBtn.disabled = false;
    }
  }

  async function resetMemory() {
    if (!window.confirm(
      "Удалить из памяти все требования, конфликты и решения по ним? Файлы в sources/ останутся без изменений."
    )) {
      return;
    }
    resetMemoryBtn.disabled = true;
    setStatus("Очистка памяти…", "work");
    try {
      const response = await fetch("/memory/reset", { method: "POST" });
      const body = await response.json();
      if (!response.ok) throw new Error(body.detail ?? `HTTP ${response.status}`);
      setEmpty(storedRequirementsEl, "Память очищена — извлеките требования из источников заново.");
      setEmpty(requirementsEl, "Требования появятся после события requirements.");
      const cleared = body.cleared ?? {};
      const remaining = body.remaining ?? {};
      sourceInfoEl.textContent =
        `Память очищена: удалено узлов ${cleared.nodes ?? 0}, рёбер ${cleared.edges ?? 0}. ` +
        `Файлы sources/ сохранены (${remaining.sources ?? "—"}).`;
      setStatus("Память очищена", "done");
    } catch (error) {
      setStatus(`Ошибка очистки: ${error.message}`, "error");
    } finally {
      resetMemoryBtn.disabled = false;
    }
  }

  uploadBtn.addEventListener("click", uploadFile);
  extractBtn.addEventListener("click", extractRequirements);
  viewBtn.addEventListener("click", viewStoredRequirements);
  resetMemoryBtn.addEventListener("click", resetMemory);
  void refreshSources().catch((error) => {
    sourceInfoEl.textContent = `Не удалось загрузить список источников: ${error.message}`;
  });
  runBtn.addEventListener("click", run);
  reset();
})();

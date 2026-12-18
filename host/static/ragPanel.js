/**
 * AI help panel. Any page of a host application can load it (one <script> + one <link>, optional window.RAG_PANEL).
 * question -> /api/rag/ask (host checks the session, then relays to the local RAG sidecar) -> answer + evidence + routing.
 */
(function () {
  if (window.__ragPanelLoaded) return;
  window.__ragPanelLoaded = true;

  // Page-level settings: the host page sets window.RAG_PANEL before loading this script.
  //   { title, subtitle, hint, tooltip, examples: [question, ...], apiBase }
  var CFG = window.RAG_PANEL || {};
  var API = CFG.apiBase || "/api/rag";
  var EXAMPLES = CFG.examples || [];
  var LEVEL_LABEL = { "public": "공개", "internal": "내부", "restricted": "제한", "secret": "비밀" };

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function build() {
    var fab = el("button", "rag-fab", CFG.title || "AI 도움말");
    fab.type = "button";
    fab.title = CFG.tooltip || "문서·데이터 질문";

    var panel = el("div", "rag-panel");
    panel.style.display = "none";
    var head = el("div", "rag-head");
    head.appendChild(el("span", "rag-title", CFG.title || "AI 도움말"));
    head.appendChild(el("span", "rag-sub", CFG.subtitle || "답변 Claude · 제한 등급은 로컬 모델"));
    var close = el("button", "rag-close", "×");
    close.type = "button";
    head.appendChild(close);

    var log = el("div", "rag-log");
    var chips = el("div", "rag-chips");
    EXAMPLES.forEach(function (q) {
      var c = el("button", "rag-chip", q);
      c.type = "button";
      c.addEventListener("click", function () { input.value = q; send(); });
      chips.appendChild(c);
    });
    if (CFG.hint) log.appendChild(el("div", "rag-hint", CFG.hint));
    log.appendChild(chips);

    var llmSel = el("select", "rag-llm");
    [["claude", "답변 모델: Claude"], ["local", "답변 모델: Qwen(로컬)"]].forEach(function (o) {
      var op = el("option", null, o[1]); op.value = o[0]; llmSel.appendChild(op);
    });
    // optional structured extraction (sidecar profile "extract"): hidden when the profile has none
    var specRow = el("div", "rag-spec-row");
    specRow.style.display = "none";
    var methodSel = el("select", "rag-method");
    var specLbl = el("span", "rag-spec-lbl");
    var specBtn = el("button", "rag-chip");
    specBtn.type = "button";
    specRow.appendChild(specLbl);
    specRow.appendChild(methodSel);
    specRow.appendChild(specBtn);
    var extractCfg = null, extractLoaded = false;
    // loaded on first open, not at page load: the user's session may not exist yet when the script runs
    function loadExtract() {
      if (extractLoaded) return;
      extractLoaded = true;
      fetch(API + "/extract/sources", { method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin", body: "{}" }).then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); }).then(function (cfg) {
      if (!cfg || !(cfg.sources || []).length) return;
      extractCfg = cfg;
      specLbl.textContent = cfg.label;
      specBtn.textContent = cfg.button;
      cfg.sources.forEach(function (m) { var op = el("option", null, m.title); op.value = m.id; methodSel.appendChild(op); });
      specRow.style.display = "";
    }).catch(function () { extractLoaded = false; });
    }

    var form = el("div", "rag-form");
    var input = el("textarea", "rag-input");
    input.rows = 2;
    input.maxLength = 1000;
    input.placeholder = "질문을 입력하고 Enter (줄바꿈 Shift+Enter)";
    var btn = el("button", "rag-send", "질문");
    btn.type = "button";
    form.appendChild(input);
    form.appendChild(btn);

    panel.appendChild(head);
    panel.appendChild(log);
    panel.appendChild(specRow);
    panel.appendChild(llmSel);
    panel.appendChild(form);
    document.body.appendChild(fab);
    document.body.appendChild(panel);

    fab.addEventListener("click", function () {
      var open = panel.style.display === "none";
      panel.style.display = open ? "flex" : "none";
      if (open) { loadExtract(); input.focus(); }
    });
    close.addEventListener("click", function () { panel.style.display = "none"; });
    btn.addEventListener("click", send);
    input.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
    });

    var busy = false;
    function send() {
      var q = input.value.trim();
      if (!q || busy) return;
      busy = true;
      btn.disabled = true;
      input.value = "";
      log.appendChild(el("div", "rag-q", q));
      var pending = el("div", "rag-a rag-pending", "자료를 찾고 답을 쓰는 중…");
      log.appendChild(pending);
      log.scrollTop = log.scrollHeight;
      var t0 = Date.now();
      var slow = setTimeout(function () {
        pending.textContent = "답을 쓰는 중… 제한 등급 질문은 외부로 보내지 않고 로컬 모델이 답하므로 CPU 에서는 1~3분 걸릴 수 있습니다.";
      }, 8000);
      fetch(API + "/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ question: q, llm: llmSel.value })
      })
        .then(function (r) { return r.json().catch(function () { return { status: "error", answer: "응답을 읽지 못했습니다(" + r.status + ")." }; }); })
        .then(function (d) { render(pending, d, Date.now() - t0); })
        .catch(function () { render(pending, { status: "error", answer: "도움말 서버에 연결하지 못했습니다." }, 0); })
        .then(function () { clearTimeout(slow); busy = false; btn.disabled = false; log.scrollTop = log.scrollHeight; });
    }

    specBtn.addEventListener("click", function () {
      if (busy || !methodSel.value) return;
      busy = true; btn.disabled = true;
      log.appendChild(el("div", "rag-q", extractCfg.button + ": " + methodSel.options[methodSel.selectedIndex].text));
      var box = el("div", "rag-a rag-pending", "문서에서 항목을 뽑는 중…");
      log.appendChild(box); log.scrollTop = log.scrollHeight;
      fetch(API + "/extract", { method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin",
        body: JSON.stringify({ source: methodSel.value, llm: llmSel.value }) })
        .then(function (r) { return r.json(); })
        .then(function (d) { renderSpec(box, d); })
        .catch(function () { box.className = "rag-a rag-warn"; box.textContent = "초안을 만들지 못했습니다."; })
        .then(function () { busy = false; btn.disabled = false; log.scrollTop = log.scrollHeight; });
    });

    function renderSpec(box, d) {
      box.className = "rag-a" + (d.status === "ok" ? "" : " rag-warn");
      box.textContent = "";
      if (d.status !== "ok" || !d.draft) { box.textContent = d.answer || ("초안 생성에 실패했습니다(" + d.status + ")."); return; }
      var cols = extractCfg.columns;  // [[key, header], ...] from the profile
      var tbl = el("table", "rag-spec");
      var hr = el("tr");
      cols.forEach(function (c) { hr.appendChild(el("th", null, c[1])); });
      tbl.appendChild(hr);
      (d.draft.items || []).forEach(function (it) {
        var tr = el("tr");
        cols.forEach(function (c) { var v = it[c[0]]; tr.appendChild(el("td", null, v == null ? "" : String(v))); });
        tbl.appendChild(tr);
      });
      box.appendChild(el("div", "rag-text", (d.draft.title || "초안") + " · " + d.llm + " · " + d.seconds + "초"));
      box.appendChild(tbl);
      box.appendChild(el("div", "rag-hint", "AI 초안입니다. 원문과 대조해 검토·확정하세요."));
    }

    /** Sensitivity level, answering model and permission-filter result (sidecar `route`). */
    function renderRoute(box, r) {
      if (!r) return;
      var who = r.llm === "claude" ? "답변 Claude(외부 API)" : "답변 로컬 Qwen(이 PC 밖으로 안 나감)";
      var line = el("div", "rag-route" + (r.forced_local ? " rag-route-local" : ""));
      line.appendChild(el("b", null, "민감 등급 " + (r.level_label || r.level)));
      line.appendChild(document.createTextNode(" · " + who + (r.site ? " · " + r.site + " 권한 자료만 검색" : "")));
      if (r.forced_local) {
        line.appendChild(el("div", null, (r.stage === "tool"
          ? "도구 조회 결과가 제한 등급이라 Claude 에는 보내지 않고 로컬 모델이 이어서 답했습니다 — "
          : "제한 등급이라 'Claude' 선택을 무시하고 로컬 모델로 보냈습니다 — ") + (r.reasons || []).join(", ")));
      }
      if (r.blocked) {
        line.appendChild(el("div", "rag-route-block", "권한 필터: 상위 후보 " + r.blocked + "건이 권한 밖(다른 사업장) 자료라 검색 전에 제외했습니다. (데모 표시 — 운영에서는 감사 로그에만 남김)"));
      }
      if (r.audit_id) line.appendChild(el("div", "rag-route-audit", "감사 기록 " + r.audit_id + " (질문·보낸 근거·제외 건·모델)"));
      box.appendChild(line);
    }

    function render(box, d, ms) {
      box.className = "rag-a" + (d.status === "ok" ? "" : " rag-warn");
      box.textContent = "";
      renderRoute(box, d.route);
      box.appendChild(el("div", "rag-text", d.answer || ""));
      (d.tools || []).forEach(function (t) {
        box.appendChild(el("div", "rag-tool" + (t.denied ? " rag-tool-denied" : ""),
          (t.denied ? "도구 거절: " : "도구 조회: ") + t.tool + (t.menu ? " [" + t.menu + "]" : "") + "(" + JSON.stringify(t.input) + ") → "
          + (t.error ? t.error : t.rows + "건") + " · 내 세션 권한으로 실행"
          + (t.level && !t.error ? " · 결과 등급 " + (LEVEL_LABEL[t.level] || t.level) + (t.sent_to_claude ? "(Claude 로 보냄)" : "(Claude 로 안 보냄)") : "")));
      });
      var sources = d.sources || [];
      if (sources.length) {
        var det = el("details", "rag-src");
        det.appendChild(el("summary", null, "근거 자료 " + sources.length + "건" + (ms ? " · " + (ms / 1000).toFixed(1) + "초" : "")));
        sources.forEach(function (s) {
          var row = el("div", "rag-src-row");
          row.appendChild(el("b", null, "[" + s.n + "] " + s.title));
          if (s.sensitivity && s.sensitivity !== "public") row.appendChild(el("span", "rag-lv rag-lv-" + s.sensitivity, LEVEL_LABEL[s.sensitivity] || s.sensitivity));
          row.appendChild(el("span", "rag-score", " 유사도 " + s.score));
          row.appendChild(el("div", "rag-snip", s.snippet));
          det.appendChild(row);
        });
        box.appendChild(det);
      }
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", build);
  else build();
})();

// pytestgen-ai Web Playground (Live SSE streaming via POST /api/playground/stream)

const elements = {
  providerSelect: document.getElementById("provider-select"),
  apiKeyInput: document.getElementById("api-key-input"),
  quotaBadge: document.getElementById("quota-badge"),
  samplesList: document.getElementById("samples-list"),
  fileUpload: document.getElementById("file-upload"),
  filenameInput: document.getElementById("filename-input"),
  lineCount: document.getElementById("line-count"),
  verifyCheckbox: document.getElementById("verify-checkbox"),
  branchCheckbox: document.getElementById("branch-checkbox"),
  sampleDescription: document.getElementById("sample-description"),
  sourceEditor: document.getElementById("source-editor"),
  sourceHighlightWrap: document.getElementById("source-highlight-wrap"),
  sourceHighlight: document.getElementById("source-highlight"),
  statusText: document.getElementById("status-text"),
  generateBtn: document.getElementById("generate-btn"),
  outputFilename: document.getElementById("output-filename"),
  fileTypeBadge: document.getElementById("file-type-badge"),
  copyBtn: document.getElementById("copy-btn"),
  downloadBtn: document.getElementById("download-btn"),
  stepperPanel: document.getElementById("stepper-panel"),
  stepperDetail: document.getElementById("stepper-detail"),
  errorBanner: document.getElementById("error-banner"),
  metricsBar: document.getElementById("metrics-bar"),
  metricTests: document.getElementById("metric-tests"),
  metricLineCov: document.getElementById("metric-line-cov"),
  barLineCov: document.getElementById("bar-line-cov"),
  metricBranchCov: document.getElementById("metric-branch-cov"),
  barBranchCov: document.getElementById("bar-branch-cov"),
  metricRetries: document.getElementById("metric-retries"),
  bugsPanel: document.getElementById("bugs-panel"),
  bugsList: document.getElementById("bugs-list"),
  emptyState: document.getElementById("empty-state"),
  outputCodeWrap: document.getElementById("output-code-wrap"),
  outputCode: document.getElementById("output-code"),
};

const STEP_ORDER = ["ast_parsed", "generating", "verifying", "self_healing", "complete"];
const STEP_ELEMENTS = Object.fromEntries(
  STEP_ORDER.map((name) => [name, document.querySelector(`.step[data-step="${name}"]`)])
);

let samples = [];
let latestTestCode = "";
let latestTestFilename = "test_module.py";
let activeStepName = "ast_parsed";
let currentVerifyEnabled = true;
let lastServerQuota = null;

function renderQuotaBadge(quota) {
  if (!elements.quotaBadge) return;
  const hasByok = Boolean(elements.apiKeyInput.value.trim());

  elements.quotaBadge.classList.remove("quota-ok", "quota-low", "quota-exhausted", "quota-byok");

  if (hasByok || (quota && quota.unlimited)) {
    elements.quotaBadge.textContent = "BYOK · Unlimited";
    elements.quotaBadge.classList.add("quota-byok");
    return;
  }

  if (!quota) {
    elements.quotaBadge.textContent = "Free quota ready";
    elements.quotaBadge.classList.add("quota-ok");
    return;
  }

  lastServerQuota = quota;
  const remaining = quota.remaining ?? 0;
  const limit = quota.limit ?? 5;
  elements.quotaBadge.textContent = `${remaining} / ${limit} free runs left`;

  if (remaining <= 0) {
    elements.quotaBadge.classList.add("quota-exhausted");
  } else if (remaining <= 2) {
    elements.quotaBadge.classList.add("quota-low");
  } else {
    elements.quotaBadge.classList.add("quota-ok");
  }
}

async function fetchQuota() {
  try {
    const apiKey = elements.apiKeyInput.value.trim();
    const headers = apiKey ? { "X-LLM-API-Key": apiKey } : {};
    const resp = await fetch("/api/quota", { headers });
    if (!resp.ok) return;
    const data = await resp.json();
    renderQuotaBadge(data);
  } catch {
    renderQuotaBadge(lastServerQuota);
  }
}

// --- PyCharm-Style Python Syntax Highlighter (Zero Dependencies) ---

const PYTHON_TOKEN_RE =
  /(#[^\n]*)|((?:[fFrRbBuU]{0,2})(?:"""[\s\S]*?"""|'''[\s\S]*?'''|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'))|(@[A-Za-z_][A-Za-z0-9_.]*)|\b(def|class)(\s+)([A-Za-z_][A-Za-z0-9_]*)|\b(False|None|True|and|as|assert|async|await|break|case|class|continue|def|del|elif|else|except|finally|for|from|global|if|import|in|is|lambda|match|nonlocal|not|or|pass|raise|return|try|while|with|yield)\b|\b(self|cls)\b|\b(int|str|float|bool|list|dict|set|tuple|bytes|object|type|len|range|print|isinstance|issubclass|enumerate|zip|map|filter|any|all|min|max|sum|sorted|reversed|open|super|property|staticmethod|classmethod|Exception|ValueError|TypeError|KeyError|RuntimeError|PermissionError|ZeroDivisionError|AttributeError|IndexError|AssertionError)\b|\b(0x[0-9a-fA-F_]+|\d[\d_]*(?:\.[\d_]+)?(?:[eE][+-]?\d+)?)\b/g;

function escapeHtml(text) {
  return text
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function highlightPython(code) {
  if (!code) return "";
  let out = "";
  let lastIndex = 0;

  for (const match of code.matchAll(PYTHON_TOKEN_RE)) {
    const idx = match.index ?? 0;
    if (idx > lastIndex) {
      out += escapeHtml(code.slice(lastIndex, idx));
    }

    const [
      full,
      comment,
      strLit,
      decorator,
      defKw,
      defSpace,
      defName,
      keyword,
      selfTok,
      builtinTok,
      numLit,
    ] = match;

    if (comment) {
      out += `<span class="tok-comment">${escapeHtml(comment)}</span>`;
    } else if (strLit) {
      out += `<span class="tok-string">${escapeHtml(strLit)}</span>`;
    } else if (decorator) {
      out += `<span class="tok-decorator">${escapeHtml(decorator)}</span>`;
    } else if (defKw) {
      out += `<span class="tok-keyword">${escapeHtml(defKw)}</span>${escapeHtml(defSpace)}<span class="tok-defname">${escapeHtml(defName)}</span>`;
    } else if (keyword) {
      out += `<span class="tok-keyword">${escapeHtml(keyword)}</span>`;
    } else if (selfTok) {
      out += `<span class="tok-self">${escapeHtml(selfTok)}</span>`;
    } else if (builtinTok) {
      out += `<span class="tok-builtin">${escapeHtml(builtinTok)}</span>`;
    } else if (numLit) {
      out += `<span class="tok-number">${escapeHtml(numLit)}</span>`;
    } else {
      out += escapeHtml(full);
    }

    lastIndex = idx + full.length;
  }

  if (lastIndex < code.length) {
    out += escapeHtml(code.slice(lastIndex));
  }
  return out;
}

function syncSourceHighlight() {
  const code = elements.sourceEditor.value;
  // Trailing space keeps final empty line height identical between <textarea> and <pre>
  elements.sourceHighlight.innerHTML = highlightPython(code) + (code.endsWith("\n") ? " " : "");
  elements.sourceHighlightWrap.scrollTop = elements.sourceEditor.scrollTop;
  elements.sourceHighlightWrap.scrollLeft = elements.sourceEditor.scrollLeft;
}

function normalizeFilename(raw) {
  const trimmed = (raw || "").trim();
  if (!trimmed) return "module.py";
  return trimmed.endsWith(".py") ? trimmed : `${trimmed}.py`;
}

function syncOutputFilenameFromInput() {
  elements.outputFilename.textContent = `test_${normalizeFilename(elements.filenameInput.value)}`;
}

function updateLineCount() {
  const text = elements.sourceEditor.value;
  const count = text ? text.split("\n").length : 0;
  elements.lineCount.textContent = `${count} line${count === 1 ? "" : "s"}`;
  syncSourceHighlight();
}

function showError(message) {
  elements.errorBanner.textContent = message;
  elements.errorBanner.classList.remove("hidden");
}

function clearError() {
  elements.errorBanner.textContent = "";
  elements.errorBanner.classList.add("hidden");
}

// --- Live 5-Step Progress Tracker Helpers ---

function resetStepper(verifyEnabled) {
  currentVerifyEnabled = verifyEnabled;
  activeStepName = "ast_parsed";
  elements.stepperPanel.classList.remove("hidden");
  elements.stepperDetail.textContent = "Connecting to server...";

  STEP_ORDER.forEach((name, idx) => {
    const el = STEP_ELEMENTS[name];
    el.classList.remove("is-active", "is-done", "is-skipped", "is-error");
    el.querySelector(".step-dot").textContent = String(idx + 1);
    if (!verifyEnabled && (name === "verifying" || name === "self_healing")) {
      el.classList.add("is-skipped");
    }
  });

  STEP_ELEMENTS.ast_parsed.classList.add("is-active");
}

function markStepsBeforeDone(targetStep) {
  const targetIdx = STEP_ORDER.indexOf(targetStep);
  STEP_ORDER.forEach((name, idx) => {
    const el = STEP_ELEMENTS[name];
    if (el.classList.contains("is-skipped")) return;
    if (idx < targetIdx) {
      el.classList.remove("is-active", "is-error");
      el.classList.add("is-done");
      el.querySelector(".step-dot").textContent = "✓";
    }
  });
}

function handleStageUpdate(stage, data) {
  const message = data.message || `Stage: ${stage}`;
  elements.stepperDetail.textContent = message;
  elements.statusText.textContent = message;

  // Map backend stage names onto the 5 visual tracker steps
  if (stage === "ast_parsed") {
    activeStepName = "ast_parsed";
    markStepsBeforeDone("generating");
    STEP_ELEMENTS.generating.classList.add("is-active");
    return;
  }

  if (stage === "generating") {
    activeStepName = "generating";
    markStepsBeforeDone("generating");
    STEP_ELEMENTS.generating.classList.add("is-active");
    return;
  }

  if (stage === "verifying") {
    activeStepName = "verifying";
    markStepsBeforeDone("verifying");
    STEP_ELEMENTS.verifying.classList.add("is-active");
    return;
  }

  if (stage === "self_healing" || stage === "branch_pass") {
    activeStepName = "self_healing";
    markStepsBeforeDone("self_healing");
    STEP_ELEMENTS.self_healing.classList.add("is-active");
    return;
  }

  if (stage === "verified") {
    markStepsBeforeDone("complete");
    STEP_ELEMENTS.complete.classList.add("is-active");
    return;
  }
}

function markStepperComplete(summaryText) {
  STEP_ORDER.forEach((name) => {
    const el = STEP_ELEMENTS[name];
    if (!currentVerifyEnabled && (name === "verifying" || name === "self_healing")) {
      el.classList.remove("is-active", "is-done", "is-error");
      el.classList.add("is-skipped");
      return;
    }
    el.classList.remove("is-active", "is-error");
    el.classList.add("is-done");
    el.querySelector(".step-dot").textContent = "✓";
  });
  elements.stepperDetail.textContent = summaryText;
}

function markStepperError(message) {
  const el = STEP_ELEMENTS[activeStepName] || STEP_ELEMENTS.ast_parsed;
  el.classList.remove("is-active", "is-done");
  el.classList.add("is-error");
  el.querySelector(".step-dot").textContent = "!";
  elements.stepperDetail.textContent = message;
}

// Parse one raw SSE block ("event: status\ndata: {...}") into { event, data }
function parseSseFrame(rawFrame) {
  let eventName = "message";
  const dataLines = [];

  for (const line of rawFrame.split("\n")) {
    if (line.startsWith("event:")) {
      eventName = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trim());
    }
  }

  if (dataLines.length === 0) return null;
  return {
    event: eventName,
    data: JSON.parse(dataLines.join("\n")),
  };
}

// --- Samples & Rendering ---

function selectSample(sample) {
  elements.filenameInput.value = sample.filename;
  elements.sourceEditor.value = sample.code;
  elements.sampleDescription.textContent = sample.description;
  elements.outputFilename.textContent = `test_${sample.filename}`;
  updateLineCount();
  clearError();

  document.querySelectorAll(".sample-chip").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.id === sample.id);
  });
}

async function loadSamples() {
  try {
    const resp = await fetch("/api/samples");
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    samples = data.samples || [];

    elements.samplesList.innerHTML = "";
    samples.forEach((sample) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sample-chip";
      btn.dataset.id = sample.id;
      btn.innerHTML = `<span>${sample.title}</span><span class="chip-tag">${sample.badge}</span>`;
      btn.addEventListener("click", () => selectSample(sample));
      elements.samplesList.appendChild(btn);
    });

    if (samples.length > 0) {
      selectSample(samples[0]);
    }
  } catch (err) {
    elements.samplesList.innerHTML = `<span class="muted">Could not load samples (${err.message})</span>`;
  }
}

function renderResult(data) {
  latestTestCode = data.test_content || "";
  latestTestFilename = data.filename || "test_module.py";

  elements.outputFilename.textContent = latestTestFilename;
  elements.fileTypeBadge.textContent = data.file_type || "python";
  elements.fileTypeBadge.classList.remove("hidden");

  elements.outputCode.innerHTML = highlightPython(latestTestCode);
  elements.emptyState.classList.add("hidden");
  elements.outputCodeWrap.classList.remove("hidden");

  elements.copyBtn.disabled = false;
  elements.downloadBtn.disabled = false;

  // Metrics
  elements.metricsBar.classList.remove("hidden");
  if (data.passed !== null && data.passed !== undefined) {
    const failed = data.failed || 0;
    elements.metricTests.textContent = `${data.passed} passed / ${failed} failed`;
  } else {
    elements.metricTests.textContent = "Not verified";
  }

  const lineCov = data.line_coverage;
  const branchCov = data.branch_coverage;
  elements.metricLineCov.textContent = lineCov !== null && lineCov !== undefined ? `${lineCov}%` : "—";
  elements.barLineCov.style.width = lineCov !== null && lineCov !== undefined ? `${Math.min(100, lineCov)}%` : "0%";

  elements.metricBranchCov.textContent = branchCov !== null && branchCov !== undefined ? `${branchCov}%` : "—";
  elements.barBranchCov.style.width = branchCov !== null && branchCov !== undefined ? `${Math.min(100, branchCov)}%` : "0%";

  elements.metricRetries.textContent = String(data.retries_used ?? 0);

  // Caught source bugs
  const bugs = data.caught_bugs || [];
  if (bugs.length > 0) {
    elements.bugsList.innerHTML = "";
    bugs.forEach((bug) => {
      const li = document.createElement("li");
      li.textContent = `${bug.test_name} — ${bug.error_type}: ${bug.message}`;
      elements.bugsList.appendChild(li);
    });
    elements.bugsPanel.classList.remove("hidden");
  } else {
    elements.bugsPanel.classList.add("hidden");
  }
}

// --- Main SSE Streaming Request ---

async function generateTests() {
  clearError();

  const sourceCode = elements.sourceEditor.value.trim();
  let filename = elements.filenameInput.value.trim() || "module.py";
  if (!filename.endsWith(".py")) {
    filename += ".py";
    elements.filenameInput.value = filename;
  }

  if (!sourceCode) {
    showError("Please paste some Python code or pick a sample first.");
    return;
  }

  const verify = elements.verifyCheckbox.checked;
  const branchCov = elements.branchCheckbox.checked;
  const provider = elements.providerSelect.value;
  const apiKey = elements.apiKeyInput.value.trim();

  const headers = { "Content-Type": "application/json" };
  if (apiKey) {
    headers["X-LLM-API-Key"] = apiKey;
  }

  elements.generateBtn.disabled = true;
  elements.generateBtn.textContent = "Running...";
  resetStepper(verify);

  try {
    const resp = await fetch("/api/playground/stream", {
      method: "POST",
      headers,
      body: JSON.stringify({
        code: sourceCode,
        filename,
        provider,
        verify,
        branch_cov: branchCov,
      }),
    });

    // Validation or rate-limit errors (400/413/429) come back as JSON before the stream opens
    if (!resp.ok) {
      if (resp.status === 429) {
        fetchQuota();
      }
      const errBody = await resp.json().catch(() => ({}));
      throw new Error(errBody.detail || `Server returned HTTP ${resp.status}`);
    }

    if (!resp.body) {
      throw new Error("Streaming is not supported by this browser.");
    }

    // Read Server-Sent Events chunk-by-chunk as FastAPI pushes them
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let receivedTerminalEvent = false;

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      // SSE messages are separated by a blank line (\n\n)
      const frames = buffer.split("\n\n");
      // Keep any incomplete trailing fragment in buffer for the next chunk
      buffer = frames.pop() || "";

      for (const rawFrame of frames) {
        const parsed = parseSseFrame(rawFrame.trim());
        if (!parsed) continue;

        if (parsed.event === "status") {
          handleStageUpdate(parsed.data.stage, parsed.data);
        } else if (parsed.event === "complete") {
          receivedTerminalEvent = true;
          renderResult(parsed.data);
          if (parsed.data.quota) {
            renderQuotaBadge(parsed.data.quota);
          } else {
            fetchQuota();
          }
          const doneMsg = `Done! Generated ${parsed.data.filename} (${parsed.data.function_count} target(s)).`;
          markStepperComplete(doneMsg);
          elements.statusText.textContent = doneMsg;
        } else if (parsed.event === "error") {
          receivedTerminalEvent = true;
          const errMsg = parsed.data.message || "Generation failed.";
          showError(errMsg);
          markStepperError(errMsg);
          elements.statusText.textContent = "Error — see details on the right.";
        }
      }
    }

    if (!receivedTerminalEvent) {
      throw new Error("Stream ended before completion.");
    }
  } catch (err) {
    const msg = `Generation failed: ${err.message}`;
    showError(msg);
    markStepperError(msg);
    elements.statusText.textContent = "Error — see details on the right.";
  } finally {
    elements.generateBtn.disabled = false;
    elements.generateBtn.textContent = "Generate Tests";
  }
}

// Event listeners
elements.generateBtn.addEventListener("click", generateTests);
elements.sourceEditor.addEventListener("input", updateLineCount);
elements.sourceEditor.addEventListener("scroll", () => {
  elements.sourceHighlightWrap.scrollTop = elements.sourceEditor.scrollTop;
  elements.sourceHighlightWrap.scrollLeft = elements.sourceEditor.scrollLeft;
});
elements.filenameInput.addEventListener("input", syncOutputFilenameFromInput);

// Support Tab key inside the code editor
elements.sourceEditor.addEventListener("keydown", (event) => {
  if (event.key === "Tab") {
    event.preventDefault();
    const start = elements.sourceEditor.selectionStart;
    const end = elements.sourceEditor.selectionEnd;
    elements.sourceEditor.value =
      elements.sourceEditor.value.substring(0, start) +
      "    " +
      elements.sourceEditor.value.substring(end);
    elements.sourceEditor.selectionStart = elements.sourceEditor.selectionEnd = start + 4;
    updateLineCount();
  }
});

// Upload a local .py file into the editor
elements.fileUpload.addEventListener("change", async (event) => {
  const file = event.target.files?.[0];
  if (!file) return;
  elements.filenameInput.value = file.name;
  elements.sourceEditor.value = await file.text();
  elements.sampleDescription.textContent = `Loaded local file: ${file.name}`;
  elements.outputFilename.textContent = `test_${file.name}`;
  document.querySelectorAll(".sample-chip").forEach((btn) => btn.classList.remove("active"));
  updateLineCount();
  clearError();
});

// Copy to clipboard
elements.copyBtn.addEventListener("click", async () => {
  if (!latestTestCode) return;
  await navigator.clipboard.writeText(latestTestCode);
  const original = elements.copyBtn.textContent;
  elements.copyBtn.textContent = "Copied!";
  setTimeout(() => {
    elements.copyBtn.textContent = original;
  }, 1500);
});

// Download test_*.py file
elements.downloadBtn.addEventListener("click", () => {
  if (!latestTestCode) return;
  const blob = new Blob([latestTestCode], { type: "text/x-python" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = latestTestFilename;
  link.click();
  URL.revokeObjectURL(url);
});

// Keep Branch Coverage toggle disabled when Verify is unchecked
elements.verifyCheckbox.addEventListener("change", () => {
  elements.branchCheckbox.disabled = !elements.verifyCheckbox.checked;
});

// Update quota badge live as user types or clears a BYOK key
elements.apiKeyInput.addEventListener("input", () => {
  renderQuotaBadge(lastServerQuota);
});

// Initial load
loadSamples();
fetchQuota();

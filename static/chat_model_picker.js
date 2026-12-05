import { api } from "./api.js";
import { escapeHtml } from "./markdown.js";
import { compactModelLabel, readJsonStorage, writeJsonStorage } from "./ui_utils.js";

const CUSTOM_MODELS_STORAGE_KEY = "orca_lite_custom_models";
let patchSeqCounter = 0;
const latestFieldSeq = new Map();
const inFlightSessionFields = new Map();

function clearInFlightField(sessionId, field, seq) {
  const fields = inFlightSessionFields.get(sessionId);
  if (!fields) {
    return;
  }
  const current = fields.get(field);
  if (current && current.seq === seq) {
    fields.delete(field);
    if (fields.size === 0) {
      inFlightSessionFields.delete(sessionId);
    }
  }
}

export async function patchSessionField({
  getSession,
  field,
  value,
  fallbackPrev = "",
  isDisposed = () => false,
  onSync = null,
  onSessionUpdated = null,
  onToast = null,
  onSuccess = null,
}) {
  const session = typeof getSession === "function" ? getSession() : null;
  if (!session || !session.id) {
    return false;
  }
  const sessionId = session.id;
  const prevValue = session[field] || fallbackPrev;
  if (value === prevValue) {
    return false;
  }
  patchSeqCounter += 1;
  const seq = patchSeqCounter;
  const fieldKey = `${sessionId}:${field}`;
  latestFieldSeq.set(fieldKey, seq);
  let sessionFields = inFlightSessionFields.get(sessionId);
  if (!sessionFields) {
    sessionFields = new Map();
    inFlightSessionFields.set(sessionId, sessionFields);
  }
  sessionFields.set(field, { seq, value });

  session[field] = value;
  if (typeof onSync === "function") {
    onSync();
  }
  try {
    const res = await api.updateSession(sessionId, { [field]: value });
    clearInFlightField(sessionId, field, seq);
    if (isDisposed() || latestFieldSeq.get(fieldKey) !== seq) {
      return false;
    }
    if (res.session && typeof onSessionUpdated === "function") {
      const mergedSession = { ...res.session };
      const stillInFlight = inFlightSessionFields.get(sessionId);
      if (stillInFlight) {
        for (const [otherField, entry] of stillInFlight.entries()) {
          mergedSession[otherField] = entry.value;
        }
      }
      onSessionUpdated(mergedSession);
    }
    if (typeof onSuccess === "function") {
      onSuccess(res);
    }
    return true;
  } catch (err) {
    clearInFlightField(sessionId, field, seq);
    if (isDisposed()) {
      return false;
    }
    if (latestFieldSeq.get(fieldKey) === seq) {
      const latestSession = typeof getSession === "function" ? getSession() : null;
      if (latestSession) {
        latestSession[field] = prevValue;
      }
      if (typeof onSync === "function") {
        onSync();
      }
      if (typeof onToast === "function") {
        onToast(err.message, "error");
      }
    }
    return false;
  }
}

function loadSavedCustomModels(agentType) {
  const parsed = readJsonStorage(CUSTOM_MODELS_STORAGE_KEY, null);
  const list = parsed && Array.isArray(parsed[agentType]) ? parsed[agentType] : [];
  return list.filter((m) => typeof m === "string" && m.trim());
}

function saveCustomModel(agentType, model) {
  const clean = String(model || "").trim();
  if (!clean) {
    return;
  }
  const store = readJsonStorage(CUSTOM_MODELS_STORAGE_KEY, {}) || {};
  const prev = Array.isArray(store[agentType]) ? store[agentType] : [];
  store[agentType] = [clean, ...prev.filter((m) => m !== clean)].slice(0, 12);
  writeJsonStorage(CUSTOM_MODELS_STORAGE_KEY, store);
}

export class ChatModelPickerController {
  constructor({
    menuEl,
    btnEl,
    labelEl,
    getSession,
    isBusy,
    isDisposed,
    getAvailableModels,
    onSessionUpdated,
    onToast,
    onBeforeOpen,
    onSyncControls,
  } = {}) {
    this.menuEl = menuEl || null;
    this.btnEl = btnEl || null;
    this.labelEl = labelEl || null;
    this.getSession = typeof getSession === "function" ? getSession : () => ({});
    this.isBusy = typeof isBusy === "function" ? isBusy : () => false;
    this.isDisposed = typeof isDisposed === "function" ? isDisposed : () => false;
    this.getAvailableModels = typeof getAvailableModels === "function" ? getAvailableModels : () => [];
    this.onSessionUpdated = typeof onSessionUpdated === "function" ? onSessionUpdated : null;
    this.onToast = typeof onToast === "function" ? onToast : null;
    this.onBeforeOpen = typeof onBeforeOpen === "function" ? onBeforeOpen : null;
    this.onSyncControls = typeof onSyncControls === "function" ? onSyncControls : () => {};
    this.open = false;

    if (this.menuEl) {
      this.menuEl.addEventListener("keydown", async (event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          this.close();
          this.btnEl?.focus();
          return;
        }
        if (event.key === "Enter" && event.target.matches('[data-testid="chat-model-custom-input"]')) {
          event.preventDefault();
          await this.applyCustomModel(event.target.value);
        }
      });
    }
  }

  isOpen() {
    return this.open;
  }

  getModelEntries() {
    const session = this.getSession();
    const agentType = session.agent_type;
    const rawServer = this.getAvailableModels(agentType) || [];
    const savedCustom = loadSavedCustomModels(agentType);
    const seenKeys = new Set();
    const merged = [];
    const pushEntry = (raw) => {
      const entry =
        typeof raw === "string"
          ? {
              id: raw.trim(),
              display_name: raw.trim(),
              resolved_model: "",
              description: "",
              supported_efforts: [],
              default_effort: "",
              is_default: false,
            }
          : raw && typeof raw === "object"
            ? {
                id: String(raw.id || "").trim(),
                display_name: String(raw.display_name || raw.id || "").trim(),
                resolved_model: String(raw.resolved_model || "").trim(),
                description: String(raw.description || "").trim(),
                supported_efforts: Array.isArray(raw.supported_efforts) ? raw.supported_efforts : [],
                default_effort: String(raw.default_effort || "").trim(),
                is_default: Boolean(raw.is_default),
              }
            : null;
      if (!entry || !entry.id) {
        return;
      }
      if (seenKeys.has(entry.id) || (entry.resolved_model && seenKeys.has(entry.resolved_model))) {
        return;
      }
      seenKeys.add(entry.id);
      if (entry.resolved_model) {
        seenKeys.add(entry.resolved_model);
      }
      merged.push(entry);
    };
    for (const m of rawServer) {
      pushEntry(m);
    }
    for (const m of savedCustom) {
      pushEntry(m);
    }
    if (session.model) {
      pushEntry(session.model);
    }
    return merged;
  }

  findModelEntry(modelId) {
    const target = String(modelId || "").trim();
    if (!target) {
      return null;
    }
    const entries = this.getModelEntries();
    return entries.find((m) => m.id === target) || entries.find((m) => m.resolved_model === target) || null;
  }

  getSupportedEfforts(entries) {
    const session = this.getSession();
    const currentEntry =
      this.findModelEntry(session.model) || this.findModelEntry(session.resolved_model);
    if (currentEntry && currentEntry.supported_efforts.length > 0) {
      return currentEntry.supported_efforts;
    }
    const defaultEntry = entries.find((m) => m.is_default && m.supported_efforts.length > 0);
    if (defaultEntry) {
      return defaultEntry.supported_efforts;
    }
    const union = [];
    const seen = new Set();
    for (const entry of entries) {
      for (const eff of entry.supported_efforts || []) {
        if (eff && !seen.has(eff)) {
          seen.add(eff);
          union.push(eff);
        }
      }
    }
    return union;
  }

  syncButton({ isTurnActive = false, isBusy = false, rewinding = false, forking = false } = {}) {
    const session = this.getSession();
    const configuredModel = String(session.model || "").trim();
    const resolvedModel = String(session.resolved_model || "").trim();
    if (this.labelEl) {
      let shortModel = "Default";
      if (configuredModel) {
        const modelEntry = this.findModelEntry(configuredModel);
        shortModel =
          (modelEntry && modelEntry.display_name) || compactModelLabel(configuredModel) || configuredModel;
      } else if (resolvedModel) {
        const resolvedEntry = this.findModelEntry(resolvedModel);
        const resolvedLabel = (resolvedEntry && resolvedEntry.display_name) || compactModelLabel(resolvedModel);
        shortModel = resolvedLabel ? `Default (${resolvedLabel})` : "Default";
      }
      const effort = String(session.reasoning_effort || "").trim();
      this.labelEl.textContent = effort ? `${shortModel} · ${effort}` : shortModel;
    }
    if (this.btnEl) {
      this.btnEl.disabled = isBusy;
      const effortNote = session.reasoning_effort ? ` · effort: ${session.reasoning_effort}` : "";
      this.btnEl.title = rewinding
        ? "Rewinding conversation..."
        : forking
          ? "Forking conversation..."
          : isTurnActive
            ? "Wait for current turn to finish or Stop to switch model"
            : configuredModel
              ? `Model: ${configuredModel}${effortNote} (click to configure)`
              : resolvedModel
                ? `Using CLI default (${resolvedModel})${effortNote} (click to configure)`
                : `Using CLI default model${effortNote} (click to configure)`;
      if (isBusy && this.open) {
        this.close();
      }
    }
  }

  render() {
    if (!this.menuEl) {
      return;
    }
    const session = this.getSession();
    const current = String(session.model || "").trim();
    const resolvedModel = String(session.resolved_model || "").trim();
    const currentEffort = String(session.reasoning_effort || "").trim();
    const entries = this.getModelEntries();
    const supportedEfforts = this.getSupportedEfforts(entries);

    let activeEntryIdx = -1;
    if (current) {
      activeEntryIdx = entries.findIndex((entry) => entry.id === current);
      if (activeEntryIdx === -1) {
        activeEntryIdx = entries.findIndex((entry) => entry.resolved_model === current);
      }
    }

    const itemsHtml = [
      `<button type="button" class="chat-model-option ${!current ? "active" : ""}" data-action="pick-model" data-model="" data-testid="model-option-default">
        <span class="chat-model-opt-label">
          <span class="chat-model-opt-name">Default (CLI config)</span>
          ${!current && resolvedModel ? `<span class="chat-model-opt-raw mono">${escapeHtml(resolvedModel)}</span>` : ""}
        </span>
        <span class="chat-model-opt-check">${!current ? "✓" : ""}</span>
      </button>`,
      ...entries.map((entry, idx) => {
        const isCurrent = Boolean(current) && idx === activeEntryIdx;
        const subParts = [];
        if (entry.resolved_model && entry.resolved_model !== entry.display_name) {
          subParts.push(entry.resolved_model);
        } else if (entry.id !== entry.display_name) {
          subParts.push(entry.id);
        }
        if (entry.is_default) {
          subParts.push("default");
        }
        const subText = subParts.join(" · ");
        return `<button type="button" class="chat-model-option ${isCurrent ? "active" : ""}" data-action="pick-model" data-model="${escapeHtml(entry.id)}" title="${escapeHtml(entry.description || entry.id)}">
          <span class="chat-model-opt-label">
            <span class="chat-model-opt-name">${escapeHtml(entry.display_name)}</span>
            ${subText ? `<span class="chat-model-opt-raw mono">${escapeHtml(subText)}</span>` : ""}
          </span>
          <span class="chat-model-opt-check">${isCurrent ? "✓" : ""}</span>
        </button>`;
      }),
    ].join("");

    let effortSectionHtml = "";
    if (supportedEfforts.length > 0) {
      const effortButtons = [
        `<button type="button" class="chat-effort-pill ${!currentEffort ? "active" : ""}" data-action="pick-effort" data-effort="" data-testid="effort-option-default">Default</button>`,
        ...supportedEfforts.map(
          (level) =>
            `<button type="button" class="chat-effort-pill ${currentEffort === level ? "active" : ""}" data-action="pick-effort" data-effort="${escapeHtml(level)}" data-testid="effort-option-${escapeHtml(level)}">${escapeHtml(level)}</button>`
        ),
      ].join("");
      effortSectionHtml = `
        <div class="chat-effort-section">
          <div class="chat-model-menu-header">Reasoning Effort</div>
          <div class="chat-effort-pills">${effortButtons}</div>
        </div>
      `;
    }

    this.menuEl.innerHTML = `
      <div class="chat-model-menu-header">Model (${escapeHtml(session.agent_type)})</div>
      <div class="chat-model-list">${itemsHtml}</div>
      ${effortSectionHtml}
      <div class="chat-model-custom-row">
        <input type="text" class="chat-model-custom-input mono" data-testid="chat-model-custom-input" placeholder="Custom model ID..." />
        <button type="button" class="btn btn-xs" data-action="apply-custom-model" data-testid="chat-model-custom-apply">Use</button>
      </div>
    `;
  }

  openMenu() {
    if (!this.menuEl || this.isBusy()) {
      return;
    }
    if (this.onBeforeOpen) {
      this.onBeforeOpen();
    }
    this.open = true;
    this.render();
    this.menuEl.classList.remove("hidden");
  }

  close() {
    this.open = false;
    if (this.menuEl) {
      this.menuEl.classList.add("hidden");
    }
  }

  toggle() {
    if (this.open) {
      this.close();
    } else {
      this.openMenu();
    }
  }

  async applyCustomModel(rawValue) {
    const chosen = String(rawValue || "").trim();
    if (!chosen) {
      return false;
    }
    const session = this.getSession();
    const agentType = session.agent_type;
    return this.selectModel(chosen, {
      onSuccess: () => {
        saveCustomModel(agentType, chosen);
      },
    });
  }

  async applyCustomModelFromInput() {
    const customInput = this.menuEl
      ? this.menuEl.querySelector('[data-testid="chat-model-custom-input"]')
      : null;
    if (customInput) {
      await this.applyCustomModel(customInput.value);
    }
  }

  async selectModel(nextModel, { onSuccess = null } = {}) {
    if (this.isBusy()) {
      this.close();
      return false;
    }
    const session = this.getSession();
    const clean = String(nextModel || "").trim();
    if (clean === (session.model || "")) {
      this.close();
      return false;
    }
    return patchSessionField({
      getSession: this.getSession,
      field: "model",
      value: clean,
      isDisposed: this.isDisposed,
      onSync: () => {
        this.onSyncControls();
        if (this.open) {
          this.render();
        }
      },
      onSessionUpdated: this.onSessionUpdated,
      onToast: this.onToast,
      onSuccess: (res) => {
        if (typeof onSuccess === "function") {
          onSuccess(res);
        }
        if (this.onToast) {
          const entry = this.findModelEntry(clean);
          const label = clean ? (entry && entry.display_name) || clean : "CLI default";
          this.onToast(`Model switched to ${label}`, "success");
        }
        this.close();
      },
    });
  }

  async selectReasoningEffort(nextEffort) {
    if (this.isBusy()) {
      this.close();
      return;
    }
    const clean = String(nextEffort || "").trim();
    await patchSessionField({
      getSession: this.getSession,
      field: "reasoning_effort",
      value: clean,
      isDisposed: this.isDisposed,
      onSync: () => {
        this.onSyncControls();
        if (this.open) {
          this.render();
        }
      },
      onSessionUpdated: this.onSessionUpdated,
      onToast: this.onToast,
      onSuccess: () => {
        if (this.onToast) {
          this.onToast(
            clean ? `Reasoning effort set to ${clean}` : "Reasoning effort reset to CLI default",
            "success"
          );
        }
      },
    });
  }

  dispose() {
    this.close();
  }
}

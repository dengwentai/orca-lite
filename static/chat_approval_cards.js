import { buildEditPreviewDiff, renderUnifiedDiffHtml, safeJsonPretty } from "./chat_cards.js";
import { escapeHtml, renderMarkdown } from "./markdown.js";

export function renderApprovalCardShell({
  requestId,
  extraClass = "",
  testId,
  badge,
  title,
  topRightHtml = "",
  bodyHtml = "",
  actionsHtml = "",
}) {
  const cardClasses = extraClass ? `chat-approval-card ${extraClass}` : "chat-approval-card";
  return `
    <div
      class="${cardClasses}"
      data-request-id="${escapeHtml(requestId)}"
      data-testid="${escapeHtml(testId)}"
    >
      <div class="chat-approval-top">
        <div class="chat-approval-title-row">
          <span class="status-dot status-needs_input"></span>
          <span class="chat-approval-badge">${escapeHtml(badge)}</span>
          <strong class="chat-approval-title">${escapeHtml(title)}</strong>
        </div>
        ${topRightHtml}
      </div>
      ${bodyHtml}
      <div class="chat-approval-actions">
        ${actionsHtml}
      </div>
    </div>
  `;
}

function renderApprovalCardHtml(ap, { busy = false, feedbackText = "" } = {}) {
  const reqId = ap.request_id;
  const disabledAttr = busy ? " disabled" : "";
  const input = ap.input && typeof ap.input === "object" ? ap.input : {};
  const diffSource =
    (typeof ap.diff === "string" && ap.diff.trim() ? ap.diff : "") ||
    (typeof input.diff === "string" && input.diff.trim() ? input.diff : "") ||
    buildEditPreviewDiff(input);
  const cmdSource =
    (typeof ap.command === "string" && ap.command.trim() ? ap.command.trim() : "") ||
    (typeof input.command === "string" && input.command.trim() ? input.command.trim() : "");

  let previewHtml = "";
  if (diffSource) {
    previewHtml = renderUnifiedDiffHtml(diffSource);
  } else if (cmdSource) {
    previewHtml = `<pre class="chat-approval-preview chat-approval-cmd">$ ${escapeHtml(cmdSource)}</pre>`;
  } else {
    const detailPreview = safeJsonPretty(ap.input);
    if (detailPreview) {
      previewHtml = `<pre class="chat-approval-preview">${escapeHtml(detailPreview)}</pre>`;
    }
  }

  const allowSessionBtnHtml =
    ap.allow_session_supported !== false
      ? `<button
          type="button"
          class="btn btn-secondary btn-xs"
          data-action="resolve-approval"
          data-request-id="${escapeHtml(reqId)}"
          data-decision="allow_session"
          data-testid="approval-allow-session-btn"
          ${disabledAttr}
        >Allow for session</button>`
      : "";

  const bodyHtml = `
    ${ap.summary ? `<div class="chat-approval-summary">${escapeHtml(ap.summary)}</div>` : ""}
    ${previewHtml}
    <input
      type="text"
      class="chat-approval-feedback-input"
      data-role="deny-feedback"
      data-request-id="${escapeHtml(reqId)}"
      value="${escapeHtml(feedbackText)}"
      placeholder="Optional reason or instruction if denying..."
      ${disabledAttr}
    />
  `;

  const actionsHtml = `
    <button
      type="button"
      class="btn btn-primary btn-xs"
      data-action="resolve-approval"
      data-request-id="${escapeHtml(reqId)}"
      data-decision="allow"
      data-testid="approval-allow-btn"
      ${disabledAttr}
    >Allow</button>
    ${allowSessionBtnHtml}
    <button
      type="button"
      class="btn btn-ghost btn-xs chat-deny-btn"
      data-action="resolve-approval"
      data-request-id="${escapeHtml(reqId)}"
      data-decision="deny"
      data-testid="approval-deny-btn"
      ${disabledAttr}
    >Deny</button>
  `;

  return renderApprovalCardShell({
    requestId: reqId,
    testId: `approval-card-${reqId}`,
    badge: "Needs You",
    title: ap.title || ap.tool_name || "Approval Required",
    topRightHtml: ap.tool_name ? `<span class="chat-approval-tool">${escapeHtml(ap.tool_name)}</span>` : "",
    bodyHtml,
    actionsHtml,
  });
}

function getQuestionKey(q, idx) {
  if (q && typeof q.id === "string" && q.id.trim()) {
    return q.id.trim();
  }
  if (q && typeof q.question === "string" && q.question.trim()) {
    return q.question.trim();
  }
  return String(idx);
}

function getQuestionsFromApproval(ap) {
  if (ap && Array.isArray(ap.questions)) {
    return ap.questions;
  }
  if (ap && ap.input && Array.isArray(ap.input.questions)) {
    return ap.input.questions;
  }
  return [];
}

export function buildQuestionAnswers(ap, draft = {}) {
  const questions = getQuestionsFromApproval(ap);
  const safeDraft = draft && typeof draft === "object" ? draft : {};
  const answers = {};
  let hasAnyAnswer = questions.length === 0;

  for (let idx = 0; idx < questions.length; idx += 1) {
    const q = questions[idx];
    const qKey = getQuestionKey(q, idx);
    const entry = safeDraft[qKey] || { selected: [], otherSelected: false, otherText: "" };
    const multi = Boolean(q.multi_select ?? q.multiSelect);
    const options = Array.isArray(q.options) ? q.options : [];
    const otherText = String(entry.otherText || "").trim();
    let value = "";
    if (multi) {
      const chosen = Array.isArray(entry.selected) ? [...entry.selected] : [];
      if (entry.otherSelected && otherText) {
        chosen.push(otherText);
      }
      answers[qKey] = chosen;
      if (chosen.length > 0) {
        hasAnyAnswer = true;
      }
      continue;
    } else if (options.length === 0 || entry.otherSelected) {
      value = otherText;
    } else {
      value = (entry.selected && entry.selected[0]) || "";
    }
    answers[qKey] = value;
    if (value) {
      hasAnyAnswer = true;
    }
  }

  return { answers, hasAnyAnswer };
}

function renderQuestionCardHtml(ap, draftState = {}, { busy = false } = {}) {
  const reqId = ap.request_id;
  const disabledAttr = busy ? " disabled" : "";
  const questions = getQuestionsFromApproval(ap);
  const draft = draftState && typeof draftState === "object" ? draftState : {};

  const questionsHtml = questions
    .map((q, qIdx) => {
      const qKey = getQuestionKey(q, qIdx);
      const entry = draft[qKey] || { selected: [], otherSelected: false, otherText: "" };
      const selectedSet = new Set(Array.isArray(entry.selected) ? entry.selected : []);
      const multiSelect = Boolean(q.multi_select ?? q.multiSelect);
      const inputType = multiSelect ? "checkbox" : "radio";
      const options = Array.isArray(q.options) ? q.options : [];
      const allowOther = options.length === 0 || (q.allow_other !== false && q.isOther !== false);
      const isSecret = Boolean(q.is_secret ?? q.isSecret);
      const header = String(q.header || "").trim();
      const prompt = String(q.question || q.prompt || q.title || "").trim();
      const groupName = `chat-q-${reqId}-${qIdx}`;

      const optionsHtml = options
        .map((opt, optIdx) => {
          const optLabel = String(typeof opt === "string" ? opt : opt.label || opt.value || "").trim();
          const optDesc = typeof opt === "object" && opt ? String(opt.description || "").trim() : "";
          const checked = selectedSet.has(optLabel);
          return `
            <label class="chat-question-option${checked ? " is-selected" : ""}">
              <input
                type="${inputType}"
                name="${escapeHtml(groupName)}"
                value="${escapeHtml(optLabel)}"
                data-action="question-option"
                data-request-id="${escapeHtml(reqId)}"
                data-question-key="${escapeHtml(qKey)}"
                data-multi="${multiSelect ? "1" : "0"}"
                data-option-index="${optIdx}"
                ${checked ? "checked" : ""}
                ${disabledAttr}
              />
              <span class="chat-question-option-body">
                <span class="chat-question-option-label">${escapeHtml(optLabel)}</span>
                ${optDesc ? `<span class="chat-question-option-desc">${escapeHtml(optDesc)}</span>` : ""}
              </span>
            </label>
          `;
        })
        .join("");

      let otherHtml = "";
      if (allowOther && options.length > 0) {
        const otherChecked = Boolean(entry.otherSelected);
        otherHtml = `
          <div class="chat-question-other-row">
            <label class="chat-question-option${otherChecked ? " is-selected" : ""}">
              <input
                type="${inputType}"
                name="${escapeHtml(groupName)}"
                value="__other__"
                data-action="question-option"
                data-request-id="${escapeHtml(reqId)}"
                data-question-key="${escapeHtml(qKey)}"
                data-multi="${multiSelect ? "1" : "0"}"
                data-is-other="1"
                ${otherChecked ? "checked" : ""}
                ${disabledAttr}
              />
              <span class="chat-question-option-body">
                <span class="chat-question-option-label">Other</span>
              </span>
            </label>
            <input
              type="${isSecret ? "password" : "text"}"
              class="chat-question-other-input"
              data-action="question-other-input"
              data-request-id="${escapeHtml(reqId)}"
              data-question-key="${escapeHtml(qKey)}"
              data-multi="${multiSelect ? "1" : "0"}"
              value="${escapeHtml(entry.otherText || "")}"
              placeholder="Type a custom answer..."
              ${disabledAttr}
            />
          </div>
        `;
      } else if (options.length === 0) {
        otherHtml = `
          <input
            type="${isSecret ? "password" : "text"}"
            class="chat-question-other-input"
            data-action="question-other-input"
            data-request-id="${escapeHtml(reqId)}"
            data-question-key="${escapeHtml(qKey)}"
            data-multi="0"
            value="${escapeHtml(entry.otherText || "")}"
            placeholder="Type your answer..."
            ${disabledAttr}
          />
        `;
      }

      return `
        <div class="chat-question-block" data-question-key="${escapeHtml(qKey)}">
          ${header ? `<div class="chat-question-header">${escapeHtml(header)}</div>` : ""}
          ${prompt ? `<div class="chat-question-prompt">${escapeHtml(prompt)}</div>` : ""}
          ${options.length > 0 ? `<div class="chat-question-options">${optionsHtml}</div>` : ""}
          ${otherHtml}
        </div>
      `;
    })
    .join("");

  const bodyHtml = `
    ${ap.summary ? `<div class="chat-approval-summary">${escapeHtml(ap.summary)}</div>` : ""}
    <div class="chat-question-list">${questionsHtml}</div>
  `;

  const actionsHtml = `
    <button
      type="button"
      class="btn btn-primary btn-xs"
      data-action="submit-question"
      data-request-id="${escapeHtml(reqId)}"
      data-testid="question-submit-btn"
      ${disabledAttr}
    >Submit</button>
    <button
      type="button"
      class="btn btn-ghost btn-xs chat-deny-btn"
      data-action="deny-approval"
      data-request-id="${escapeHtml(reqId)}"
      data-testid="question-cancel-btn"
      ${disabledAttr}
    >Cancel</button>
  `;

  return renderApprovalCardShell({
    requestId: reqId,
    extraClass: "chat-question-card",
    testId: "chat-question-card",
    badge: "Question",
    title: ap.title || "Input Needed",
    bodyHtml,
    actionsHtml,
  });
}

function renderPlanApprovalCardHtml(ap, { busy = false, feedbackText = "" } = {}) {
  const reqId = ap.request_id;
  const disabledAttr = busy ? " disabled" : "";
  const input = ap.input && typeof ap.input === "object" ? ap.input : {};
  const planText = String(ap.plan_text || input.plan || input.plan_text || ap.summary || "").trim();

  const bodyHtml = `
    ${
      planText
        ? `<div class="chat-plan-preview md-prose" data-testid="chat-plan-preview">${renderMarkdown(planText)}</div>`
        : ""
    }
    <input
      type="text"
      class="chat-approval-feedback-input"
      data-role="deny-feedback"
      data-request-id="${escapeHtml(reqId)}"
      data-testid="plan-feedback-input"
      value="${escapeHtml(feedbackText)}"
      placeholder="Optional feedback when requesting changes..."
      ${disabledAttr}
    />
  `;

  const actionsHtml = `
    <button
      type="button"
      class="btn btn-primary btn-xs"
      data-action="resolve-approval"
      data-request-id="${escapeHtml(reqId)}"
      data-decision="allow"
      data-testid="plan-approve-btn"
      ${disabledAttr}
    >Approve &amp; Execute</button>
    <button
      type="button"
      class="btn btn-ghost btn-xs chat-deny-btn"
      data-action="resolve-approval"
      data-request-id="${escapeHtml(reqId)}"
      data-decision="deny"
      data-testid="plan-deny-btn"
      ${disabledAttr}
    >Request Changes</button>
  `;

  return renderApprovalCardShell({
    requestId: reqId,
    extraClass: "chat-plan-approval-card",
    testId: "chat-plan-approval-card",
    badge: "Plan Approval",
    title: ap.title || "Approve Execution Plan",
    bodyHtml,
    actionsHtml,
  });
}

export function renderPendingCardHtml(ap, { busy = false, questionDraft = null, feedbackText = "" } = {}) {
  if (!ap) {
    return "";
  }
  if (ap.kind === "question") {
    return renderQuestionCardHtml(ap, questionDraft || {}, { busy });
  }
  if (ap.kind === "plan") {
    return renderPlanApprovalCardHtml(ap, { busy, feedbackText });
  }
  return renderApprovalCardHtml(ap, { busy, feedbackText });
}

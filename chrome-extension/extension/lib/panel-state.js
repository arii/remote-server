// ============================================================================
// LocalForm AI - side panel view state (pure logic)
// Decides what the AI Model and Observer tabs show. Kept out of sidepanel.js
// (no test harness) so the show/hide rules are unit-testable.
// ============================================================================

const NAMES = { languageModel: "Prompt", summarizer: "Summarizer", writer: "Writer" };
const KEYS = Object.keys(NAMES);

// report: {languageModel, summarizer, writer} availability strings, or null
// while checking. Strings: "available", "downloadable", "downloading",
// "unavailable".
export function modelPanelView(report, { cloudConfigured = false } = {}) {
  if (!report) {
    return { phase: "checking", allReady: false, promptReady: false, showProgress: false, showDownloadButton: false, summary: "Checking on-device models...", ctaText: "Checking on-device models...", headline: "Checking on-device AI...", detail: "", action: null };
  }
  const states = KEYS.map((k) => report[k]);
  const allReady = states.every((s) => s === "available");
  // A configured Firebase AI Logic fallback answers prompts when the built-in
  // Prompt model is not available, so prompt tools stay usable.
  const promptReady = report.languageModel === "available" || cloudConfigured;
  const downloading = states.includes("downloading");
  const downloadable = states.includes("downloadable");
  const showDownloadButton = downloading || downloadable;
  const notReady = KEYS.filter((k) => report[k] !== "available");
  let phase = "ready";
  if (showDownloadButton) phase = "download";
  else if (!allReady) phase = "blocked";

  let summary = "All 3 on-device models are ready.";
  if (!allReady) summary = `Not ready: ${notReady.map((k) => `${NAMES[k]} (${report[k] || "unknown"})`).join(", ")}.`;

  let ctaText = "";
  if (!promptReady) {
    if (report.languageModel === "downloading") ctaText = "Downloading... Ask and prompt tools unlock when the Prompt model is ready.";
    else if (report.languageModel === "downloadable") ctaText = "Download the built-in models above to use Ask and prompt tools.";
    else ctaText = "The Prompt model is unavailable in this Chrome. See Model details.";
  }
  // One headline, one sentence and at most one primary action for the status card.
  let headline; let detail; let action = null;
  if (allReady) {
    headline = "On-device AI is ready";
    detail = "Ask a question below, or use Auto-Fill.";
  } else if (promptReady) {
    const viaCloud = report.languageModel !== "available";
    headline = viaCloud ? "Cloud fallback is configured" : "Prompt model is ready";
    detail = viaCloud ? "The built-in Prompt model is not available here, so prompts go to the configured Firebase AI Logic fallback. It is untested until a prompt succeeds." : summary;
    if (showDownloadButton) action = "download";
  } else if (report.languageModel === "downloading") {
    headline = "Downloading the on-device models";
    detail = "Ask and prompt tools unlock when the Prompt model is ready.";
    action = "download";
  } else if (report.languageModel === "downloadable") {
    headline = "Download the on-device models";
    detail = "One download, then Ask and prompt tools unlock.";
    action = "download";
  } else {
    headline = "On-device AI is not available in this Chrome";
    detail = "Auto-Fill still fills from your saved facts. Open the Chrome setup page below to see why.";
    action = "inspect";
  }
  return { phase, allReady, promptReady, showProgress: !allReady, showDownloadButton, summary, ctaText, headline, detail, action };
}

// Label of the Auto-Fill button. Saved facts always fill without a model; only
// long answers use the Prompt model, so "with AI" is claimed only when it is
// ready. `report` is as for modelPanelView.
export const AUTOFILL_LABEL_AI = "Auto-Fill Active Form with AI";
export const AUTOFILL_LABEL_FACTS = "Auto-Fill Active Form (saved facts)";
export function autofillButtonLabel(report) {
  return report?.languageModel === "available" ? AUTOFILL_LABEL_AI : AUTOFILL_LABEL_FACTS;
}

// Hostname of a regular web page, or "" for anything else. chrome-extension://
// pages parse with the extension ID as their hostname, so only http(s) counts.
export function webHostname(url) {
  try {
    const u = new URL(url || "");
    return u.protocol === "http:" || u.protocol === "https:" ? u.hostname : "";
  } catch {
    return "";
  }
}

// Start/stop button state for the Observer tab.
export function observeView({ hostname, enabled } = {}) {
  if (!hostname) {
    return { label: "Open a website to start observing", disabled: true, pressed: false, hint: "Observer works on regular websites, not browser pages." };
  }
  if (enabled) {
    return { label: `Stop observing ${hostname}`, disabled: false, pressed: true, hint: "What you type here is saved as drafts at form submits and step buttons. Review them in the queue; nothing reaches your vault until you approve." };
  }
  return { label: `Start observing ${hostname}`, disabled: false, pressed: false, hint: "" };
}

// Disclosure shown before "Improve automatically" when a cloud fallback is
// configured: the loop sends the user's saved sample text to the model, so
// when cloud can be used the user must agree first. Returns null when no cloud
// is configured (on-device only, nothing leaves the device).
export function improveCloudNotice(report, { cloudConfigured = false, action = "improve" } = {}) {
  if (!cloudConfigured) return null;
  const path = !report
    ? "Chrome's on-device model is used when it is available; otherwise Google's Firebase AI Logic in the cloud is used."
    : report.languageModel === "available"
      ? "Chrome's on-device model is used first; Google's Firebase AI Logic in the cloud is used if it fails."
      : "On-device AI is not available here, so every step would go to Google's Firebase AI Logic in the cloud.";
  if (action === "run") {
    return `${path} Running samples sends each saved sample question to the model, so your saved sample questions can leave this device. Your Ask source ticks do not apply here.`;
  }
  return `${path} Improving runs your saved samples through the model, so your saved sample questions, the model's answers and the guidance lines tried are sent to the model, and so they can leave this device. Your Ask source ticks do not apply here.`;
}

// Auto-Fill drafting sends the page text excerpt and the vault facts used in
// each draft prompt to the model. Cloud can be used, so ask first and say what leaves.
export function autofillCloudNotice(report, { cloudConfigured = false, pageChars = 0, maxPageChars = 2500 } = {}) {
  if (!cloudConfigured) return null;
  const path = !report
    ? "Chrome's on-device model is used when it is available; otherwise Google's Firebase AI Logic in the cloud is used."
    : report.languageModel === "available"
      ? "Chrome's on-device model is used first; Google's Firebase AI Logic in the cloud is used if it fails."
      : "On-device AI is not available here, so drafting would go to Google's Firebase AI Logic in the cloud.";
  const page = pageChars > 0
    ? `an excerpt of this page's text (${Math.min(pageChars, maxPageChars)} of up to ${maxPageChars} characters)`
    : "no page text (this page has none to send)";
  return `${path} Drafting essay answers sends, for each question, ${page}, the question itself, and the vault facts used for the draft (your bio, work, education and profile links). They can leave this device.`;
}

// Run Test Prompt sends the typed prompt (and the saved guidance lines added to it) to the model.
export function promptRunCloudNotice(report, { cloudConfigured = false } = {}) {
  if (!cloudConfigured) return null;
  const path = !report
    ? "Chrome's on-device model is used when it is available; otherwise Google's Firebase AI Logic in the cloud is used."
    : report.languageModel === "available"
      ? "Chrome's on-device model is used first; Google's Firebase AI Logic in the cloud is used if it fails."
      : "On-device AI is not available here, so this prompt would go to Google's Firebase AI Logic in the cloud.";
  return `${path} Running this test sends the prompt you typed and your saved guidance lines to the model, so they can leave this device.`;
}

// Which backend answered the last prompt. Never says on-device unless known.
export function backendLabel(session) {
  if (!session) return "backend unknown";
  if (!session.isHybrid) return "on-device (Chrome built-in model)";
  if (session.lastBackend === "on_device") return "on-device";
  if (session.lastBackend === "in_cloud") return "cloud (Firebase AI Logic)";
  return "backend not reported (on-device or cloud)";
}

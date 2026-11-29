import { describe, it, expect } from "vitest";
import { autofillButtonLabel, improveCloudNotice, modelPanelView, observeView, webHostname } from "../extension/lib/panel-state.js";

const r = (languageModel, summarizer, writer) => ({ languageModel, summarizer, writer });

describe("modelPanelView with a configured cloud fallback", () => {
  it("keeps prompt tools usable when the built-in Prompt model is unavailable", () => {
    const report = { languageModel: "unavailable", summarizer: "unavailable", writer: "unavailable" };
    expect(modelPanelView(report).promptReady).toBe(false);
    const v = modelPanelView(report, { cloudConfigured: true });
    expect(v.promptReady).toBe(true);
    expect(v.headline).toMatch(/Cloud fallback is configured/);
  });
});

describe("modelPanelView", () => {
  it("checking when report is null", () => {
    const v = modelPanelView(null);
    expect(v.phase).toBe("checking");
    expect(v.promptReady).toBe(false);
    expect(v.showProgress).toBe(false);
    expect(v.ctaText).toMatch(/Checking/);
  });
  it("ready hides progress and download", () => {
    const v = modelPanelView(r("available", "available", "available"));
    expect(v).toMatchObject({ phase: "ready", allReady: true, promptReady: true, showProgress: false, showDownloadButton: false, ctaText: "" });
    expect(v.summary).toBe("All 3 on-device models are ready.");
  });
  it("downloadable shows button and CTA", () => {
    const v = modelPanelView(r("downloadable", "downloadable", "downloadable"));
    expect(v).toMatchObject({ phase: "download", showDownloadButton: true, showProgress: true, promptReady: false });
    expect(v.ctaText).toMatch(/Download the built-in models/);
  });
  it("downloading shows unlock CTA", () => {
    const v = modelPanelView(r("downloading", "available", "available"));
    expect(v.phase).toBe("download");
    expect(v.ctaText).toMatch(/Downloading/);
  });
  it("prompt ready while another model downloads keeps tools and progress", () => {
    const v = modelPanelView(r("available", "downloading", "available"));
    expect(v).toMatchObject({ promptReady: true, showProgress: true, showDownloadButton: true, ctaText: "" });
  });
  it("writer unavailable: no download button, progress still shown", () => {
    const v = modelPanelView(r("available", "available", "unavailable"));
    expect(v).toMatchObject({ phase: "blocked", showDownloadButton: false, showProgress: true, promptReady: true });
    expect(v.summary).toContain("Writer (unavailable)");
  });
  it("prompt unavailable gives details CTA", () => {
    const v = modelPanelView(r("unavailable", "available", "available"));
    expect(v.phase).toBe("blocked");
    expect(v.ctaText).toMatch(/unavailable in this Chrome/);
  });
});

describe("webHostname", () => {
  it("returns the hostname for http and https pages only", () => {
    expect(webHostname("https://example.com/a?b=1")).toBe("example.com");
    expect(webHostname("http://localhost:3000/")).toBe("localhost");
  });
  it("returns empty for extension, browser, file and invalid URLs", () => {
    expect(webHostname("chrome-extension://jfiliipleginbfhfablnpcepnjeploal/sidepanel.html")).toBe("");
    expect(webHostname("chrome://extensions")).toBe("");
    expect(webHostname("file:///tmp/a.html")).toBe("");
    expect(webHostname("")).toBe("");
    expect(webHostname(undefined)).toBe("");
  });
});

describe("observeView", () => {
  it("no hostname disables", () => {
    expect(observeView({})).toMatchObject({ label: "Open a website to start observing", disabled: true, pressed: false });
    expect(observeView()).toMatchObject({ disabled: true });
  });
  it("start when off", () => {
    expect(observeView({ hostname: "a.com", enabled: false })).toMatchObject({ label: "Start observing a.com", disabled: false, pressed: false });
  });
  it("stop when on", () => {
    expect(observeView({ hostname: "a.com", enabled: true })).toMatchObject({ label: "Stop observing a.com", pressed: true });
  });
});

describe("autofillButtonLabel", () => {
  it("claims AI only when the Prompt model is available", () => {
    expect(autofillButtonLabel(r("available", "available", "available"))).toMatch(/with AI/);
    for (const st of ["unavailable", "downloadable", "downloading"]) {
      expect(autofillButtonLabel(r(st, st, st))).not.toMatch(/AI/);
    }
    expect(autofillButtonLabel(null)).not.toMatch(/AI/);
  });
});

describe("modelPanelView status card", () => {
  it("ready: one headline, no action", () => {
    const v = modelPanelView({ languageModel: "available", summarizer: "available", writer: "available" });
    expect(v).toMatchObject({ headline: "On-device AI is ready", action: null });
  });
  it("downloadable: download action", () => {
    const v = modelPanelView({ languageModel: "downloadable", summarizer: "downloadable", writer: "downloadable" });
    expect(v).toMatchObject({ headline: "Download the on-device models", action: "download" });
  });
  it("downloading: keeps the download action visible with progress headline", () => {
    const v = modelPanelView({ languageModel: "downloading", summarizer: "available", writer: "available" });
    expect(v).toMatchObject({ headline: "Downloading the on-device models", action: "download" });
  });
  it("prompt unavailable: inspect action, says Auto-Fill still works from saved facts", () => {
    const v = modelPanelView({ languageModel: "unavailable", summarizer: "unavailable", writer: "unavailable" });
    expect(v.action).toBe("inspect");
    expect(v.headline).toMatch(/not available/);
    expect(v.detail).toMatch(/saved facts/);
  });
  it("prompt ready but writer unavailable: names the limit, no action", () => {
    const v = modelPanelView({ languageModel: "available", summarizer: "available", writer: "unavailable" });
    expect(v).toMatchObject({ headline: "Prompt model is ready", action: null });
    expect(v.detail).toContain("Writer (unavailable)");
  });
});

describe("improveCloudNotice", () => {
  it("is null with no cloud config, and names the active path otherwise", () => {
    expect(improveCloudNotice({ languageModel: "unavailable" }, { cloudConfigured: false })).toBeNull();
    expect(improveCloudNotice({ languageModel: "unavailable" }, { cloudConfigured: true })).toMatch(/every step would go to Google/);
    expect(improveCloudNotice({ languageModel: "available" }, { cloudConfigured: true })).toMatch(/on-device model is used first/);
    expect(improveCloudNotice(null, { cloudConfigured: true })).toMatch(/Firebase AI Logic in the cloud is used/);
    expect(improveCloudNotice({ languageModel: "unavailable" }, { cloudConfigured: true, action: "run" })).toMatch(/Running samples sends each saved sample question/);
    expect(improveCloudNotice({ languageModel: "unavailable" }, { cloudConfigured: false, action: "run" })).toBeNull();
  });
});

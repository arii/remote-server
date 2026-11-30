// ============================================================================
// LocalForm AI - Firebase AI Logic configuration template (#BuildHybridAI)
// ============================================================================
// The extension runs hybrid inference through Firebase AI Logic: on-device
// Gemini Nano (Chrome Prompt API) first, with seamless cloud fallback through
// the Gemini Developer API (free tier, no billing required).
//
// SETUP (about 5 minutes):
//   1. Copy this file to `firebase-config.js` in this same directory.
//      That file is gitignored and must never be committed.
//   2. In the Firebase console (https://console.firebase.google.com), create
//      a project, then go to AI Services > AI Logic > Get started and choose
//      the "Gemini Developer API" provider (no-cost).
//   3. Register a Web app in the project and paste its config values below.
//   4. Firebase may enforce App Check for AI Logic on new projects. This build
//      has no attestation provider. It activates App Check only when
//      appCheckDebugToken is set below, using the SDK debug mode, so the
//      token must be registered in the Firebase console under Security >
//      App Check > Apps > Manage debug tokens. Without a token, App Check is
//      not active and a cloud call can be rejected on an enforcing project.
//      To mint one, run the extension once with appCheckDebugToken: "true"
//      and copy the token Chrome logs to the console, then register it.
//      Debug tokens stay local to your machine and are never shared.
//   5. Re-run `npm run build` and reload the unpacked extension.
//
// Without this file the extension still works on-device through Chrome's
// built-in LanguageModel/Summarizer APIs, but then it does NOT call Firebase
// AI Logic at all: the hybrid session is only created when this config is
// usable. A run without this file therefore does not exercise the Firebase
// AI Logic path.
//
// Hackathon rules (https://firebasehybridaihackathon.devpost.com/rules) say
// entrants must not include production API keys or live Google Cloud project
// secrets in the repository, submission form or testing instructions, and that
// App Check debug tokens are accepted in submissions. Keep real config values
// and debug tokens out of the repository. How a judge should run the Firebase
// path with their own free Firebase project is the entrant's decision to
// settle against those rules; this file does not claim it satisfies them.
//
// Never commit real config values or debug tokens.

export const firebaseConfig = {
  apiKey: "",
  authDomain: "",
  projectId: "",
  appId: ""
};

// Debug token string, or the literal string "true" to mint a new one on the
// next run (printed to the side panel's DevTools console). Empty disables
// App Check debug mode; on-device inference still works without it.
export const appCheckDebugToken = "";

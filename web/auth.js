"use strict";
// The server answers only requests that carry this run's secret (a cookie it sets when the app or bin/kikitori
// opens the page), or, on a phone through Tailscale, the phone's Tailscale login. A refused request means the server
// restarted with a new secret: the app opens the page again with it; a browser shows how to get back in.
(() => {
  const app = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.kikitori;
  const realFetch = window.fetch.bind(window);
  let told = false;
  const signedOut = () => {
    if (told) return;
    told = true;
    if (app) return app.postMessage("reauth");
    const note = document.createElement("div");
    note.className = "signed-out";
    note.textContent = location.protocol === "https:"
      ? "Kikitori didn't let this device in. Check that Tailscale is on, then reload."
      : "Kikitori restarted. Run bin/kikitori to open it again.";
    document.body.append(note);
  };
  window.fetch = async (...args) => {
    const r = await realFetch(...args);
    if (r.status === 401) signedOut();
    return r;
  };
})();

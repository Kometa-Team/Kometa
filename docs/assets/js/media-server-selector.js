// Show server-specific documentation and remember the choice across pages.
(function () {
  "use strict";
  const storageKey = "kometa-media-server";
  const servers = ["plex", "emby", "jellyfin", "silo"];
  let dispose = function () {};

  function storedServer() {
    try {
      const value = localStorage.getItem(storageKey);
      return servers.includes(value) ? value : "plex";
    } catch (_) {
      return "plex";
    }
  }

  function saveServer(server) {
    try { localStorage.setItem(storageKey, server); } catch (_) { /* Storage can be disabled. */ }
  }

  function initialize() {
    dispose();
    const forms = Array.from(document.querySelectorAll("[data-media-server-selector]"));
    const content = Array.from(document.querySelectorAll("[data-media-server]"));
    if (!forms.length && !content.length) return;
    let server = storedServer();

    function render() {
      forms.forEach(form => {
        const select = form.querySelector("select[name='media-server']");
        if (select) select.value = server;
      });
      content.forEach(block => {
        block.hidden = !block.dataset.mediaServer.split(/\s+/).includes(server);
      });

      // The contents list is built from every static heading. Hide links whose
      // target is inside a server-specific block that is currently hidden.
      document.querySelectorAll(".md-nav--secondary a[href*='#']").forEach(link => {
        let id;
        try { id = decodeURIComponent(new URL(link.href).hash.slice(1)); } catch (_) { return; }
        const target = document.getElementById(id);
        const item = link.closest("li");
        if (target && item) item.hidden = !!target.closest("[data-media-server][hidden]");
      });
    }

    function changed(event) {
      const value = event.target.value;
      if (!servers.includes(value)) return;
      server = value;
      saveServer(server);
      render();
    }

    function reset(event) {
      server = "plex";
      saveServer(server);
      render();
      event.currentTarget.closest("form")?.querySelector("select[name='media-server']")?.focus();
    }

    const preventSubmit = event => event.preventDefault();
    forms.forEach(form => {
      form.addEventListener("change", changed);
      form.addEventListener("submit", preventSubmit);
      form.querySelector("[data-media-server-reset]")?.addEventListener("click", reset);
    });
    dispose = function () {
      forms.forEach(form => {
        form.removeEventListener("change", changed);
        form.removeEventListener("submit", preventSubmit);
        form.querySelector("[data-media-server-reset]")?.removeEventListener("click", reset);
      });
    };
    render();
  }

  if (typeof document$ !== "undefined") document$.subscribe(initialize);
  else if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initialize);
  else initialize();
})();

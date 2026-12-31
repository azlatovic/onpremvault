// Refreshes the progress of a running backup. Without JavaScript the page reloads itself.
"use strict";

const box = document.getElementById("progress");
const which = box && box.dataset.worker ? "?worker=" + box.dataset.worker : "";

async function refresh() {
  try {
    const response = await fetch("/progress" + which);
    if (response.status === 401) {
      window.location.replace("/login");
      return;
    }
    if (!response.ok) throw new Error(String(response.status));
    const active = response.headers.get("X-Active");
    if (active !== box.dataset.active) {
      window.location.replace("/" + which);
      return;
    }
    if (active === "1") box.innerHTML = await response.text();
  } catch {
    // The page may be restarting; try again.
  }
  window.setTimeout(refresh, box.dataset.active === "1" ? 2000 : 15000);
}

if (box) window.setTimeout(refresh, 2000);

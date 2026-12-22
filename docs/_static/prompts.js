/* SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0 */

document.addEventListener("DOMContentLoaded", () => {
  for (const pre of document.querySelectorAll("article .highlight-text pre")) {
    const block = pre.closest(".highlight-text");
    if (block.previousElementSibling?.textContent.trim() !== "Prompt") continue;
    const step = block.closest("section").querySelector("h1, h2, h3, h4").textContent.replace(/#$/, "");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "prompt-copy";
    button.title = "Copy prompt";
    button.setAttribute("aria-label", "Copy prompt for " + step);
    button.innerHTML = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none"
      stroke="currentColor" stroke-width="1.8" aria-hidden="true">
      <rect x="8" y="8" width="13" height="13" rx="2"/>
      <path d="M15 5V4a1 1 0 0 0-1-1H5a2 2 0 0 0-2 2v9a1 1 0 0 0 1 1h1"/>
    </svg>`;
    const status = document.createElement("span");
    status.className = "prompt-status";
    status.setAttribute("role", "status");
    let timer;
    button.addEventListener("click", async () => {
      let copied = false;
      try {
        await navigator.clipboard.writeText(pre.textContent.trim());
        copied = true;
      } catch {
        // Private HTTP previews and local files can lack the Clipboard API.
        const selection = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(pre);
        selection.removeAllRanges();
        selection.addRange(range);
        try { copied = document.execCommand("copy"); } catch {}
        if (copied) selection.removeAllRanges();
      }
      status.textContent = copied ? "Copied" : "Selected. Press Ctrl+C or ⌘C";
      clearTimeout(timer);
      timer = setTimeout(() => { status.textContent = ""; }, 2200);
    });
    block.append(button, status);
  }
});

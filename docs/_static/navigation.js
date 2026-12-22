/* SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0 */

document.addEventListener("DOMContentLoaded", () => {
  const tree = document.querySelector(".workspace-tree");
  if (!tree) return;
  const current = tree.querySelector('a[aria-current="page"]');

  // The active page can be reached from an article inside a collapsed branch.
  // Reveal its ancestors for this visit without changing the reader's preference.
  for (const branch of tree.querySelectorAll("li > details")) {
    const key = "ucw:collapsed:" + branch.previousElementSibling.pathname;
    try {
      branch.open = branch.contains(current) || !sessionStorage.getItem(key);
      let previous = branch.open;
      branch.addEventListener("toggle", () => {
        if (branch.open === previous) return;
        previous = branch.open;
        if (branch.open) sessionStorage.removeItem(key);
        else sessionStorage.setItem(key, "1");
      });
    } catch {
      // Offline browsers may disable storage. Keep the default expanded tree.
    }
  }

  // Preserve the position for nearby links. For jumps, bring only the tree
  // back to the current entry, leaving the article and its anchor untouched.
  function revealCurrent() {
    if (!current || !tree.clientHeight || !current.getClientRects().length) return;
    const view = tree.getBoundingClientRect();
    const row = current.getBoundingClientRect();
    if (row.top < view.top || row.bottom > view.bottom) {
      tree.scrollTop += row.top - view.top - tree.clientHeight / 3;
    }
  }

  const scrollKey = "ucw:tree-scroll";
  try {
    tree.scrollTop = Number(sessionStorage.getItem(scrollKey));
    window.addEventListener("pagehide", () => {
      if (tree.clientHeight) sessionStorage.setItem(scrollKey, tree.scrollTop);
    });
  } catch {
    // Revealing the current entry works without saved state.
  }
  // The theme moves the tree into a dialog on small screens.
  new ResizeObserver(revealCurrent).observe(tree);
  document.querySelector('button.primary-toggle')?.addEventListener("click", () => {
    requestAnimationFrame(() => {
      revealCurrent();
      // In landscape the drawer itself may also need to scroll.
      if (tree.closest("dialog[open]")) current?.scrollIntoView({ block: "nearest" });
    });
  });
  window.addEventListener("pageshow", revealCurrent);
});

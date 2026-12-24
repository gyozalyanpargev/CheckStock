"use strict";
// Отдельный файл в <head>: тема применяется до первой отрисовки, без вспышки.
(() => {
  let saved = null;
  try {
    saved = localStorage.getItem("checkstock-theme");
  } catch {
    // хранилище недоступно, берём системную тему
  }
  const dark = saved ? saved === "dark" : window.matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.dataset.theme = dark ? "dark" : "light";
})();

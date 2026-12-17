// Loaded before the stylesheet, so a saved theme applies before the first paint.
try {
  const saved = localStorage.getItem("theme");
  if (saved) document.documentElement.dataset.theme = saved;
} catch { /* storage is blocked: follow the system setting */ }

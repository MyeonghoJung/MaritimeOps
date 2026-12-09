try {
  const mode = localStorage.getItem("maritime.theme") || "system";
  document.documentElement.dataset.theme =
    mode === "system"
      ? matchMedia("(prefers-color-scheme: dark)").matches
        ? "dark"
        : "light"
      : mode === "dim"
        ? "dark"
        : mode;
  document.documentElement.dataset.dim = String(mode === "dim");
} catch {
  /* The server also restores preferences after loading. */
}

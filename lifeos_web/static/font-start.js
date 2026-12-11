(() => {
  if (!document.fonts) return;
  const root = document.documentElement;
  const { family, weights } = document.currentScript.dataset;
  root.dataset.fonts = "loading";
  window.siteFontsReady = new Promise(resolve => {
    const choose = status => {
      if (root.dataset.fonts !== "loading") return;
      clearTimeout(deadline);
      root.dataset.fonts = status;
      resolve();
    };
    const deadline = setTimeout(() => choose("fallback"), 700);
    document.addEventListener("DOMContentLoaded", () => {
      if (root.dataset.fonts !== "loading") return;
      const requested = weights.split(" ").map(weight => document.fonts.load(`${weight} 16px "${family}"`));
      Promise.all(requested).then(
        faces => choose(faces.every(group => group.length > 0) ? "ready" : "fallback"),
        () => choose("fallback"),
      );
    }, { once: true });
  });
})();

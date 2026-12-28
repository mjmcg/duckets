// Sets light or dark, and the text size, before the page first shows. In a file of its own, not in
// index.html, because the server's security policy blocks scripts written into the page.
{
  const root = document.documentElement;
  const computer = matchMedia("(prefers-color-scheme: dark)");
  let chosen = null; // on the Appearance page: it stands even where the browser blocks storage
  const read = (key) => {
    if (chosen) return chosen[key];
    try {
      return localStorage.getItem(`duckets.appearance.${key}`);
    } catch {
      return null; // The browser blocks storage: follow the computer, at the usual size.
    }
  };
  const apply = () => {
    const mode = read("mode");
    const size = read("textSize");
    root.dataset.mode =
      mode === "light" || mode === "dark" ? mode : computer.matches ? "dark" : "light";
    if (["sm", "lg", "xl"].includes(size)) root.dataset.textSize = size;
    else delete root.dataset.textSize;
  };
  root.dataset.theme = "duckets";
  apply();
  computer.addEventListener("change", apply);
  addEventListener("duckets:appearance", (event) => {
    chosen = event.detail;
    apply();
  });
  // Another tab changed it. No key means everything was cleared.
  addEventListener("storage", ({ key }) => {
    if (key !== null && !key.startsWith("duckets.appearance.")) return;
    chosen = null;
    apply();
  });
}

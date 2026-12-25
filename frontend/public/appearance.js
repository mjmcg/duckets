// Sets light or dark before the page first shows. In a file of its own, not in index.html,
// because the server's security policy blocks scripts written into the page.
{
  const root = document.documentElement;
  const computer = matchMedia("(prefers-color-scheme: dark)");
  const apply = () => {
    let mode = null;
    try {
      mode = localStorage.getItem("duckets.appearance.mode");
    } catch {
      // The browser blocks storage: follow the computer.
    }
    if (mode !== "light" && mode !== "dark") mode = computer.matches ? "dark" : "light";
    root.dataset.mode = mode;
  };
  root.dataset.theme = "duckets";
  apply();
  computer.addEventListener("change", apply);
}

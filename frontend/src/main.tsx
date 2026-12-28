import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
// Latin last: both sets cover the space, and the last one wins, so Latin Extended loads only when used.
import "@fontsource/hanken-grotesk/latin-ext-400.css";
import "@fontsource/hanken-grotesk/latin-ext-500.css";
import "@fontsource/hanken-grotesk/latin-ext-600.css";
import "@fontsource/hanken-grotesk/latin-ext-700.css";
import "@fontsource/hanken-grotesk/latin-400.css";
import "@fontsource/hanken-grotesk/latin-500.css";
import "@fontsource/hanken-grotesk/latin-600.css";
import "@fontsource/hanken-grotesk/latin-700.css";
import { App } from "./App";
import "./styles.css";

const root = document.getElementById("root");
if (!root) throw new Error("Missing Duckets app root");

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>,
);

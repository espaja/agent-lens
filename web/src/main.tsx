import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./styles/tokens.css";
import "./styles/obsidian.css";
import "./styles/canvas-session.css";
import "./styles/controls.css";
import "./styles/manage.css";
import "./styles/tactile.css";
import "./styles/bounty-hall.css";
import "./styles/matters.css";
import "./styles/overview.css";
import "./styles/attention.css";
import "./styles/usage.css";
import { App } from "./App";

const rootElement = document.getElementById("root");
if (rootElement) {
  createRoot(rootElement).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
}

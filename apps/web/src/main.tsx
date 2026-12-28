import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import { setRequestLocale } from "./backend/api";
import { primeInitialWorkspace } from "./backend/workspace";
import AssistantTracePage from "./features/assistant/AssistantTracePage";
import { I18nProvider } from "./i18n/I18nProvider";
import { detectLocale } from "./i18n/locale";
import { setActiveLocale } from "./i18n/messages";

const root = document.getElementById("root");
if (!root) throw new Error("Missing application root");
const detectedLocale = detectLocale();
setActiveLocale(detectedLocale);
setRequestLocale(detectedLocale);
const params = new URLSearchParams(window.location.search);
const recovery = document.querySelector('meta[name="folder-recovery"]');
const FolderRecovery = React.lazy(() => import("./features/canvas/FolderRecovery"));
const home = location.pathname === "/" && params.has("home") && !params.has("setup");
if (!recovery && !params.has("traceProject") && !home) primeInitialWorkspace();
ReactDOM.createRoot(root).render(
  <React.StrictMode>
    <I18nProvider>
      {recovery ? <React.Suspense fallback={null}><FolderRecovery /></React.Suspense> : params.has("traceProject") ? <AssistantTracePage params={params} /> : <App home={home} />}
    </I18nProvider>
  </React.StrictMode>,
);

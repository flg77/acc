import React from "react";
import ReactDOM from "react-dom/client";
import "@patternfly/react-core/dist/styles/base.css";
// The ACC layer of the design system: the state vocabulary and the four
// patterns PatternFly has no word for.  The same file the preview cards use —
// the card is the spec, nothing is drawn twice.
import "../design-system/acc.css";
import "./styles.css";
// The ACC look (palette, panels, canvas) — after the rest, so it wins.
import "./theme/theme.css";
import App from "./App";
import { BrandingProvider } from "./theme/branding";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <BrandingProvider>
      <App />
    </BrandingProvider>
  </React.StrictMode>,
);

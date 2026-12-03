// Branding — the colour palette, light / dark, and a corporate logo.
//
// The default is the Summit Connect deck's look: a dark canvas, Red Hat red.
// A palette is three colours (brand, light, dark); src/theme/theme.css derives
// every PatternFly token it changes from them, so a palette is all a person
// has to pick.  The colours and light / dark are each person's own, kept in
// this browser's localStorage like the session token.  The logo belongs to the
// deployment: where the server keeps one (/api/branding — a ConfigMap on
// OpenShift), every session shows that; elsewhere it falls back to this browser.

import { createContext, useCallback, useContext, useEffect, useState } from "react";
import type { ReactNode } from "react";
import { fetchBranding } from "../api/client";
import type { ServerBranding } from "../api/client";

export interface Palette {
  brand: string;
  light: string;
  dark: string;
}

export interface Preset extends Palette {
  id: string;
  name: string;
}

export const PRESETS: Preset[] = [
  { id: "summit", name: "Summit red", brand: "#ee0000", light: "#ff8080", dark: "#a30000" },
  { id: "prism", name: "Prism blue", brand: "#3b82f6", light: "#22d3ee", dark: "#7c3aed" },
  { id: "violet", name: "Violet", brand: "#9333ea", light: "#c084fc", dark: "#6b21a8" },
  { id: "teal", name: "Teal", brand: "#0d9488", light: "#5eead4", dark: "#115e59" },
  { id: "amber", name: "Amber", brand: "#ec7a08", light: "#fbbf24", dark: "#b45309" },
];

export type Appearance = "dark" | "light" | "system";

export interface Branding {
  /** A preset id, or "custom" for `custom`. */
  palette: string;
  custom: Palette;
  appearance: Appearance;
  /** A data: URL, or null for the ACC mark — used only where the server keeps none. */
  logo: string | null;
}

export const DEFAULT_BRANDING: Branding = {
  palette: "summit",
  custom: { brand: PRESETS[0].brand, light: PRESETS[0].light, dark: PRESETS[0].dark },
  appearance: "dark",
  logo: null,
};

const KEY = "acc.webgui.branding";

function load(): Branding {
  try {
    const raw = localStorage.getItem(KEY);
    return raw ? { ...DEFAULT_BRANDING, ...JSON.parse(raw) } : DEFAULT_BRANDING;
  } catch {
    return DEFAULT_BRANDING;
  }
}

export function paletteOf(b: Branding): Palette {
  return b.palette === "custom" ? b.custom : (PRESETS.find((p) => p.id === b.palette) ?? PRESETS[0]);
}

const prefersDark = window.matchMedia("(prefers-color-scheme: dark)");

function apply(b: Branding) {
  const root = document.documentElement;
  const p = paletteOf(b);
  root.classList.add("acc-theme");
  root.style.setProperty("--acc-brand", p.brand);
  root.style.setProperty("--acc-brand-light", p.light);
  root.style.setProperty("--acc-brand-dark", p.dark);
  // PatternFly themes by a class on <html>.
  const dark = b.appearance === "dark" || (b.appearance === "system" && prefersDark.matches);
  root.classList.toggle("pf-v6-theme-dark", dark);
}

interface BrandingState {
  branding: Branding;
  setBranding: (b: Branding) => void;
  /** What the server keeps; null until asked, or when it could not be asked. */
  server: ServerBranding | null;
  /** Ask again — after sign-in, and after the logo was changed. */
  refreshServer: () => void;
  /** The logo the masthead shows. */
  logo: string | null;
}

const BrandingContext = createContext<BrandingState>({
  branding: DEFAULT_BRANDING,
  setBranding: () => {},
  server: null,
  refreshServer: () => {},
  logo: null,
});

export function BrandingProvider({ children }: { children: ReactNode }) {
  // Applied before the first render too, so the page never flashes light.
  const [branding, setState] = useState<Branding>(() => {
    const b = load();
    apply(b);
    return b;
  });

  useEffect(() => {
    apply(branding);
    // "system" follows the OS setting, live.
    const onChange = () => apply(branding);
    prefersDark.addEventListener("change", onChange);
    return () => prefersDark.removeEventListener("change", onChange);
  }, [branding]);

  const [server, setServer] = useState<ServerBranding | null>(null);
  // Before sign-in this is refused; the shell asks again once it is mounted.
  const refreshServer = useCallback(() => {
    fetchBranding().then(setServer, () => setServer(null));
  }, []);

  const setBranding = (b: Branding) => {
    setState(b);
    try {
      localStorage.setItem(KEY, JSON.stringify(b));
    } catch {
      // Storage full or blocked: the choice holds for this page view only.
    }
  };

  return (
    <BrandingContext.Provider
      value={{
        branding,
        setBranding,
        server,
        refreshServer,
        logo: server?.stored ? server.logo : branding.logo,
      }}
    >
      {children}
    </BrandingContext.Provider>
  );
}

export const useBranding = () => useContext(BrandingContext);

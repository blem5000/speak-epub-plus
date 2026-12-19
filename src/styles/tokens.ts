/**
 * Design tokens distilled from DESIGN.md (neutral + single accent blue).
 * Used as JS source of truth; CSS vars in globals.css mirror these values.
 * Tailwind theme extends via tailwind.config.ts importing this file.
 */
export const tokens = {
  colors: {
    background: "#17181B",
    backgroundDark: "#17181B",
    sidebar: "#121316",
    foreground: "#F3F4F6",
    foregroundDark: "#F3F4F6",
    muted: "#26282D",
    mutedDark: "#26282D",
    mutedForeground: "#9BA1AB",
    mutedForegroundDark: "#9BA1AB",
    border: "#2B2E34",
    borderDark: "#2B2E34",
    input: "#353840",
    inputDark: "#353840",
    ring: "#5B8AF5",
    ringDark: "#5B8AF5",
    primary: "#F3F4F6",
    primaryForeground: "#17181B",
    primaryDark: "#F3F4F6",
    primaryForegroundDark: "#17181B",
    accent: "#4D7EF7",
    accentForeground: "#FFFFFF",
    accentDark: "#4D7EF7",
    accentForegroundDark: "#FFFFFF",
    success: "#34D399",
    warning: "#FBBF24",
    destructive: "#F87171",
    card: "#202226",
    cardDark: "#202226",
  },
  typography: {
    display: {
      fontFamily: "Inter, Geist Sans, system-ui, sans-serif",
      fontSize: "28px",
      fontWeight: "600",
      lineHeight: "1.2",
      letterSpacing: "-0.02em",
    },
    displaySm: {
      fontFamily: "Inter, Geist Sans, system-ui, sans-serif",
      fontSize: "20px",
      fontWeight: "600",
      lineHeight: "1.25",
    },
    heading: {
      fontFamily: "Inter, Geist Sans, system-ui, sans-serif",
      fontSize: "16px",
      fontWeight: "600",
      lineHeight: "1.4",
    },
    body: {
      fontFamily: "Inter, Geist Sans, system-ui, sans-serif",
      fontSize: "14px",
      fontWeight: "400",
      lineHeight: "1.5",
    },
    bodySm: {
      fontFamily: "Inter, Geist Sans, system-ui, sans-serif",
      fontSize: "13px",
      fontWeight: "400",
      lineHeight: "1.5",
    },
    mono: {
      fontFamily: "JetBrains Mono, ui-monospace, monospace",
      fontSize: "12px",
      fontWeight: "400",
      lineHeight: "1.5",
    },
  },
  rounded: {
    sm: "6px",
    md: "8px",
    lg: "12px",
    xl: "16px",
    full: "9999px",
  },
  spacing: {
    xs: "4px",
    sm: "8px",
    md: "16px",
    lg: "24px",
    xl: "32px",
    "2xl": "48px",
  },
} as const;

export type Tokens = typeof tokens;

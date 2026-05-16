"""AEUF brand-essence theme.

Ported from the Claude Design `cost-forecaster` handoff bundle.
- Magenta primary (Harmony), deep purple anchor (Heart), Vision blue for data.
- Glass cards with purple-tinted shadows.
- Inter via Google Fonts, light-mode default with dark-mode hooks.
"""
from __future__ import annotations

# ── Core brand palette ───────────────────────────────────────────────────────
HUSTLE     = "#d30c55"   # crimson-magenta, primary CTA
INSPIRED   = "#ed1944"   # warm red
HUNGER     = "#b01c87"   # deep magenta
HARMONY    = "#d40e8c"   # bright magenta — signature
HEART      = "#582873"   # deep purple — anchor
VISION     = "#5990f0"   # sky blue — data / AI accent
ZEAL       = "#4ec7ea"   # cyan — energy
CLOUD      = "#3e332d"   # warm dark brown-grey
PURPLE_MID = "#7b3fa0"   # bridge purple

# Tints
HARMONY_LITE  = "#e8daff"
HARMONY_SHEER = "#efedfe"
HUNGER_LITE   = "#f8d5f8"
VISION_LITE   = "#d0e2ff"
VISION_SHEER  = "#e5f6ff"
HUSTLE_LITE   = "#ffe0ea"
ZEAL_LITE     = "#d4f3fb"

# Text
TEXT_PRIMARY = "#1a1520"
TEXT_BODY    = "#4a4252"
TEXT_MUTED   = "#8a8292"
TEXT_FAINT   = "#b0a8b8"

# Surfaces
SURFACE        = "#ffffff"
SURFACE_RAISED = "#fafafa"
SURFACE_OVER   = "#f5f5f5"
PAGE_BG        = "#f7f4fb"
DARK_SURFACE   = "#1a1520"

# Borders + shadows (used both raw and via CSS)
BORDER_LIGHT  = "rgba(232,218,255,0.6)"
BORDER_MEDIUM = "rgba(232,218,255,0.95)"
BORDER_STRONG = "rgba(123,63,160,0.22)"

# Semantic
SUCCESS = "#22c55e"
WARNING = "#f59e0b"
ERROR   = "#ef4444"
INFO    = VISION

# Vendor colours — brand-aligned for parity with the design
VENDOR_COLOR = {
    "copilot":     VISION,     # GitHub Copilot → Vision blue
    "claude-code": HARMONY,    # Claude Code → signature magenta
}

# Categorical chart palette (avoid clashing with vendor + practice colours)
MODEL_COLORS = [
    HARMONY, VISION, HEART, ZEAL, HUSTLE,
    PURPLE_MID, INSPIRED, HUNGER, "#2ba4c4", "#84CC16",
]

PLAN_COLOR = {
    "enterprise": VISION,
    "api":        ZEAL,
    "max20":      HEART,
    "max":        HARMONY,
    "pro":        TEXT_FAINT,
}

# Practice taxonomy — brand colour-coded
PRACTICE_COLOR = {
    "engineering": HEART,       # purple
    "product":      HARMONY,     # magenta
    "data-and-ai":           VISION,      # blue
    "platform":   "#2ba4c4",   # teal
    "sales":                      PURPLE_MID,  # bridge purple
    "pmo":                        ZEAL,        # cyan
    "cto":                        HUSTLE,      # crimson
    "operations":                 HUNGER,      # deep magenta
}
PRACTICE_DEFAULT_COLOR = TEXT_FAINT


def practice_color(name: str | None) -> str:
    return PRACTICE_COLOR.get(name or "", PRACTICE_DEFAULT_COLOR)


# ── Backwards-compat slate aliases (old code paths) ─────────────────────────
SLATE_50, SLATE_100, SLATE_200 = "#F8FAFC", "#F1F5F9", "#E2E8F0"
SLATE_400, SLATE_500, SLATE_700, SLATE_900 = "#94A3B8", "#64748B", "#334155", "#0F172A"
INDIGO_50, INDIGO_500, INDIGO_600, INDIGO_700 = "#EEF2FF", HARMONY, HARMONY, HEART
EMERALD_50, EMERALD_500, EMERALD_700 = "#ECFDF5", SUCCESS, "#047857"
AMBER_50, AMBER_500, AMBER_700 = "#FFFBEB", WARNING, "#B45309"
ROSE_50, ROSE_500, ROSE_700 = "#FFF1F2", ERROR, "#BE123C"


# ── Injected CSS ────────────────────────────────────────────────────────────
CSS = f"""
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800&family=Cascadia+Code:wght@400;600&display=swap" rel="stylesheet">

<style>
:root {{
  --hustle:        {HUSTLE};
  --inspired:      {INSPIRED};
  --hunger:        {HUNGER};
  --harmony:       {HARMONY};
  --heart:         {HEART};
  --vision:        {VISION};
  --zeal:          {ZEAL};
  --purple-mid:    {PURPLE_MID};
  --harmony-lite:  {HARMONY_LITE};
  --harmony-sheer: {HARMONY_SHEER};
  --vision-sheer:  {VISION_SHEER};
  --hustle-lite:   {HUSTLE_LITE};
  --zeal-lite:     {ZEAL_LITE};
  --t-primary:  {TEXT_PRIMARY};
  --t-body:     {TEXT_BODY};
  --t-muted:    {TEXT_MUTED};
  --t-faint:    {TEXT_FAINT};
  --s-surface:  {SURFACE};
  --s-raised:   {SURFACE_RAISED};
  --b-light:    {BORDER_LIGHT};
  --b-medium:   {BORDER_MEDIUM};
  --b-strong:   {BORDER_STRONG};
  --sh-card:    0 4px 24px rgba(88,40,115,0.08);
  --sh-hover:   0 8px 32px rgba(88,40,115,0.14);
  --r-card:  0.75rem;
  --r-pill:  9999px;
  --grad-brand: linear-gradient(90deg, {HUSTLE}, {HARMONY}, {HEART});
  --grad-brand-135: linear-gradient(135deg, {HUSTLE}, {HARMONY});
  --grad-vision: linear-gradient(135deg, {VISION}, {ZEAL});
}}

/* Page background — radial purple + magenta tints over off-white */
html, body, [data-testid="stAppViewContainer"] {{
    background:
        radial-gradient(1200px 600px at 8% -10%, #f4e9ff 0%, transparent 60%),
        radial-gradient(900px 500px at 105% 0%, #ffe3ef 0%, transparent 55%),
        linear-gradient(180deg, #fbf9fd 0%, #f7f4fb 60%, #faf6fc 100%) !important;
    background-attachment: fixed !important;
}}

* {{
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif !important;
    font-feature-settings: "cv11", "ss01", "ss03" !important;
}}

body, .stApp, [data-testid="stAppViewContainer"] * {{
    color: {TEXT_BODY};
}}

/* Container */
.block-container {{
    padding-top: 1.6rem;
    padding-bottom: 4rem;
    max-width: 1440px !important;
}}

/* Headings */
h1 {{
    color: {TEXT_PRIMARY} !important;
    font-weight: 700 !important;
    letter-spacing: -0.025em !important;
    font-size: 2rem !important;
    line-height: 1.15 !important;
    margin: 0 0 0.4rem 0 !important;
    text-wrap: balance;
}}
h2 {{
    color: {TEXT_PRIMARY} !important;
    font-weight: 600 !important;
    letter-spacing: -0.015em !important;
    font-size: 1.25rem !important;
    line-height: 1.3 !important;
    margin-top: 1.4rem !important;
    margin-bottom: 0.7rem !important;
}}
h3 {{
    color: {TEXT_PRIMARY} !important;
    font-weight: 600 !important;
    font-size: 1rem !important;
}}

/* Brand crumb above page titles */
.aeuf-crumb {{
    display: inline-flex; align-items: center; gap: 10px;
    font-size: 0.72rem; font-weight: 600; letter-spacing: 0.14em;
    text-transform: uppercase;
    color: {HARMONY};
    margin-bottom: 8px;
}}
.aeuf-crumb::before {{
    content: ""; width: 28px; height: 2px; background: var(--grad-brand);
    border-radius: 2px;
}}

/* Brand divider bar */
.aeuf-divider {{
    width: 4rem; height: 0.25rem;
    background: var(--grad-brand);
    border-radius: 2px;
    margin: 6px 0 12px 0;
}}

/* Subtitle */
.aeuf-subtle {{
    color: {TEXT_MUTED};
    font-size: 0.95rem;
    line-height: 1.55;
    max-width: 720px;
    margin-bottom: 1.4rem;
}}

/* Metric cards — glass with purple-tinted shadow */
[data-testid="stMetric"] {{
    background: rgba(255,255,255,0.92) !important;
    backdrop-filter: blur(8px);
    -webkit-backdrop-filter: blur(8px);
    border: 1px solid var(--b-light) !important;
    border-radius: var(--r-card) !important;
    padding: 18px 22px !important;
    box-shadow: var(--sh-card) !important;
    transition: box-shadow .2s;
}}
[data-testid="stMetric"]:hover {{ box-shadow: var(--sh-hover) !important; }}
[data-testid="stMetricLabel"] {{
    color: {TEXT_MUTED} !important;
    font-size: 0.7rem !important;
    text-transform: uppercase !important;
    letter-spacing: 0.1em !important;
    font-weight: 600 !important;
}}
[data-testid="stMetricValue"] {{
    color: {TEXT_PRIMARY} !important;
    font-size: 1.85rem !important;
    font-weight: 700 !important;
    letter-spacing: -0.025em !important;
    margin-top: 0.3rem;
    font-variant-numeric: tabular-nums;
}}
[data-testid="stMetricDelta"] {{
    color: {SUCCESS} !important;
    font-size: 0.78rem !important;
}}

/* Brand-gradient hero metric — apply class aeuf-hero-metric to wrap a metric */
.aeuf-hero-metric [data-testid="stMetricValue"] {{
    background: var(--grad-brand);
    background-clip: text;
    -webkit-background-clip: text;
    color: transparent !important;
    -webkit-text-fill-color: transparent;
}}

/* Section dividers */
hr {{
    margin: 1.2rem 0;
    border: none;
    border-top: 1px solid var(--b-light);
}}

/* Badges / pills */
.aeuf-badge {{
    display: inline-flex; align-items: center; gap: 5px;
    padding: 3px 10px;
    border-radius: var(--r-pill);
    font-size: 0.72rem; font-weight: 600;
    margin-right: 0.4rem;
    margin-bottom: 0.2rem;
    white-space: nowrap;
}}
.aeuf-badge-magenta {{ background: var(--harmony-sheer); color: {HARMONY}; }}
.aeuf-badge-vision  {{ background: var(--vision-sheer); color: {VISION}; }}
.aeuf-badge-heart   {{ background: rgba(88,40,115,0.10); color: {HEART}; }}
.aeuf-badge-emerald {{ background: rgba(34,197,94,0.14); color: {SUCCESS}; }}
.aeuf-badge-amber   {{ background: rgba(245,158,11,0.14); color: {WARNING}; }}
.aeuf-badge-rose    {{ background: rgba(239,68,68,0.14); color: {ERROR}; }}
.aeuf-badge-zeal    {{ background: var(--zeal-lite); color: #2ba4c4; }}
.aeuf-badge-slate   {{ background: rgba(138,130,146,0.14); color: {TEXT_MUTED}; }}

/* Diagnostic cards — glass with left-border severity */
.aeuf-diag-card {{
    background: rgba(255,255,255,0.98);
    border: 1px solid var(--b-light);
    border-left: 4px solid {INFO};
    border-radius: var(--r-card);
    padding: 16px 22px;
    margin-bottom: 0.7rem;
    box-shadow: var(--sh-card);
}}
.aeuf-diag-card .title {{ font-weight: 600; color: {TEXT_PRIMARY}; margin-bottom: 0.3rem; font-size: 0.95rem; }}
.aeuf-diag-card .verdict {{ font-size: 0.86rem; color: {TEXT_BODY}; line-height: 1.55; }}
.aeuf-diag-card.warn  {{ border-left-color: {WARNING}; }}
.aeuf-diag-card.alert {{ border-left-color: {ERROR}; }}
.aeuf-diag-card.ok    {{ border-left-color: {SUCCESS}; }}
.aeuf-diag-card.info  {{ border-left-color: {INFO}; }}

/* Scenario cards (forecaster) */
.aeuf-scen-card {{
    background: rgba(255,255,255,0.98);
    border: 1px solid var(--b-medium);
    border-radius: var(--r-card);
    padding: 18px 22px;
    margin-bottom: 0.6rem;
    box-shadow: var(--sh-card);
}}
.aeuf-scen-card.highlight {{
    background: linear-gradient(180deg, var(--harmony-sheer), rgba(255,255,255,0.98) 60%);
    border-color: var(--b-strong);
}}
.aeuf-scen-card .label {{
    color: {TEXT_MUTED};
    font-size: 0.7rem;
    text-transform: uppercase;
    letter-spacing: 0.1em;
    font-weight: 600;
}}
.aeuf-scen-card .value {{
    color: {TEXT_PRIMARY};
    font-size: 2rem;
    font-weight: 700;
    letter-spacing: -0.025em;
    margin-top: 0.3rem;
    line-height: 1.05;
    font-variant-numeric: tabular-nums;
}}
.aeuf-scen-card.highlight .value {{
    background: var(--grad-brand);
    background-clip: text; -webkit-background-clip: text;
    color: transparent; -webkit-text-fill-color: transparent;
}}
.aeuf-scen-card .delta-savings {{
    display: inline-flex; align-items: center; gap: 6px;
    background: rgba(34,197,94,0.14); color: {SUCCESS};
    font-size: 0.78rem; font-weight: 600;
    margin-top: 0.45rem;
    padding: 4px 10px; border-radius: var(--r-pill);
}}
.aeuf-scen-card .delta-warning {{
    display: inline-flex; align-items: center; gap: 6px;
    background: rgba(245,158,11,0.14); color: {WARNING};
    font-size: 0.78rem; font-weight: 600;
    margin-top: 0.45rem;
    padding: 4px 10px; border-radius: var(--r-pill);
}}

/* Streamlit sidebar restyling */
section[data-testid="stSidebar"] {{
    background: rgba(255,255,255,0.78) !important;
    backdrop-filter: saturate(140%) blur(18px);
    -webkit-backdrop-filter: saturate(140%) blur(18px);
    border-right: 1px solid var(--b-light);
}}
section[data-testid="stSidebar"] [data-testid="stWidgetLabel"] p,
section[data-testid="stSidebar"] label {{
    font-size: 0.74rem !important;
    font-weight: 600 !important;
    letter-spacing: 0.06em !important;
    text-transform: uppercase !important;
    color: {TEXT_MUTED} !important;
}}

/* Sidebar nav (page list) — highlight active with a brand-gradient underline */
[data-testid="stSidebarNav"] li a {{
    border-radius: 8px !important;
}}
[data-testid="stSidebarNav"] li a[aria-current="page"] {{
    background: linear-gradient(180deg, var(--harmony-sheer) 0%, transparent 100%) !important;
    color: {TEXT_PRIMARY} !important;
    font-weight: 600 !important;
}}

/* Buttons — primary CTA gets the brand gradient */
.stButton > button[kind="primary"] {{
    background: var(--grad-brand-135) !important;
    color: white !important;
    border: none !important;
    box-shadow: 0 4px 14px rgba(212,14,140,0.32) !important;
    border-radius: 0.5rem !important;
    font-weight: 600 !important;
}}
.stButton > button[kind="primary"]:hover {{
    box-shadow: 0 6px 22px rgba(212,14,140,0.46) !important;
    transform: translateY(-1px);
}}
.stButton > button:not([kind="primary"]) {{
    border-color: var(--b-medium) !important;
    color: {TEXT_PRIMARY} !important;
    background: {SURFACE} !important;
    border-radius: 0.5rem !important;
}}
.stButton > button:not([kind="primary"]):hover {{
    border-color: var(--b-strong) !important;
}}

/* Inputs */
.stTextInput input, .stSelectbox div[data-baseweb="select"] > div,
.stTextArea textarea {{
    border-radius: 0.5rem !important;
    border-color: var(--b-medium) !important;
}}
.stTextInput input:focus,
.stTextArea textarea:focus {{
    border-color: {HARMONY} !important;
    box-shadow: 0 0 0 4px rgba(212,14,140,0.12) !important;
}}

/* Slider thumb + track in brand magenta */
.stSlider [data-baseweb="slider"] [role="slider"] {{
    background: {SURFACE} !important;
    border: 2px solid {HARMONY} !important;
    box-shadow: 0 2px 8px rgba(212,14,140,0.4) !important;
}}
.stSlider [data-baseweb="slider"] [data-testid="stTickBarMin"] ~ div > div {{
    background: {HARMONY} !important;
}}

/* Checkboxes — brand magenta when checked */
.stCheckbox > label > div[role="checkbox"][aria-checked="true"] {{
    background: {HARMONY} !important;
    border-color: {HARMONY} !important;
}}

/* Dataframes — clean rows, brand hover */
[data-testid="stDataFrame"] {{
    border-radius: var(--r-card);
    overflow: hidden;
}}
[data-testid="stDataFrame"] [role="row"]:hover {{
    background: var(--harmony-sheer) !important;
}}

/* Plotly chart background transparent so the page gradient bleeds through */
.js-plotly-plot, .plot-container {{
    background: transparent !important;
}}

/* Hide the default Streamlit header chrome and footer */
header[data-testid="stHeader"] {{
    background: transparent !important;
    height: 0;
}}
footer {{ visibility: hidden; }}

/* Forecaster R-card list — matches the design's R1..R6 stacked cards */
.aeuf-rcard {{
    display: flex; gap: 10px; align-items: flex-start;
    border: 1px solid {BORDER_LIGHT};
    border-radius: 12px;
    padding: 12px 14px;
    margin-bottom: 8px;
    background: {SURFACE};
    transition: border-color .15s, background .15s, box-shadow .15s;
}}
.aeuf-rcard.active {{
    border-color: {HARMONY};
    background: linear-gradient(180deg, {HARMONY_SHEER}, {SURFACE} 60%);
    box-shadow: 0 2px 12px rgba(212,14,140,0.08);
}}
.aeuf-rcard .rcode {{
    flex: 0 0 36px; width: 36px; height: 36px; border-radius: 8px;
    background: {SURFACE_OVER}; color: {TEXT_MUTED};
    display: inline-flex; align-items: center; justify-content: center;
    font-weight: 700; font-size: 0.78rem;
}}
.aeuf-rcard.active .rcode {{
    background: linear-gradient(135deg, {HUSTLE}, {HARMONY}); color: white;
}}
.aeuf-rcard.suggested .rcode {{
    background: rgba(34,197,94,0.16); color: {SUCCESS};
}}
.aeuf-rcard.active.suggested .rcode {{
    background: linear-gradient(135deg, {SUCCESS}, #15803d); color: white;
}}
.aeuf-rcard .body {{ flex: 1; min-width: 0; }}
.aeuf-rcard .nameline {{
    display: flex; align-items: baseline; gap: 6px; flex-wrap: wrap;
    font-weight: 600; color: {TEXT_PRIMARY}; font-size: 0.9rem; line-height: 1.25;
}}
.aeuf-rcard .badge-suggested {{
    display: inline-block; font-size: 0.6rem; font-weight: 700;
    letter-spacing: 0.08em; text-transform: uppercase;
    color: {SUCCESS}; background: rgba(34,197,94,0.16);
    padding: 2px 6px; border-radius: 4px;
}}
.aeuf-rcard .desc {{
    color: {TEXT_MUTED}; font-size: 0.76rem; margin-top: 3px; line-height: 1.45;
}}
.aeuf-rcard .impact {{
    flex: 0 0 auto;
    display: inline-flex; align-items: center; gap: 4px;
    font-size: 0.8rem; font-weight: 700; color: {SUCCESS};
    padding: 4px 10px; border-radius: 8px;
    background: rgba(34,197,94,0.14);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
    align-self: center;
}}
.aeuf-rcard.inactive .impact {{
    color: {TEXT_MUTED}; background: {SURFACE_OVER};
}}

/* Tool mix two-tone bar */
.aeuf-mix-display {{
    display: flex; justify-content: space-between; align-items: baseline;
    margin-bottom: 6px; font-size: 0.86rem;
}}
.aeuf-mix-display .left  {{ color: {VISION};  font-weight: 700; }}
.aeuf-mix-display .right {{ color: {HARMONY}; font-weight: 700; }}
.aeuf-mix-bar {{
    width: 100%; height: 10px; border-radius: 6px;
    background: {VISION}; position: relative; overflow: hidden;
}}
.aeuf-mix-bar .cc {{
    position: absolute; top: 0; right: 0; bottom: 0;
    background: {HARMONY};
    transition: width .25s ease;
}}

/* Suggested R-chips row (single user mode) */
.aeuf-rchip {{
    display: inline-flex; align-items: center; gap: 4px;
    background: rgba(34,197,94,0.16); color: {SUCCESS};
    padding: 3px 9px; border-radius: 9999px;
    font-size: 0.72rem; font-weight: 700; letter-spacing: 0.02em;
    margin-right: 6px;
}}

/* Drop zone (file_uploader) — vendor-ribboned card wrapping */
[data-testid="stFileUploadDropzone"] {{
    background: rgba(255,255,255,0.94) !important;
    backdrop-filter: blur(8px);
    border: 2px dashed var(--b-medium) !important;
    border-radius: var(--r-card) !important;
    padding: 28px !important;
    transition: border-color .15s, background .15s;
}}
[data-testid="stFileUploadDropzone"]:hover {{
    border-color: {HARMONY} !important;
    background: var(--harmony-sheer) !important;
}}

/* Vendor-ribboned card container for the Upload source cards */
.aeuf-vendor-card {{
    position: relative;
    background: rgba(255,255,255,0.96);
    border: 1px solid {BORDER_LIGHT};
    border-radius: var(--r-card);
    padding: 22px 22px 18px;
    box-shadow: var(--sh-card);
    overflow: hidden;
    margin-bottom: 12px;
}}
.aeuf-vendor-card::before {{
    content: ""; position: absolute; top: 0; left: 0; right: 0;
    height: 4px;
}}
.aeuf-vendor-card.copilot::before {{ background: linear-gradient(90deg, {VISION}, {ZEAL}); }}
.aeuf-vendor-card.cc::before     {{ background: linear-gradient(90deg, {HUSTLE}, {HARMONY}); }}
.aeuf-vendor-card .vendor-ico {{
    width: 44px; height: 44px; border-radius: 12px;
    display: inline-flex; align-items: center; justify-content: center;
    color: white; font-weight: 700; font-size: 1.1rem;
    margin-bottom: 12px;
}}
.aeuf-vendor-card.copilot .vendor-ico {{ background: linear-gradient(135deg, {VISION}, {ZEAL}); }}
.aeuf-vendor-card.cc .vendor-ico     {{ background: linear-gradient(135deg, {HUSTLE}, {HARMONY}); }}
.aeuf-vendor-card h3 {{ margin: 0 0 6px 0; color: {TEXT_PRIMARY}; }}
.aeuf-vendor-card .meta {{ color: {TEXT_MUTED}; font-size: 0.82rem; margin-bottom: 14px; line-height: 1.5; }}

/* Phased ingest status (pulsing dot) */
@keyframes aeufPulse {{
    0%   {{ box-shadow: 0 0 0 0 rgba(34,197,94,0.55); }}
    70%  {{ box-shadow: 0 0 0 8px rgba(34,197,94,0); }}
    100% {{ box-shadow: 0 0 0 0 rgba(34,197,94,0); }}
}}
.aeuf-status-dot {{
    display: inline-block; width: 10px; height: 10px;
    border-radius: 50%; background: {SUCCESS};
    margin-right: 8px;
    animation: aeufPulse 1.6s infinite;
}}
</style>
"""


def inject(st):
    """Inject the project CSS + font links into a Streamlit page."""
    st.markdown(CSS, unsafe_allow_html=True)
    apply_user_tweaks(st)


# ── User tweaks: theme / accent / density ───────────────────────────────────
_ACCENT_HEX = {
    "magenta": HARMONY,
    "purple":  PURPLE_MID,
    "blue":    VISION,
}


def _accent_overrides_css(accent_hex: str) -> str:
    """Override the primary accent + brand gradient + slider thumb colour."""
    return f"""
<style>
:root {{
    --harmony: {accent_hex} !important;
}}
.aeuf-crumb {{ color: {accent_hex} !important; }}
.aeuf-rcard.active .rcode {{
    background: linear-gradient(135deg, {accent_hex}, {accent_hex}) !important;
}}
.aeuf-scen-card.highlight .value {{
    background: linear-gradient(90deg, {accent_hex}, {accent_hex}) !important;
    background-clip: text !important;
    -webkit-background-clip: text !important;
    color: transparent !important;
    -webkit-text-fill-color: transparent !important;
}}
.stButton > button[kind="primary"] {{
    background: linear-gradient(135deg, {accent_hex}, {accent_hex}) !important;
    box-shadow: 0 4px 14px {accent_hex}40 !important;
}}
.aeuf-topnav .nav-links a.active::after {{
    background: linear-gradient(90deg, {accent_hex}, {accent_hex}) !important;
}}
.stSlider [data-baseweb="slider"] [role="slider"] {{
    border-color: {accent_hex} !important;
    box-shadow: 0 2px 8px {accent_hex}66 !important;
}}
</style>
"""


# Dark-mode overrides applied on top of the base palette.
_DARK_CSS = """
<style>
:root {
    --t-primary:  #f5eef8 !important;
    --t-body:     #cbc1d2 !important;
    --t-muted:    #9c93a8 !important;
    --t-faint:    #6a6270 !important;
    --s-surface:  #1a1520 !important;
    --s-raised:   #221c2a !important;
    --b-light:    rgba(180,150,220,0.18) !important;
    --b-medium:   rgba(180,150,220,0.28) !important;
    --harmony-sheer: rgba(212,14,140,0.14) !important;
    --vision-sheer:  rgba(89,144,240,0.14) !important;
    --zeal-lite:     rgba(78,199,234,0.18) !important;
    --hustle-lite:   rgba(211,12,85,0.18) !important;
}
html, body, [data-testid="stAppViewContainer"] {
    background:
        radial-gradient(1200px 600px at 8% -10%, rgba(123,63,160,0.20) 0%, transparent 60%),
        radial-gradient(900px 500px at 105% 0%, rgba(212,14,140,0.16) 0%, transparent 55%),
        linear-gradient(180deg, #0e0a14 0%, #15101d 60%, #0e0a14 100%) !important;
    color: #f5eef8 !important;
}
.block-container, .block-container * { color: #cbc1d2; }
h1, h2, h3, h4 { color: #f5eef8 !important; }
[data-testid="stMetric"] {
    background: rgba(30,24,40,0.86) !important;
    border-color: rgba(180,150,220,0.18) !important;
    box-shadow: 0 4px 24px rgba(0,0,0,0.5) !important;
}
[data-testid="stMetricValue"] { color: #f5eef8 !important; }
.aeuf-diag-card, .aeuf-scen-card, .aeuf-vendor-card, .aeuf-rcard {
    background: rgba(30,24,40,0.92) !important;
    border-color: rgba(180,150,220,0.18) !important;
}
.aeuf-rcard.active {
    background: linear-gradient(180deg, rgba(212,14,140,0.18), rgba(30,24,40,0.92) 60%) !important;
}
.aeuf-topnav {
    background: rgba(14,10,20,0.72) !important;
    border-bottom: 1px solid rgba(180,150,220,0.18) !important;
}
.aeuf-topnav .brand, .aeuf-topnav .nav-links a { color: #cbc1d2; }
.aeuf-topnav .nav-links a.active { color: #f5eef8 !important; }
section[data-testid="stSidebar"] {
    background: rgba(14,10,20,0.78) !important;
}
.aeuf-topnav .nav-right .scope-readout {
    background: rgba(30,24,40,0.92) !important;
    border-color: rgba(180,150,220,0.22) !important;
    color: #f5eef8;
}
.tbl tbody tr:hover, [data-testid="stDataFrame"] [role="row"]:hover {
    background: rgba(212,14,140,0.14) !important;
}
</style>
"""


# Compact density: tighter padding everywhere.
_COMPACT_CSS = """
<style>
.block-container { padding-top: 1rem !important; padding-bottom: 2.5rem !important; }
[data-testid="stMetric"] { padding: 12px 16px !important; }
[data-testid="stMetricValue"] { font-size: 1.55rem !important; }
.aeuf-diag-card { padding: 12px 18px !important; }
.aeuf-scen-card { padding: 14px 18px !important; }
.aeuf-scen-card .value { font-size: 1.7rem !important; }
.aeuf-rcard { padding: 10px 12px !important; margin-bottom: 6px !important; }
hr { margin: 0.8rem 0 !important; }
h1 { font-size: 1.6rem !important; }
h2 { font-size: 1.1rem !important; margin-top: 1rem !important; }
</style>
"""


def apply_user_tweaks(st) -> None:
    """Read tweak preferences from session_state and inject the right override CSS."""
    theme_mode = st.session_state.get("theme_mode", "Light")
    accent     = st.session_state.get("accent_mode", "Magenta")
    density    = st.session_state.get("density_mode", "Comfortable")

    # Accent (only inject if non-default)
    accent_key = accent.lower()
    if accent_key in _ACCENT_HEX and accent_key != "magenta":
        st.markdown(_accent_overrides_css(_ACCENT_HEX[accent_key]), unsafe_allow_html=True)

    # Theme
    if theme_mode == "Dark":
        st.markdown(_DARK_CSS, unsafe_allow_html=True)

    # Density
    if density == "Compact":
        st.markdown(_COMPACT_CSS, unsafe_allow_html=True)


def tweaks_panel(st) -> None:
    """Render the Tweaks panel in the sidebar (a compact expander)."""
    with st.sidebar.expander("Tweaks", expanded=False):
        st.radio(
            "Theme",
            options=["Light", "Dark"],
            horizontal=True,
            key="theme_mode",
        )
        st.radio(
            "Accent",
            options=["Magenta", "Purple", "Blue"],
            horizontal=True,
            key="accent_mode",
        )
        st.radio(
            "Density",
            options=["Comfortable", "Compact"],
            horizontal=True,
            key="density_mode",
        )


# ── Replica top nav (matches the design's sticky brand header) ──────────────
_PRISM_SVG = """
<svg class='prism' viewBox='0 0 32 32' aria-hidden='true' style='width:26px;height:26px;'>
  <defs>
    <linearGradient id='aeuf-prism-grad' x1='0' y1='0' x2='1' y2='1'>
      <stop offset='0%' stop-color='#d30c55'/>
      <stop offset='60%' stop-color='#d40e8c'/>
      <stop offset='100%' stop-color='#582873'/>
    </linearGradient>
  </defs>
  <polygon points='16,3 29,12 24,28 8,28 3,12' fill='url(#aeuf-prism-grad)' fill-opacity='0.88'/>
  <polygon points='16,3 24,28 16,18' fill='#582873' fill-opacity='0.62'/>
  <polygon points='3,12 16,18 8,28' fill='#5990f0' fill-opacity='0.66'/>
  <polygon points='29,12 16,18 24,28' fill='#ed1944' fill-opacity='0.42'/>
</svg>
"""

NAV_HEIGHT_PX = 64
NAV_CSS = f"""
<style>
/* Hide Streamlit's auto-generated sidebar nav (we provide a top nav instead) */
[data-testid="stSidebarNav"] {{ display: none !important; }}

/* Push main content down so it doesn't collide with our fixed top nav */
[data-testid="stAppViewContainer"] > section.main,
[data-testid="stAppViewContainer"] > .main {{
    padding-top: {NAV_HEIGHT_PX + 16}px !important;
}}

/* Replica top nav — sticky brand header.
   Streamlit's sidebar (~244-256px wide) is fixed-positioned at z-index higher
   than user content, so we leave a left gutter so the brand+links aren't hidden. */
.aeuf-topnav {{
    position: fixed;
    top: 0; left: 0; right: 0;
    height: {NAV_HEIGHT_PX}px;
    z-index: 999990;
    background: rgba(255,255,255,0.86);
    backdrop-filter: saturate(140%) blur(18px);
    -webkit-backdrop-filter: saturate(140%) blur(18px);
    border-bottom: 1px solid {BORDER_LIGHT};
    display: flex; align-items: center;
    padding: 0 32px 0 280px;
    gap: 28px;
    font-family: 'Inter', sans-serif;
}}
/* When the user collapses the sidebar, drop the gutter so the nav is fully visible. */
[data-testid="stSidebar"][aria-expanded="false"] ~ .aeuf-topnav,
[data-testid="collapsedControl"] + .aeuf-topnav {{
    padding-left: 80px;
}}
.aeuf-topnav .brand {{
    display: flex; align-items: center; gap: 10px;
    font-weight: 700; color: {TEXT_PRIMARY};
    letter-spacing: -0.01em;
    font-size: 0.95rem;
}}
.aeuf-topnav .brand small {{
    display: block; font-size: 0.62rem; font-weight: 500;
    color: {TEXT_MUTED}; letter-spacing: 0.1em; text-transform: uppercase;
    margin-top: 1px;
}}
.aeuf-topnav .nav-links {{
    display: flex; gap: 2px; flex: 1;
}}
.aeuf-topnav .nav-links a {{
    position: relative;
    padding: 8px 14px;
    font-size: 0.86rem; font-weight: 500;
    color: {TEXT_MUTED};
    border-radius: 8px;
    text-decoration: none;
    transition: color .15s, background .15s;
}}
.aeuf-topnav .nav-links a:hover {{
    color: {TEXT_PRIMARY};
    background: {HARMONY_SHEER};
}}
.aeuf-topnav .nav-links a.active {{
    color: {TEXT_PRIMARY}; font-weight: 600;
    background: linear-gradient(180deg, {HARMONY_SHEER} 0%, transparent 100%);
}}
.aeuf-topnav .nav-links a.active::after {{
    content: ""; position: absolute; left: 14px; right: 14px; bottom: 2px;
    height: 2px; border-radius: 2px;
    background: linear-gradient(90deg, {HUSTLE}, {HARMONY}, {HEART});
}}
.aeuf-topnav .nav-right {{
    display: flex; align-items: center; gap: 10px;
    color: {TEXT_MUTED}; font-size: 0.82rem;
}}
.aeuf-topnav .nav-right .scope-readout {{
    display: inline-flex; align-items: center; gap: 8px;
    padding: 7px 12px;
    background: {SURFACE};
    border: 1px solid {BORDER_MEDIUM};
    border-radius: 9999px;
    font-size: 0.82rem; color: {TEXT_PRIMARY};
    font-weight: 500;
}}
.aeuf-topnav .nav-right .scope-readout .dot {{
    width: 8px; height: 8px; border-radius: 50%;
    background: linear-gradient(135deg, {HUSTLE}, {HARMONY});
}}
</style>
"""

_NAV_PAGES = (
    ("enterprise",     "Overview",       "/"),
    ("users",          "Users",          "/Users"),
    ("business_units", "Business Units", "/Business_Units"),
    ("forecaster",     "Forecaster",     "/Forecaster"),
    ("upload",         "Upload",         "/Upload"),
)


def render_topnav(st, active: str, scope_label: str | None = None) -> None:
    """Inject the replica top navigation matching the Claude Design handoff.

    Call this once per page, AFTER `inject(st)`.
    """
    st.markdown(NAV_CSS, unsafe_allow_html=True)
    links = "".join(
        f"<a href='{href}' class='{'active' if key == active else ''}'>{label}</a>"
        for key, label, href in _NAV_PAGES
    )
    scope_html = ""
    if scope_label:
        scope_html = (
            f"<span class='scope-readout'><span class='dot'></span>"
            f"Scope: <b style='margin-left:2px;'>{scope_label}</b></span>"
        )
    nav = (
        "<header class='aeuf-topnav'>"
        f"<div class='brand'>{_PRISM_SVG}<div>AEUF<small>Cost Forecaster</small></div></div>"
        f"<nav class='nav-links'>{links}</nav>"
        f"<div class='nav-right'>{scope_html}</div>"
        "</header>"
    )
    st.markdown(nav, unsafe_allow_html=True)


# ── New helpers for page header pattern ─────────────────────────────────────
def crumb(text: str) -> str:
    """Return HTML for a brand-magenta uppercase crumb above a page title."""
    return f"<div class='aeuf-crumb'>{text}</div>"


def divider() -> str:
    """Return HTML for the brand-gradient 4rem divider bar."""
    return "<div class='aeuf-divider'></div>"

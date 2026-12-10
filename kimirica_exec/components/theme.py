"""
Visual system: tokens, global CSS, header and section headings.

Dark mode: Streamlit detects the viewer's OS/browser colour-scheme preference itself (confirmed via
st.context.theme -- no .streamlit/config.toml entry needed, and no in-app toggle since our own CSS
hides Streamlit's menu). _apply_theme() reads that once per rerun and reassigns the module-level
colour names (INK, MUTED, ACCENT, ...) to the light or dark palette. Every other module reads these
as plain attribute lookups (T.INK, T.POS, ...) at the point it builds CSS or a Plotly figure -- never
cached at import time -- so they automatically pick up whichever palette this rerun resolved to,
including the charts, which bake in real hex colours and can't be themed via CSS alone.
"""
from __future__ import annotations

import html
from pathlib import Path

import streamlit as st

FONT = "'IBM Plex Sans', -apple-system, 'Segoe UI', Roboto, sans-serif"

_LIGHT = dict(
    INK="#17231F", MUTED="#5E6B67", FAINT="#8A9591", LINE="#E2E7E5", GRID="#EEF1F0",
    PAGE="#F4F6F5", SURFACE="#FFFFFF", ACCENT="#1F4D46", ACCENT_SOFT="#DCE8E5", STRIPE="#C7DAD5",
    POS="#1D7A4C", NEG="#B3402E", WARN="#A76A0E", INPUT_BG="#FAFBFB", INPUT_BG_FILTERS="#F4F7F6",
    SHADOW="rgba(23,35,31,.05)", GHOST_STRONG="#D5DDDA", GHOST_FAINT="#E6EBE9",
)
_DARK = dict(
    INK="#EDF1EF", MUTED="#9BA8A3", FAINT="#6E7A75", LINE="#2B322D", GRID="#1F2521",
    PAGE="#0E1117", SURFACE="#171B21", ACCENT="#4FB89C", ACCENT_SOFT="#1D3733", STRIPE="#284A44",
    POS="#3FCB86", NEG="#F0796A", WARN="#E3AE55", INPUT_BG="#1B2126", INPUT_BG_FILTERS="#1B2126",
    SHADOW="rgba(0,0,0,.25)", GHOST_STRONG="#3A453E", GHOST_FAINT="#3B4842",
)

# Populated by _apply_theme() before anything else reads them; light values are the fallback if
# that hasn't run yet for some reason (e.g. a module imported outside a page run).
IS_DARK = False
globals().update(_LIGHT)


def _apply_theme() -> None:
    global IS_DARK
    try:
        IS_DARK = st.context.theme.get("type") == "dark"
    except Exception:
        IS_DARK = False
    globals().update(_DARK if IS_DARK else _LIGHT)


def _build_css() -> str:
    return f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600&display=swap');

html, body, .stApp, .stApp p, .stApp li, .stApp div, .stApp label, .stApp input, .stApp button,
.stApp h1, .stApp h2, .stApp h3, .stApp span:not([data-testid="stIconMaterial"]) {{ font-family: {FONT}; }}
.stApp {{ background: {PAGE}; color: {INK}; }}
/* Small top padding: Streamlit's own header bar above this (transparent, not removed -- it holds
   the sidebar-expand control, confirmed live that control still works even with 0 visible size) adds
   another ~60px on top of whatever this sets, so keeping this small is what keeps the gap above the
   logo from looking oversized (owner, Oct 2026). */
.block-container {{ padding: 0.6rem 2.6rem 4rem; max-width: 1560px; }}
/* Smaller laptops: give the tables the width instead of the page margins, so the channel table with
   Full values on still fits without scrolling sideways at 1280px. */
@media (max-width: 1440px) {{ .block-container {{ padding-left: 1.5rem; padding-right: 1.5rem; }} }}
[data-testid="stToolbar"], [data-testid="stDecoration"], .stAppDeployButton, footer {{ display: none !important; }}
header[data-testid="stHeader"] {{ background: transparent; }}
/* Streamlit's top bar is invisible here (toolbar hidden) but still sat over the top ~60px of the page
   and swallowed clicks: once the page was scrolled a little, taps on the filters underneath it did
   nothing. Let clicks through, except on any button it still holds (e.g. the sidebar toggle). */
header[data-testid="stHeader"] {{ pointer-events: none; }}
header[data-testid="stHeader"] button, header[data-testid="stHeader"] a {{ pointer-events: auto; }}
/* While a rerun is in progress Streamlit tags every element from the previous run data-stale="true"
   and fades it out. A Refresh reloads BigQuery for several seconds, so the whole page sat washed out
   that long. Keep it crisp instead; the new numbers swap in place when the run finishes. */
[data-stale="true"] {{ opacity: 1 !important; transition: none !important; }}
/* Loading sign (owner, Nov 2026: after picking a filter there was no way to tell whether the page had
   caught up). While the script runs, Streamlit marks the app data-test-script-state="running": a thin
   moving bar across the top and an "Updating…" pill, both gone the moment the new numbers are in.
   They appear only after 0.3 s, so quick reruns don't flash. */
@keyframes k-show {{ to {{ opacity: 1; }} }}
@keyframes k-slide {{ 0% {{ left: -35%; }} 100% {{ left: 100%; }} }}
@keyframes k-spin {{ to {{ transform: rotate(360deg); }} }}
.k-loading {{ display: none; }}
[data-testid="stApp"][data-test-script-state="running"] .k-loading {{
  display: block; opacity: 0; animation: k-show 0.15s ease 0.3s forwards; }}
.k-loading-bar {{ position: fixed; top: 0; left: 0; right: 0; height: 3px; z-index: 1000000;
  overflow: hidden; background: {LINE}; }}
.k-loading-bar::after {{ content: ""; position: absolute; top: 0; bottom: 0; width: 35%; background: {ACCENT};
  animation: k-slide 1.1s ease-in-out infinite; }}
.k-loading-pill {{ position: fixed; top: 12px; left: 50%; transform: translateX(-50%); z-index: 1000000;
  display: flex; align-items: center; gap: 8px; padding: 7px 14px 7px 12px; border-radius: 999px;
  background: {SURFACE}; color: {INK}; border: 1px solid {LINE}; font-size: 13px; font-weight: 600;
  box-shadow: 0 4px 16px rgba(0, 0, 0, 0.12); font-family: {FONT}; }}
.k-loading-pill i {{ width: 13px; height: 13px; border-radius: 50%; border: 2px solid {LINE};
  border-top-color: {ACCENT}; animation: k-spin 0.7s linear infinite; }}
[data-testid="stMainBlockContainer"] > div > [data-testid="stVerticalBlock"] {{ gap: 1.25rem; }}

/* widgets */
.stApp label p {{ font-size: 12px; color: {MUTED}; font-weight: 500; }}
[data-baseweb="select"] > div, [data-baseweb="input"] {{ border-radius: 8px; border: 1px solid {LINE} !important; background: {INPUT_BG}; color: {INK}; }}
[data-baseweb="input"] > div {{ background: transparent; }}
.st-key-filters div[data-baseweb="select"] > div, .st-key-filters div[data-baseweb="input"] {{ background-color: {INPUT_BG_FILTERS} !important; }}
.stButton button {{ border-radius: 8px; border: 1px solid {LINE}; background: {SURFACE}; color: {INK}; font-weight: 500; }}
.stButton button:hover {{ border-color: {ACCENT}; color: {ACCENT}; }}
.stButton button:focus-visible {{ outline: 2px solid {ACCENT}; outline-offset: 2px; }}

/* panels: containers keyed "panel_*" */
[class*="st-key-panel"] {{
  background: {SURFACE}; border: 1px solid {LINE}; border-radius: 14px; padding: 22px 24px 18px;
  box-shadow: 0 1px 2px {SHADOW};
}}
[class*="st-key-panel"] [data-testid="stVerticalBlock"] {{ gap: 0.75rem; }}
.st-key-filters {{ background: {SURFACE}; border: 1px solid {LINE}; border-radius: 14px; padding: 12px 18px 14px; margin-bottom: 8px; }}
/* One heading style for every filter, and segmented controls as tall as the dropdowns so all the
   headings sit on one line (the shorter controls left "Date" / "Compare with" 8px lower). */
.st-key-filters [data-testid="stWidgetLabel"] p {{ font-size: 12.5px; font-weight: 600; color: {INK}; }}
.st-key-filters [data-testid="stButtonGroup"] button {{ min-height: 40px; white-space: nowrap; }}
/* On narrower laptops the five filters don't fit one row: the button groups ran past their columns
   and got cut off under the next filter. Each column now keeps the width its content needs, and the
   row wraps onto a second line instead of squeezing. */
.st-key-filters [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap; row-gap: 12px; }}
.st-key-filters [data-testid="stColumn"]:has([data-testid="stButtonGroup"]) {{ min-width: max-content !important; }}
.st-key-filters [data-testid="stColumn"]:has([data-testid="stDateInput"]) {{ min-width: 250px !important; max-width: 380px; }}
.st-key-filters [data-testid="stColumn"]:has([data-testid="stSelectbox"]) {{ min-width: 190px !important; }}
.st-key-filters [data-testid="stColumn"]:has([data-testid="stMultiSelect"]) {{ min-width: 290px !important; }}
.st-key-filters [data-testid="stColumn"] [data-testid="stColumn"]:has([data-testid="stMultiSelect"]) {{ min-width: 0 !important; }}
.st-key-filters [data-testid="stColumn"] [data-testid="stHorizontalBlock"] {{ flex-wrap: nowrap; }}

/* header: logo + "Executive Business Performance" subheading, centred. */
.k-head {{ text-align: center; padding: 6px 0 2px; margin-bottom: 8px; }}
.k-logo {{ color: {INK}; line-height: 0; }}
.k-logo svg {{ height: clamp(28px, 2.8vw, 38px); width: auto; }}
.k-sub {{ font-size: 12.5px; color: {MUTED}; letter-spacing: 0.06em; text-transform: uppercase;
  margin-top: 7px; }}

/* section headings */
.k-sec {{ margin: 0; }}
.k-sec h3 {{ font-size: 17px; font-weight: 600; color: {INK}; margin: 0; padding: 0; letter-spacing: -0.01em; }}
.k-sec p {{ font-size: 12.5px; color: {MUTED}; margin: 3px 0 0; }}

/* KPI cards: one grid, every card the same size. Nine cards (with ROAS) divide evenly into 3x3. */
.kpi-grid {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-bottom: 4px; }}
@media (max-width: 1100px) {{ .kpi-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }} }}
.kpi-lead {{ box-shadow: inset 3px 0 0 {ACCENT}; }}
.kpi {{ background: {SURFACE}; border: 1px solid {LINE}; border-radius: 14px; padding: 16px clamp(12px, 1.2vw, 18px) 14px; min-width: 0; position: relative; }}
/* Exact figures on hover: a small popup above the card that fades in and is gone when the cursor leaves. */
.kpi-tip {{ position: absolute; left: 50%; bottom: calc(100% + 8px); transform: translate(-50%, 4px); z-index: 20;
  background: {INK}; color: {SURFACE}; border-radius: 8px; padding: 7px 12px; white-space: nowrap; text-align: center;
  box-shadow: 0 6px 18px rgba(0,0,0,.18); opacity: 0; visibility: hidden; pointer-events: none;
  transition: opacity .12s ease, transform .12s ease, visibility 0s linear .12s; }}
.kpi-tip::after {{ content: ""; position: absolute; top: 100%; left: 50%; margin-left: -5px;
  border: 5px solid transparent; border-top-color: {INK}; }}
.kpi:hover .kpi-tip {{ opacity: 1; visibility: visible; transform: translate(-50%, 0);
  transition: opacity .12s ease, transform .12s ease, visibility 0s; }}
.kpi-tip-v {{ font-size: 15px; font-weight: 600; font-variant-numeric: tabular-nums; }}
.kpi-tip-s {{ font-size: 11.5px; opacity: .75; margin-top: 1px; font-variant-numeric: tabular-nums; }}
.kpi-label {{ font-size: 13px; font-weight: 500; color: {MUTED}; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.kpi-label sup {{ font-size: 12px; color: {WARN}; margin-left: 1px; vertical-align: baseline; position: relative; top: -0.35em; line-height: 0; }}
.kpi-value {{ font-size: clamp(22px, 2vw, 31px); font-weight: 600; letter-spacing: -0.025em; color: {INK};
  line-height: 1.1; margin: 10px 0 10px; font-variant-numeric: tabular-nums; white-space: nowrap; }}
.kpi-delta {{ font-size: 13px; font-weight: 600; font-variant-numeric: tabular-nums; }}
.kpi-delta span {{ font-weight: 400; color: {MUTED}; margin-left: 2px; }}
.kpi-sub {{ font-size: 12px; color: {FAINT}; margin-top: 4px; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; font-variant-numeric: tabular-nums; }}
.kpi-value.up {{ color: {POS}; }} .kpi-value.down {{ color: {NEG}; }}
.up {{ color: {POS}; }} .down {{ color: {NEG}; }} .flat {{ color: {MUTED}; }}
.kpi-feature {{ background: {ACCENT}; border-color: {ACCENT}; }}
.kpi-feature .kpi-label, .kpi-feature .kpi-delta span, .kpi-feature .kpi-sub {{ color: rgba(255,255,255,.72); }}
.kpi-feature .kpi-value {{ color: #FFFFFF; }}
.kpi-feature .up {{ color: #A6E3BE; }} .kpi-feature .down {{ color: #FFB9AA; }} .kpi-feature .flat {{ color: #FFFFFF; }}
.stApp .k-foot {{ font-size: 12px; line-height: 1.55; color: {MUTED}; margin: 0 0 14px 2px; }}
.k-foot b {{ color: {WARN}; font-weight: 600; }}

/* pacing: month and year */
.pace-wrap {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin: 6px 0 4px; }}
@media (max-width: 1000px) {{ .pace-wrap {{ grid-template-columns: minmax(0, 1fr); }} }}
.pace {{ background: {SURFACE}; border: 1px solid {LINE}; border-radius: 14px; padding: 18px 22px 16px; }}
.pace-top {{ display: flex; justify-content: space-between; align-items: baseline; gap: 12px; }}
.pace-title {{ font-size: 16px; font-weight: 600; color: {INK}; letter-spacing: -0.01em; }}
.pace-meta {{ font-size: 12px; color: {MUTED}; }}
.pace-bar {{ position: relative; height: 24px; background: {GRID}; border-radius: 6px; margin: 34px 0 14px; }}
.pace-mark {{ position: absolute; top: -4px; bottom: 0; width: 2px; margin-left: -1px; background: {INK}; z-index: 2; }}
.pace-mark-label {{ position: absolute; top: -21px; font-size: 11.5px; color: {INK}; white-space: nowrap;
  font-variant-numeric: tabular-nums; }}
.pace-fill {{ position: absolute; left: 0; top: 0; bottom: 0; background: {ACCENT}; border-radius: 6px;
  display: flex; align-items: center; justify-content: flex-end; overflow: hidden; }}
.pace-fill span {{ font-size: 11.5px; font-weight: 600; color: #FFFFFF; padding-right: 8px; white-space: nowrap;
  font-variant-numeric: tabular-nums; }}
.pace-proj {{ position: absolute; left: 0; top: 0; bottom: 0; border-radius: 6px; background: repeating-linear-gradient(
  -45deg, {ACCENT_SOFT}, {ACCENT_SOFT} 4px, {STRIPE} 4px, {STRIPE} 8px); }}
.pace-proj-label {{ position: absolute; top: 28px; transform: translateX(-100%); font-size: 11.5px;
  color: {MUTED}; white-space: nowrap; font-variant-numeric: tabular-nums; }}
.pace-stats {{ display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px; margin-top: 26px; }}
.pace-stat .l {{ font-size: 11.5px; color: {MUTED}; }}
.pace-stat .v {{ font-size: 17px; font-weight: 600; color: {INK}; font-variant-numeric: tabular-nums;
  letter-spacing: -0.01em; margin-top: 2px; }}

/* insights */
.ins {{ list-style: none; margin: 0; padding: 0; }}
.ins li {{ font-size: 14px; line-height: 1.6; color: {INK}; padding: 10px 0 10px 18px; border-bottom: 1px solid {GRID}; position: relative; }}
.ins li:last-child {{ border-bottom: 0; padding-bottom: 2px; }}
.ins li::before {{ content: ""; position: absolute; left: 0; top: 19px; width: 6px; height: 6px; border-radius: 50%; background: {ACCENT}; }}
.ins li b {{ font-weight: 600; }}
.watch li::before {{ background: {WARN}; }}
.watch li.high::before {{ background: {NEG}; }}
.empty {{ font-size: 13px; color: {MUTED}; padding: 8px 0; }}

/* tables */
[data-testid="stDataFrame"] {{ border: 1px solid {LINE}; border-radius: 10px; overflow: hidden; }}
/* Column edges can't be dragged (see _FREEZE_JS); keep the resize cursor from suggesting otherwise. */
[class*="st-key-tbl_"][class*="_wrap"] .dvn-scroller[style*="col-resize"],
[class*="st-key-cat_"][class*="_wrap"] .dvn-scroller[style*="col-resize"] {{ cursor: pointer !important; }}
.st-key-k_colfreeze, .st-key-k_authcookie {{ display: none; }}
/* The Total row is a second st.dataframe stacked right under the sortable one, using the exact
   same column_config -- see the long comment in components/tables.py for why (short version:
   st.dataframe's column-sort can't exclude a single row, and its canvas-rendered grid has no
   externally-readable column widths to match with anything else, so identical rendering is the
   only way to guarantee the two line up). The wrapper's own gap (Python gap= param) gets
   overridden by the broader `[class*="st-key-panel"] [data-testid="stVerticalBlock"]` rule above,
   since that's a descendant selector reaching into every nested container inside any panel_*
   section, including this one -- so it's pinned here too, as a single compound selector (class +
   data-testid on the SAME element, no space) with !important so it wins regardless of which rule
   loaded last. */
[data-testid="stVerticalBlock"][class*="st-key-tbl_"],
[data-testid="stVerticalBlock"][class*="st-key-cat_"] {{ gap: 0 !important; }}
/* The two grids read as one table: the main grid's bottom corners are squared off and the Total
   grid sits flush against it, so every column line runs straight through instead of breaking at
   a rounded edge and a gap. Radius only -- the border itself is untouched (see below). */
[class*="st-key-tbl_"][class*="_wrap"] [data-testid="stElementContainer"]:first-of-type [data-testid="stDataFrame"],
[class*="st-key-cat_"][class*="_wrap"] [data-testid="stElementContainer"]:first-of-type [data-testid="stDataFrame"],
[class*="st-key-tbl_"][class*="_wrap"] [data-testid="stElementContainer"]:first-of-type [data-testid="stDataFrameResizable"],
[class*="st-key-cat_"][class*="_wrap"] [data-testid="stElementContainer"]:first-of-type [data-testid="stDataFrameResizable"],
[class*="st-key-tbl_"][class*="_wrap"] [data-testid="stElementContainer"]:first-of-type .stDataFrameGlideDataEditor,
[class*="st-key-cat_"][class*="_wrap"] [data-testid="stElementContainer"]:first-of-type .stDataFrameGlideDataEditor {{
  border-bottom-left-radius: 0 !important; border-bottom-right-radius: 0 !important;
}}

/* The Total row's own header is redundant -- the table above it already labels every column --
   and having two header rows is what made it read as a second, disconnected table. Streamlit's
   dataframe grid draws its header on its own overlay <canvas> with no data-testid, separate from
   the body canvas (data-testid="data-grid-canvas"); confirmed by toggling each canvas's visibility
   on the live page and watching which one the header text disappeared from. Hiding that overlay
   removes only the header text; the blank band it leaves is cut off with clip-path and the grid is
   pulled up by the same 36px (the header canvas's own height, fixed regardless of ROW_HEIGHT --
   remeasure if a Streamlit upgrade changes the grid). The pull-up is a negative top margin on the
   element container itself, not on the grid inside it: the container's height is then the grid's
   own and its bottom is the grid's visible bottom on every Streamlit version. (Before, the grid had
   margin-top -37px and the container margin-bottom -37px; Streamlit 1.68 started shrinking the
   container with the grid's negative margin, so the 37px was taken twice and both tables ran 18px
   past the bottom of their panels.) The container overlaps the main grid's last 37px, so it takes
   no pointer events itself -- the clipped grid inside it gets them back only where it's visible.

   No overflow: hidden anywhere above the grid: an earlier version cropped with a 30px-tall
   overflow-hidden wrapper (whose height Streamlit's own styles overrode anyway), and any
   overflow-hidden ancestor made the grid draw its column lines 1px left of the main table's --
   measured at 100/125/150% display scaling. clip-path hides the same pixels without that. */
[class*="st-key-tbl_"][class*="_wrap"] [data-testid="stElementContainer"]:last-of-type,
[class*="st-key-cat_"][class*="_wrap"] [data-testid="stElementContainer"]:last-of-type {{
  margin-top: -37px !important; pointer-events: none;
}}
/* The inner stDataFrame keeps its own default border/radius (the generic rule above) completely
   untouched -- adding or removing a border here shifts how many pixels the grid renders itself at
   (confirmed by measuring it: giving this element its own border made it 2px NARROWER than the main
   table, because the grid sizes its own canvas off this element's box, border included). Only the
   position moves, so the width/border math stays byte-for-byte identical to the main table -- the
   bottom of its already-rounded box is what ends up on screen once the top is clipped away above. */
[class*="st-key-tbl_"][class*="_wrap"] [data-testid="stElementContainer"]:last-of-type [data-testid="stDataFrame"],
[class*="st-key-cat_"][class*="_wrap"] [data-testid="stElementContainer"]:last-of-type [data-testid="stDataFrame"] {{
  clip-path: inset(37px 0 0 0); pointer-events: auto;
  border-top-left-radius: 0; border-top-right-radius: 0;
}}
[class*="st-key-tbl_"][class*="_wrap"] [data-testid="stElementContainer"]:last-of-type canvas:not([data-testid="data-grid-canvas"]),
[class*="st-key-cat_"][class*="_wrap"] [data-testid="stElementContainer"]:last-of-type canvas:not([data-testid="data-grid-canvas"]) {{
  visibility: hidden !important;
}}
[class*="st-key-tbl_"][class*="_wrap"] [data-testid="stElementContainer"]:last-of-type [data-testid="stElementToolbar"],
[class*="st-key-cat_"][class*="_wrap"] [data-testid="stElementContainer"]:last-of-type [data-testid="stElementToolbar"] {{
  display: none !important;
}}
.stApp .note {{ font-size: 11.5px; color: {FAINT}; margin: 0; }}
</style>
"""


# Column lines are frozen: a header-edge drag resized (or a header drag reordered) only the table
# above, never its separate Total grid, so their lines fell out of line. st.dataframe has no switch
# for either, so once a press lands in a table's header row, pointer movement is swallowed until
# release. Resizing and reordering both need movement; a plain click doesn't, so sorting still works.
_FREEZE_JS = """
<script>
(() => {
  if (window.__kColFreeze) return;
  window.__kColFreeze = true;
  const SEL = '[class*="st-key-tbl_"][class*="_wrap"] [data-testid="stDataFrame"],' +
              '[class*="st-key-cat_"][class*="_wrap"] [data-testid="stDataFrame"]';
  const HEADER_PX = 36;
  let armed = false;
  const down = (e) => {
    const df = e.target instanceof Element ? e.target.closest(SEL) : null;
    armed = !!df && (e.clientY - df.getBoundingClientRect().top) <= HEADER_PX;
  };
  const move = (e) => {
    // Only while a button is actually held: if the release was missed (it happened outside the
    // window, or a touch was cancelled) this resets instead of swallowing every move on the page.
    if (armed && e.type !== "touchmove" && !e.buttons) { armed = false; return; }
    if (armed) { e.stopImmediatePropagation(); e.preventDefault(); }
  };
  const up = () => { armed = false; };
  for (const t of ["pointerdown", "mousedown", "touchstart"]) window.addEventListener(t, down, true);
  for (const t of ["pointermove", "mousemove", "touchmove", "dragstart"]) window.addEventListener(t, move, {capture: true, passive: false});
  for (const t of ["pointerup", "mouseup", "touchend", "pointercancel", "touchcancel"]) window.addEventListener(t, up, true);
  window.addEventListener("blur", up);
  // The header's column menu can also change widths: drop its Autosize / Pin / Hide items, keep sorting.
  const BLOCKED = /(^|\\n)(Autosize|Pin column|Unpin column|Hide column)$/;
  new MutationObserver(() => {
    for (const item of document.querySelectorAll('[data-testid="stDataFrameColumnMenu"] [role="menuitem"]'))
      if (BLOCKED.test(item.innerText.trim())) item.style.display = "none";
  }).observe(document.body, {childList: true, subtree: true});
})();
</script>
"""


def inject_css() -> None:
    _apply_theme()
    # The loading sign rides along with the CSS: fixed-position, so it takes no room on the page.
    st.markdown(_build_css() + '<div class="k-loading"><div class="k-loading-bar"></div>'
                '<div class="k-loading-pill"><i></i>Updating…</div></div>', unsafe_allow_html=True)
    with st.container(key="k_colfreeze"):
        st.html(_FREEZE_JS, unsafe_allow_javascript=True)


def esc(text) -> str:
    return html.escape(str(text))


_LOGO_PATH = Path(__file__).resolve().parent.parent / "assets" / "kimirica_logo.svg"


@st.cache_resource(show_spinner=False)
def _logo_svg() -> str:
    try:
        return _LOGO_PATH.read_text(encoding="utf-8")
    except OSError:
        return '<span style="font-size:28px;letter-spacing:.2em;font-weight:500">KIMIRICA</span>'


def header() -> None:
    st.markdown(
        f'<div class="k-head"><div class="k-logo">{_logo_svg()}</div>'
        f'<div class="k-sub">Executive Business Performance</div></div>',
        unsafe_allow_html=True,
    )


def section(title: str, subtitle: str | None = None) -> None:
    sub = f"<p>{esc(subtitle)}</p>" if subtitle else ""
    st.markdown(f'<div class="k-sec"><h3>{esc(title)}</h3>{sub}</div>', unsafe_allow_html=True)


def note(text: str) -> None:
    st.markdown(f'<div class="note">{esc(text)}</div>', unsafe_allow_html=True)

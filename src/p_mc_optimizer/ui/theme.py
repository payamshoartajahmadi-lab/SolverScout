"""Shared palette for Streamlit widgets and SolverScout's layout."""
from __future__ import annotations

NAVY = "#181A2F"
SIDEBAR = "#242E49"
ACCENT = "#FDA481"
LIGHT_CANVAS = "#F4F6F9"
LIGHT_OUTLINE = "#D6DDE8"
DARK_OUTLINE = "#37415C"
DARK_TEXT = "#F7F5FC"

SURFACE = f"light-dark(#fff, {SIDEBAR})"
OUTLINE = f"light-dark({LIGHT_OUTLINE}, {DARK_OUTLINE})"
TEXT = f"light-dark({NAVY}, {DARK_TEXT})"
MUTED = "light-dark(#4a5770, #bbc4d9)"
FOCUS = f"light-dark(#9b4428, {ACCENT})"

_THEME = {
    "base": "light",
    "primaryColor": ACCENT,
    "backgroundColor": LIGHT_CANVAS,
    "secondaryBackgroundColor": "#FFFFFF",
    "textColor": NAVY,
    "borderColor": LIGHT_OUTLINE,
    "linkColor": "#8D3A24",
    "codeBackgroundColor": "#EAEFF6",
    "sidebar.backgroundColor": SIDEBAR,
    "sidebar.secondaryBackgroundColor": DARK_OUTLINE,
    "sidebar.textColor": DARK_TEXT,
    "sidebar.borderColor": DARK_OUTLINE,
    "sidebar.linkColor": ACCENT,
    "baseRadius": "0.625rem",
    "showWidgetBorder": "true",
}

def streamlit_theme_args():
    from streamlit.config import get_option

    palette = dict(_THEME)
    if get_option("theme.base") == "dark":
        palette.update(base="dark", backgroundColor=NAVY, secondaryBackgroundColor=SIDEBAR,
                       textColor=DARK_TEXT, borderColor=DARK_OUTLINE, linkColor=ACCENT,
                       codeBackgroundColor=SIDEBAR)
    return tuple(f"--theme.{key}={value}" for key, value in palette.items())

UI_CSS = f"""
<style>
@font-face {{
    font-family: Vazirmatn;
    src: url("/app/static/Vazirmatn.woff2") format("woff2");
    font-weight: 100 900;
    font-display: swap;
}}
:is([data-testid="stMainBlockContainer"], [data-testid="stSidebar"], [data-testid="stPopoverBody"],
    [role="listbox"]) :is(p, h1, h2, h3, h4, li, label, button, input, textarea, [role="option"]) {{
    font-family: Vazirmatn, Tahoma, Arial, sans-serif;
}}
[data-testid="stMainBlockContainer"], [data-testid="stSidebar"] {{
    direction: rtl;
    text-align: start;
}}
[data-testid="stMain"] {{
    order: 1;
    min-width: 0;
    background: light-dark({LIGHT_CANVAS}, {NAVY});
}}
[data-testid="stSidebar"] {{
    order: 2;
    border-left: 1px solid {DARK_OUTLINE};
    border-right: 0;
}}
@media (min-width: 768px) {{
    [data-testid="stAppViewContainer"] > [data-testid="stSidebar"] {{
        width: clamp(10.75rem, 14vw, 12.5rem) !important;
        max-width: none !important;
        transform: none !important;
    }}
}}
[data-testid="stSidebarContent"] {{ padding-inline: 0.6rem; }}
[data-testid="stSidebarCollapseButton"], [data-testid="stExpandSidebarButton"] {{ display: none; }}
[data-testid="stMainBlockContainer"] {{
    max-width: 88rem;
    padding: 3.2rem clamp(1rem, 2.15vw, 2rem) 2.5rem;
}}
[data-testid="stMainBlockContainer"] h1 {{
    padding: 0;
    font-size: clamp(1.5rem, 2.35vw, 2rem);
    font-weight: 750;
    line-height: 1.35;
}}
[data-testid="stMainBlockContainer"] h3 {{
    font-size: 1.18rem;
}}
[data-testid="stMainBlockContainer"] :is(h1, h2, h3, h4, h5, h6),
[data-testid="stMainBlockContainer"] :is([data-testid="stMarkdownContainer"], [data-testid="stCaptionContainer"]) {{
    text-align: right;
}}
[data-testid="stCaptionContainer"] {{ opacity: 1; }}
[data-testid="stCaptionContainer"] p {{ color: {MUTED}; text-align: right; font-size: 0.95rem; }}
[data-testid="stText"], [data-testid="stText"] > div {{
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    text-align: start;
}}
.st-key-workbench-brand {{
    direction: ltr;
    text-align: left;
    padding: 0.45rem 0.55rem 0.8rem;
    border-bottom: 1px solid {DARK_OUTLINE};
}}
.st-key-workbench-brand p {{
    font-size: 1.5rem;
    font-weight: 750;
}}
[data-testid="stSidebar"] button[kind="tertiary"],
[class*="st-key-mobile-nav-"] button[kind="tertiary"] {{
    justify-content: flex-start;
    padding: 0.65rem 0.85rem;
    border-inline-start: 3px solid transparent;
    border-radius: 0.55rem;
    min-height: 2.75rem;
    text-align: start;
}}
[data-testid="stSidebar"] button[kind="tertiary"] p {{
    text-align: start;
    font-size: 1rem;
}}
[data-testid="stSidebar"] button[kind="tertiary"] > div {{
    justify-content: flex-start;
    width: 100%;
}}
[data-testid="stSidebar"] button[kind="tertiary"]:hover,
[class*="st-key-desktop-nav-selected-"] button[kind="tertiary"],
[class*="st-key-mobile-nav-selected-"] button[kind="tertiary"] {{
    background: {OUTLINE};
    color: {TEXT};
}}
[data-testid="stSidebar"] [class*="st-key-desktop-nav-selected-"] button[kind="tertiary"],
[class*="st-key-mobile-nav-selected-"] button[kind="tertiary"] {{
    border-inline-start-color: {ACCENT};
    font-weight: 700;
}}
[data-testid="stSidebar"] .st-key-desktop-nav-selected-problem button[kind="tertiary"] {{
    background: {ACCENT};
    color: {NAVY};
}}
.st-key-mobile-navigation {{ display: none; }}
.st-key-ux-search-connection {{
    border-inline-start: 1px solid {OUTLINE};
    padding-inline-start: clamp(0.85rem, 2.5vw, 1.75rem);
}}
.st-key-ux-model-connection input[placeholder*="https://"] {{
    direction: ltr;
    text-align: left;
}}
.wizard-steps, .run-stage-list {{
    display: flex;
    align-items: center;
    gap: 1rem;
    list-style: none;
    padding: 0;
    margin: 1rem 0 1.3rem;
}}
.wizard-steps li, .run-stage-list li {{
    font-family: Vazirmatn, Tahoma, Arial, sans-serif;
}}
.wizard-step, .run-stage-list li {{
    display: flex;
    align-items: center;
    gap: 0.65rem;
    color: {MUTED};
    white-space: nowrap;
}}
.wizard-step:not(:last-child), .run-stage-list li:not(:last-child) {{ flex: 1; }}
.wizard-step:not(:last-child)::after, .run-stage-list li:not(:last-child)::after {{
    content: "";
    flex: 1;
    height: 1px;
    background: {OUTLINE};
    margin-inline-start: 0.2rem;
}}
.wizard-step-number, .run-stage-marker {{
    display: grid;
    place-items: center;
    width: 1.95rem;
    height: 1.95rem;
    flex: 0 0 1.95rem;
    border-radius: 50%;
    background: {OUTLINE};
    color: {TEXT};
}}
.wizard-step-current, .run-stage-list [data-state="current"] {{
    color: {TEXT};
    font-weight: 700;
}}
.wizard-step-current .wizard-step-number, [data-state="current"] .run-stage-marker {{
    color: {NAVY};
    background: {ACCENT};
}}
.wizard-steps-compact {{ display: none; }}
.st-key-wizard-input-types [role="radiogroup"] {{
    border-bottom: 1px solid {OUTLINE};
    padding-bottom: 0.55rem;
    gap: 1.25rem;
}}
.st-key-wizard-methods [role="radiogroup"] {{
    gap: 0.45rem;
    align-items: stretch;
}}
.st-key-wizard-methods [role="radiogroup"] > div {{
    width: 100%;
    padding: 0.8rem 1rem;
    border: 1px solid transparent;
    border-bottom-color: {OUTLINE};
    border-radius: 0.55rem;
}}
.st-key-wizard-methods [role="radiogroup"] > div:has(input:checked) {{
    border-color: {ACCENT};
}}
.st-key-wizard-methods [data-testid="stRadioOption"] p {{
    font-size: 1.05rem;
    font-weight: 650;
}}
.st-key-problem-wizard textarea {{
    unicode-bidi: plaintext;
    font-size: 1rem;
    line-height: 1.65;
}}
.st-key-problem-wizard textarea::placeholder {{ color: {MUTED}; opacity: 0.85; }}
.st-key-clarification-answers input {{ unicode-bidi: plaintext; }}
.st-key-wizard-actions {{ margin-block: 0.5rem; }}
.st-key-wizard-actions [data-testid="stColumn"]:last-child [data-testid="stVerticalBlock"],
.st-key-result-actions [data-testid="stColumn"]:last-child [data-testid="stVerticalBlock"] {{
    align-items: flex-end;
}}
.st-key-wizard-actions button[kind="primary"] {{ min-width: 12rem; }}
.st-key-wizard-review [data-testid="stSubheader"] {{ margin-top: 0.25rem; }}
.st-key-run-budget, .st-key-run-status {{ margin-block: 0.3rem; }}
.result-values {{
    width: 100%;
    border-collapse: collapse;
    font-family: Vazirmatn, Tahoma, Arial, sans-serif;
}}
.result-values th, .result-values td {{
    text-align: start;
    padding: 0.45rem 0.8rem;
    border-bottom: 1px solid {OUTLINE};
    overflow-wrap: anywhere;
}}
.result-values thead {{ background: {OUTLINE}; }}
.result-values tbody th {{ font-weight: 500; }}
button:focus-visible, [role="radio"]:focus-visible, [role="tab"]:focus-visible {{
    outline: 2px solid {FOCUS};
    outline-offset: 2px;
}}
.st-key-problem-input, .st-key-run-method, .st-key-result-summary, .st-key-run-overview {{
    background: {SURFACE};
    border: 1px solid {OUTLINE};
    border-radius: 0.75rem;
    padding: 1.15rem clamp(0.85rem, 2vw, 1.4rem);
}}
.st-key-problem-input textarea {{ min-height: 6rem; }}
[data-testid="stExpander"] details {{
    background: {SURFACE};
    border-color: {OUTLINE};
}}
[data-testid="stHeadingWithActionElements"] {{ direction: rtl; }}
button[kind="primary"], button[kind="primaryFormSubmit"] {{
    color: {NAVY};
    font-weight: 750;
    min-height: 2.75rem;
    min-width: 9rem;
}}
button[kind="primary"]:not(:disabled), button[kind="primaryFormSubmit"]:not(:disabled) {{
    background: {ACCENT};
    border-color: {ACCENT};
    color: {NAVY};
}}
button[kind="primary"]:not(:disabled):hover,
button[kind="primaryFormSubmit"]:not(:disabled):hover {{ filter: brightness(1.08); }}
.st-key-cancel-run button:not(:disabled) {{ border-color: #b4182d; }}
.st-key-cancel-run button:not(:disabled):hover {{
    background: #54162b;
    color: {DARK_TEXT};
}}
[data-testid="stCode"], [data-testid="stJson"], [data-testid="stDataFrame"],
[data-testid="stNumberInput"] input, input[type="password"], input[placeholder*="HTTPS"],
.st-key-wizard-formula input, .st-key-wizard-parameters input {{
    direction: ltr;
    unicode-bidi: isolate;
    text-align: start;
}}
.st-key-agent-workspace :is([data-testid="stColumn"], [role="tabpanel"]) {{
    min-width: 0;
}}
:is(.st-key-agent-draft, .st-key-agent-original, .st-key-agent-formulation, .st-key-agent-review-actions,
    .st-key-agent-explanation, .st-key-agent-answer, .st-key-agent-report) {{
    min-width: 0;
    background: {SURFACE};
    border-radius: 0.65rem;
}}
.st-key-agent-workspace :is(h2,h3) {{
    font-size: 1.13rem;
    padding-block: 0.16rem;
}}
/* Streamlit headings reserve a negative bottom margin for its larger default gap. */
.st-key-agent-workspace [data-testid="stHeading"] [data-testid="stMarkdownContainer"]:has(h3) {{
    margin-block-end: 0;
}}
.st-key-agent-workspace [role="tablist"] {{
    background: light-dark(#edf1f7, {SIDEBAR});
    border: 1px solid {OUTLINE};
    border-radius: .6rem;
    gap: .3rem;
    padding: .2rem;
}}
.st-key-agent-workspace [role="tab"] {{
    flex: 1;
    justify-content: center;
    border-radius: .4rem;
    min-height: 2.45rem;
}}
.st-key-agent-workspace [role="tab"][aria-selected="true"] {{
    color: light-dark(#8d3a24, {ACCENT});
    background: light-dark(#ffe0d2, {DARK_OUTLINE});
    font-weight: 700;
}}
.st-key-agent-draft textarea {{ unicode-bidi: plaintext; }}
.st-key-agent-header {{ overflow-wrap: anywhere; }}
.agent-labeled-value {{
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: .125rem .4rem;
    min-width: 0;
    line-height: 1.55;
}}
.agent-labeled-value > * {{ min-width: 0; max-width: 100%; overflow-wrap: anywhere; }}
.agent-record-table-scroll {{
    max-width: 100%;
    overflow-x: auto;
    border: 1px solid {OUTLINE};
    border-radius: .55rem;
}}
.agent-record-table {{
    width: 100%;
    border-collapse: collapse;
    font: 0.9rem/1.55 Vazirmatn, Tahoma, Arial, sans-serif;
    color: {TEXT};
}}
.agent-record-table :is(th, td) {{
    padding: .45rem clamp(.35rem, 1vw, .75rem);
    text-align: start;
    vertical-align: top;
    overflow-wrap: anywhere;
    border-block-end: 1px solid {OUTLINE};
}}
.agent-record-table :is(th, td) + :is(th, td) {{ border-inline-start: 1px solid {OUTLINE}; }}
.agent-record-table th {{ background: light-dark(#edf1f7, {DARK_OUTLINE}); font-weight: 700; }}
.agent-record-table tbody tr:last-child td {{ border-block-end: 0; }}
.agent-recorded-meta {{ color: {MUTED}; }}
.st-key-agent-timeline {{ min-width: 0; }}
.st-key-agent-timeline details {{ overflow-wrap: anywhere; }}
.agent-technical {{
    direction: ltr;
    unicode-bidi: isolate;
    overflow-wrap: anywhere;
}}
.agent-formula {{
    direction: ltr;
    text-align: left;
    background-color: light-dark(#eaeff6, {NAVY});
    border-radius: .4rem;
    padding: .65rem .8rem;
    margin: .2rem 0;
    max-width: 100%;
    overflow-x: auto;
    white-space: pre;
}}
.agent-submitted-text {{
    white-space: pre-wrap;
    unicode-bidi: plaintext;
    overflow-wrap: anywhere;
    margin: 0;
}}
@media (max-width: 960px) {{
    .st-key-agent-workspace [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .st-key-agent-timeline) {{
        flex-direction: column;
    }}
    .st-key-agent-workspace [data-testid="stHorizontalBlock"] > [data-testid="stColumn"]:is(
        :has(.st-key-agent-main), :has(.st-key-agent-timeline)) {{
        width: 100% !important;
        flex: 1 1 auto;
    }}
}}
@media (max-width: 767px) {{
    [data-testid="stSidebar"], [data-testid="stHeader"] {{ display: none; }}
    .st-key-mobile-navigation {{
        display: flex;
        align-items: center;
        padding-bottom: 0.8rem;
        border-bottom: 1px solid {OUTLINE};
        margin-bottom: 0.75rem;
    }}
    .st-key-mobile-navigation p {{ font-size: 1.05rem; }}
    .st-key-mobile-navigation button {{ min-height: 2.75rem; }}
    .wizard-steps {{ display: none; }}
    .wizard-steps-compact {{ display: block; color: {MUTED}; }}
    .st-key-wizard-methods [role="radiogroup"] > div {{ padding: 0.7rem; }}
    .run-stage-list {{ flex-wrap: wrap; gap: 0.65rem 1rem; }}
    .run-stage-list li:not(:last-child)::after {{ display: none; }}
    .run-stage-list li:not(:last-child) {{ flex: 0 1 auto; }}
    .st-key-wizard-actions button[kind="primary"],
    .st-key-result-actions button[kind="primary"] {{ width: 100%; }}
    :is(.st-key-wizard-actions, .st-key-result-actions) [data-testid="stElementContainer"]:has(button[kind="primary"]) {{
        width: 100%;
    }}
    .st-key-ux-search-connection {{
        border-inline-start: 0;
        padding-inline-start: 0;
        border-top: 1px solid {OUTLINE};
        padding-top: 1rem;
    }}
    [data-testid="stMainBlockContainer"] {{ padding: 1rem 0.85rem 2rem; }}
    [data-testid="stMainBlockContainer"] h1 {{ font-size: clamp(1.35rem, 5.2vw, 1.65rem); }}
    .st-key-agent-workspace [role="tab"] {{
        min-height: 2.75rem;
        white-space: normal;
        padding-inline: .5rem;
    }}
    .st-key-problem-input [role="radiogroup"] {{ flex-wrap: wrap; }}
}}
@media (max-width: 560px) {{
    .st-key-agent-review-actions [data-testid="stHorizontalBlock"] {{ flex-direction: column; }}
    .st-key-agent-review-actions [data-testid="stColumn"] {{ width: 100% !important; }}
    .agent-formula {{ white-space: pre-wrap; overflow-wrap: anywhere; }}
}}
</style>
"""

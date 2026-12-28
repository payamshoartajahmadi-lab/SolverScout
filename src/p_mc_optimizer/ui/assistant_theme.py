"""Scoped styling for the Persian conversational page. Other views keep the app theme."""

ASSISTANT_CSS = """
<style>
[data-testid="stAppViewContainer"]:has(.st-key-assistant-toolbar) {
  --ss-bg:#101225; --ss-panel:#1e2940; --ss-line:#8294b1; --ss-pale:#f8f8ff;
  --ss-soft:#adbed6; --ss-mint:#76f6d2; --ss-peach:#ffad83;
}
[data-testid="stMain"]:has(.st-key-assistant-toolbar) {
  background:var(--ss-bg); color:var(--ss-pale); color-scheme:dark;
}
[data-testid="stApp"]:has(.st-key-assistant-toolbar) [data-testid="stHeader"] { display:none; }
[data-testid="stMainBlockContainer"]:has(.st-key-assistant-toolbar) {
  max-width:94rem; padding:clamp(1rem,3vh,2rem) clamp(1rem,2.25vw,2.5rem) 2rem;
  font-family:Vazirmatn,Tahoma,sans-serif;
}
[data-testid="stMainBlockContainer"]:has(.st-key-assistant-toolbar) :is(
  h1,h2,h3,h4,label,p,li,textarea,[data-testid="stText"],[data-testid="stMarkdownContainer"]) { color:inherit; }
[data-testid="stMainBlockContainer"]:has(.st-key-assistant-toolbar) :is(
  button[kind="secondary"],button[kind="tertiary"],button[kind="secondaryFormSubmit"]) {
  color:var(--ss-pale); background:transparent;
}
[data-testid="stMainBlockContainer"]:has(.st-key-assistant-toolbar) button[kind="secondary"] {
  border:1px solid var(--ss-line); min-height:2.8rem; padding:.45rem 1.15rem; border-radius:.82rem;
}
[data-testid="stMainBlockContainer"]:has(.st-key-assistant-toolbar) button[kind="secondary"]:not(:disabled):hover {
  color:var(--ss-mint); border-color:currentColor; background:#162438;
}
:is(.st-key-assistant-toolbar,.st-key-assistant-samples) button[kind] p {
  font-size:clamp(1rem,1.3vw,1.24rem); font-weight:550; white-space:nowrap;
}
.st-key-assistant-toolbar { margin-bottom:0; }
@media(min-width:768px) {
  .st-key-assistant-toolbar { margin-top:-1rem; margin-bottom:1rem; }
  :is(.st-key-assistant-toolbar,.st-key-assistant-samples) button[kind="secondary"] {
    padding-inline:1.75rem !important; min-height:3.2rem !important;
  }
  :is(.st-key-assistant-toolbar,.st-key-assistant-samples) [data-has-shortcut],
  [data-testid="stSidebar"]:has(.st-key-desktop-nav-selected-assistant) [data-has-shortcut] { gap:1rem; }
  :is(.st-key-assistant-toolbar,.st-key-assistant-samples) [data-testid="stIconMaterial"],
  [data-testid="stSidebar"]:has(.st-key-desktop-nav-selected-assistant) [data-testid="stIconMaterial"] {
    font-size:1.65rem; width:1.65rem; height:1.65rem;
  }
  .st-key-assistant-toolbar .st-key-assistant-new [data-has-shortcut] { flex-direction:row-reverse; }
  :is(.st-key-assistant-toolbar,.st-key-assistant-samples) [data-has-shortcut] { gap:1.15rem; }
}
.st-key-assistant-body {
  max-width:min(63rem,85%); margin-inline:auto; color:var(--ss-pale);
  font-family:Vazirmatn,Tahoma,sans-serif; overflow-wrap:anywhere;
}
.ss-core {
  --tone:var(--ss-mint);
  display:flex; flex-direction:column; align-items:center; justify-content:center;
  text-align:center; font-family:Vazirmatn,Tahoma,sans-serif;
}
.ss-core img {
  flex-shrink:0; display:block; object-fit:contain; aspect-ratio:1;
  mask-image:radial-gradient(circle,#000 52%,transparent 71%);
}
.ss-core.welcome img {
  width:min(55svh,38vw,35rem); margin-block:-5.5svh -5.8svh;
}
.ss-core [role="status"] {
  color:var(--tone); display:flex; gap:.55rem; align-items:center; z-index:1;
  font-size:clamp(1rem,1.28vw,1.3rem); font-weight:550;
}
.ss-core [role="status"]::before {
  content:""; width:.7em; height:.7em; border-radius:50%;
  background:var(--tone); box-shadow:0 0 .58rem #55fbd435;
}
.ss-core.attention { --tone:var(--ss-peach); }
.ss-core.working { --tone:#62e8ff; }
.ss-core.compact { flex-direction:row; gap:.25rem; }
.ss-core.compact img { width:5rem; }
@media (prefers-reduced-motion:no-preference) {
  .ss-core.welcome img { animation:ss-breathe 6s ease-in-out infinite; }
  .ss-core.working img { animation:ss-spin 9s linear infinite; }
  @keyframes ss-breathe { 50% { filter:brightness(1.12); transform:scale(1.015) } }
  @keyframes ss-spin { to { transform:rotate(360deg) } }
}
[data-testid="stMainBlockContainer"] .ss-core h1 {
  font-size:clamp(1.7rem,2.95vw,2.9rem); line-height:1.55; text-align:center;
  font-weight:800; margin:2.7svh 0 3.5svh; padding:0;
}
.st-key-assistant-samples { margin-block-start:2svh; gap:1.7rem; }
.st-key-assistant-composer [data-testid="stChatInput"] {
  border-radius:1.5rem; background:var(--ss-panel); border:1px solid var(--ss-line);
  padding:.65rem 1.3rem; min-height:clamp(4.2rem,9svh,5.6rem);
  display:flex; align-items:stretch; justify-content:center; direction:rtl;
}
.st-key-assistant-composer [data-testid="stChatInput"] > div {
  background:transparent; width:100%; padding:0; border:0; box-shadow:none; flex:0 1 auto;
}
.st-key-assistant-composer [data-testid="stChatInput"] > div > div {
  display:flex; flex-direction:row; min-width:0; align-items:center;
}
.st-key-assistant-composer [data-testid="stChatInput"] > div > div > div:has(textarea) {min-width:0;}
.st-key-assistant-composer [data-testid="stChatInput"] > div > div > div:last-child {width:auto;}
.st-key-assistant-composer [data-testid="InputInstructions"] { color:var(--ss-soft); }
/* Streamlit gives each container a wrapper. Make the wrapper sticky so the
   message field stays reachable while scrolling a long saved report. */
.st-key-assistant-body:has(.ss-core.compact) > [data-testid="stLayoutWrapper"]:has(> .st-key-assistant-composer) {
  position:sticky; bottom:0; z-index:3; padding-block:.7rem;
  background:linear-gradient(transparent,var(--ss-bg) .7rem);
}
[data-testid="stMain"]:has(.st-key-assistant-body .ss-core.compact) {scroll-padding-bottom:8rem;}
.st-key-assistant-body .ss-core.compact img {width:4.3rem;}
.st-key-assistant-body:has(.ss-core.compact) .ss-progress ol li {padding-block:.08rem;}
.st-key-assistant-body:has(.ss-core.compact) .ss-progress li::before {top:.75rem;}
.st-key-assistant-body:has(.ss-core.compact) .ss-progress li:not(:last-child)::after {top:1.15rem;bottom:-.75rem;}
.st-key-assistant-body:has(.ss-core.compact) .st-key-assistant-composer [data-testid="stChatInput"] {
  min-height:4rem; border-radius:1.15rem;
}
.st-key-assistant-body:has(.ss-core.compact) .st-key-assistant-composer textarea {font-size:1.05rem;}
@media (max-height:490px) {
  .st-key-assistant-body:has(.ss-core.compact) > [data-testid="stLayoutWrapper"]:has(> .st-key-assistant-composer) {
    position:static;
  }
}
.st-key-assistant-composer [data-testid="stChatInput"]:focus-within {
  border-color:#54e5f7; box-shadow:0 0 0 3px #54e5f715;
}
.st-key-assistant-composer [data-testid="stChatInput"] textarea {
  color:var(--ss-pale); font-size:clamp(1rem,1.54vw,1.42rem);
  line-height:1.6; direction:rtl; text-align:start; background:transparent; caret-color:var(--ss-mint);
}
.st-key-assistant-composer textarea::placeholder { color:var(--ss-soft); opacity:1; }
.st-key-assistant-composer [data-testid="stChatInputSubmitButton"] {
  background:var(--ss-peach); color:#12182b; border-radius:50%; min-width:2.7rem;
  width:2.7rem; height:2.7rem; opacity:1;
}
.st-key-assistant-composer [data-testid="stChatInputSubmitButton"]:not(:disabled):hover { background:#ffc39f; }
.st-key-assistant-composer [data-testid="stChatInputSubmitButton"] svg { fill:currentColor; width:1.75rem; height:1.75rem; }
.st-key-assistant-body :is(.ss-job-title,h1.ss-job-title) {
  text-align:center; font-size:1.42rem; line-height:1.6; margin:0 auto .25rem;
  overflow-wrap:anywhere; unicode-bidi:plaintext; max-width:45rem;
}
.st-key-assistant-body :is([data-testid="stExpander"] details,[data-testid="stExpander"] summary,
 .st-key-agent-review-actions,.st-key-agent-formulation,.st-key-agent-original,
 [data-testid="stFileUploaderDropzone"],[data-baseweb="textarea"]) {
  background:var(--ss-panel); color:var(--ss-pale); border-color:#41516a;
}
.st-key-assistant-body summary:hover, .st-key-assistant-body a { color:#74e9f4; }
.st-key-assistant-body [data-testid="stCaptionContainer"] { color:var(--ss-soft); }
.st-key-assistant-body textarea { unicode-bidi:plaintext; color:var(--ss-pale); caret-color:white; }
.st-key-assistant-body [data-testid="stTextArea"] :is(div:has(> textarea),textarea) {
  background:var(--ss-panel); font-size:1.05rem; line-height:1.8;
}
.st-key-assistant-body [data-testid="stTextArea"] [data-testid="InputInstructions"] { color:var(--ss-soft); }
.ss-user, [class*="st-key-ss-reply-"] {
  font:400 1.02rem/1.94 Vazirmatn,Tahoma,sans-serif; overflow-wrap:anywhere;
}
.ss-user {
  white-space:pre-wrap; padding:.72rem 1.15rem; border-radius:1.1rem 1.1rem .18rem 1.1rem;
  max-width:90%; width:fit-content; background:#263552; margin:.4rem 0 1rem auto;
}
.ss-pending {background:var(--ss-bg); padding:.15rem 0 .45rem;}
.st-key-assistant-composer .ss-user {max-height:28svh; overflow-y:auto; margin-bottom:.45rem;}
.ss-pending [role="status"] {
  display:flex; align-items:center; gap:.65rem; color:var(--ss-mint);
  font:500 .94rem/1.8 Vazirmatn,Tahoma,sans-serif;
}
.ss-pending [role="status"]::before {
  content:""; width:.85rem; height:.85rem; border:2px solid #335569;
  border-top-color:currentColor; border-radius:50%;
}
@media (prefers-reduced-motion:no-preference) {
  .ss-pending [role="status"]::before {animation:ss-spin 1.1s linear infinite;}
}
.ss-response { padding-inline:.25rem; }
.ss-response > strong { color:var(--ss-mint); }
[class*="st-key-ss-reply-"] p { margin:.2rem 0 .8rem; line-height:1.96; }
[class*="st-key-ss-reply-"] :is(pre,table,.katex-display) {
  max-width:100%; overflow-x:auto; overflow-y:hidden; display:block; padding-block:.25rem;
}
[class*="st-key-ss-reply-"] :is(pre,code,.katex,.katex-display) {
  direction:ltr; unicode-bidi:isolate;
}
[class*="st-key-ss-reply-"] :is(pre,code) { color:#d5eaff; background:#212d44; }
[class*="st-key-ss-reply-"] .katex {
  font-size:1.07em; display:inline-block; white-space:nowrap; max-width:100%;
}
[class*="st-key-ss-reply-"] p .katex {
  overflow-x:auto; overflow-y:hidden; vertical-align:middle; padding-block:.12rem;
}
[class*="st-key-ss-reply-"] .katex-display > .katex {
  display:block; width:max-content; max-width:none; margin-inline:auto;
  font-size:clamp(.76rem,3.1vw,1.07rem);
}
[role="dialog"]:has(.st-key-assistant-chooser) {
  direction:rtl; background:#1e2940; color:#f8f8ff; font-family:Vazirmatn,Tahoma,sans-serif;
}
[role="dialog"]:has(.st-key-assistant-chooser) :is(p,h2,label,button) {
  font-family:Vazirmatn,Tahoma,sans-serif;
}
[role="dialog"]:has(.st-key-assistant-chooser) h2 { text-align:right; color:inherit; padding-right:0; }
[role="dialog"]:has(.st-key-assistant-chooser) button[aria-label="Close"] {
  color:#e4ecff; left:1rem; right:auto;
}
.st-key-assistant-chooser [data-testid="stWidgetLabel"],
.st-key-assistant-body [data-testid="stText"] > div,
.st-key-assistant-body [data-testid="stFileUploader"] :is(small,[data-testid="stFileUploaderFileName"]) {
  color:#d5e4fa;
}
.st-key-assistant-chooser { direction:rtl; color:#f8f8ff; }
.st-key-assistant-chooser .react-aria-ComboBox :is([role="group"],input,button) {
  background:#101225; color:#f8f8ff; font-family:Vazirmatn,Tahoma,sans-serif;
}
.st-key-assistant-body [data-testid="stTextArea"] [data-baseweb="base-input"] {
  background:var(--ss-panel); border-radius:inherit;
}
.st-key-assistant-body :is(.agent-formula,code,pre) { color:#e4ecff; background:#151b30; }
.st-key-assistant-body [data-testid="stCheckbox"] { color:var(--ss-pale); }
.st-key-assistant-body .st-key-agent-review-actions button[kind="secondary"] {
  color:var(--ss-pale);
}
@media(min-width:768px) {
  [data-testid="stAppViewContainer"]:has(.st-key-assistant-toolbar) > [data-testid="stSidebar"] {
    width:clamp(12.5rem,19.65vw,19.5rem) !important; background:#1e2940; color:var(--ss-pale);
    border:0;
  }
  [data-testid="stSidebar"]:has(.st-key-desktop-nav-selected-assistant) [data-testid="stSidebarHeader"] { display:none; }
  [data-testid="stSidebar"]:has(.st-key-desktop-nav-selected-assistant) [data-testid="stSidebarUserContent"] { padding:.9rem 0; }
  [data-testid="stSidebar"]:has(.st-key-desktop-nav-selected-assistant) .st-key-workbench-brand { border:none; }
  [data-testid="stSidebar"]:has(.st-key-desktop-nav-selected-assistant) .st-key-workbench-brand p {
     font-size:clamp(1.5rem,2.2vw,2.25rem); color:#fff; font-weight:850; text-align:center;
  }
  [data-testid="stSidebar"]:has(.st-key-desktop-nav-selected-assistant) button[kind="tertiary"] {
    color:var(--ss-pale); min-height:3.4rem; border-radius:.8rem;
  }
  [data-testid="stSidebar"]:has(.st-key-desktop-nav-selected-assistant) button[kind="tertiary"] p {
    font-size:clamp(1.01rem,1.35vw,1.36rem);
  }
  [data-testid="stSidebar"] .st-key-desktop-nav-selected-assistant button[kind="tertiary"] {
    background:#254a5a; border-inline-start:4px solid #53eaf4;
  }
}
@media(max-width:980px) {
  .st-key-assistant-body { max-width:100%; }
  .ss-core.welcome img { width:min(51svh,52vw); }
}
@media(max-width:767px) {
  [data-testid="stMainBlockContainer"]:has(.st-key-assistant-toolbar) { padding:.65rem .85rem 1.4rem; }
  [data-testid="stMainBlockContainer"]:has(.st-key-assistant-toolbar) .st-key-mobile-navigation {
    margin:0; padding-bottom:.5rem; border-color:#374761;
  }
  .ss-core.welcome img { width:min(42svh,82vw); margin-block:-1svh -2svh; }
  .ss-core.compact img { width:3.8rem; }
  .st-key-assistant-samples { gap:.6rem; }
  [data-testid="stMainBlockContainer"]:has(.st-key-assistant-toolbar) button[kind="secondary"] {
    padding:.3rem .66rem; min-height:2.65rem;
  }
  :is(.st-key-assistant-samples,.st-key-assistant-toolbar) button[kind] p { font-size:.94rem; }
  .st-key-assistant-composer [data-testid="stChatInput"] { padding:.55rem .7rem; min-height:3.65rem; border-radius:1.12rem; }
  .st-key-assistant-composer [data-testid="stChatInput"] textarea { font-size:1rem; }
  .st-key-assistant-composer [data-testid="stChatInputSubmitButton"] { min-width:2.2rem; width:2.2rem; height:2.2rem; }
}
</style>
"""

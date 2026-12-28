"""Render chat prose using the report parser and Streamlit's local KaTeX."""
import re

import streamlit as st

from p_mc_optimizer.agent.report import _ReportMarkdown, _image_as_text
from p_mc_optimizer.agent.report_math import MAX_MATH_LENGTH, report_math

_MATH_CHAR = r"[!-~×÷−≈≤≥±π∞∑√²³¹⁰⁴-⁹₀-₉⁻⁺]"
_LTR = re.compile(rf"{_MATH_CHAR}+(?:[ \t]+{_MATH_CHAR}+)*")
_ESCAPE = re.compile(r"([\\`*{}\[\]()#+.!$~_|:@&-])")
_UNSAFE_TEX = re.compile(
    r"[$`]|!\[|\\(?:href|url|includegraphics|html\w*|style|class|[egx]?def|let|newcommand|"
    r"renewcommand|newenvironment|DeclareMathOperator)\b"
)


def _isolate(text):
    return _LTR.sub(lambda m: "\u2066" + m[0] + "\u2069" if re.search(r"[a-zA-Z0-9]", m[0]) else m[0], text)


def _dollars(state, silent):
    if state.src[state.pos] != "$":
        return False
    mark = "$$" if state.src.startswith("$$", state.pos) else "$"
    start = state.pos + len(mark)
    end = state.src.find(mark, start, min(state.posMax, start + MAX_MATH_LENGTH + len(mark)))
    if end <= start or state.src[end - 1] == "\\":
        return False
    text = state.src[start:end]
    if not text.strip() or mark == "$" and (text.strip() != text or state.src[end + 1:end + 2].isdigit()):
        return False
    if not silent:
        token = state.push("report_math", "math", 0)
        token.content = text.strip()
        token.meta = {"display": "block" if mark == "$$" else "inline", "raw": mark + text + mark}
    state.pos = end + len(mark)
    return True


_PARSER = _ReportMarkdown("js-default").use(report_math)
_PARSER.inline.ruler.before("escape", "dollar_math", _dollars)
_PARSER.add_render_rule("image", _image_as_text)


def _inline(tokens, *, table=False):
    # Re-emit only literal text, emphasis and vetted formulae. Never pass model
    # markup directly to Streamlit's markdown parser (e.g. remote images).
    for token in tokens:
        text = token.content
        if token.type == "report_math" and not _UNSAFE_TEX.search(text):
            text = text.replace("<", r"\lt ").replace(">", r"\gt ").replace("\n", " ")
            if not table and (token.meta["display"] == "block" or len(text) > 48):
                yield "\n\n$$\n" + text + "\n$$\n\n"
            else:
                yield "\u2066$" + text + "$\u2069"
        elif token.type in {"strong_open", "strong_close", "em_open", "em_close"}:
            yield "**" if token.tag == "strong" else "*"
        elif token.type in {"hardbreak", "softbreak"}:
            yield "  \n"
        elif token.type in {"code_inline", "report_math"}:
            raw = token.meta.get("raw", text)
            fence = "`" * (1 + max(map(len, re.findall(r"`+", raw)), default=0))
            yield fence + " " + raw + " " + fence
        elif text:
            yield _ESCAPE.sub(r"\\\1", _isolate(text)).replace("<", "&lt;").replace(">", "&gt;")


def _formula_block(tokens):
    """Rebuild only safe, structural Markdown around inline content."""
    table = tokens[0].type == "table_open"
    for token in tokens:
        if token.type == "inline":
            yield from _inline(token.children, table=table)
        elif token.type == "list_item_open":
            yield "  " * (token.level - 1) + (token.info + ". " if token.info.isdecimal() else "- ")
        elif token.type in {"paragraph_close", "heading_close", "tr_close"}:
            yield "\n"
        elif token.type == "thead_close":
            yield "|---" * sum(t.type == "th_open" for t in tokens) + "|\n"
        elif token.type in {"tr_open", "td_close", "th_close"}:
            yield "|"
        elif token.type in {"fence", "code_block"}:
            yield "\n" + "\n".join("    " + line for line in token.content.splitlines()) + "\n\n"


def render_message(markdown: str):
    """Keep normal Markdown as sanitized HTML. Typeset formula-bearing blocks only."""
    tokens = _PARSER.parse(markdown)
    start = 0
    for i, block in enumerate(tokens):
        if block.level != 0 or block.nesting == 1:
            continue
        group = tokens[start:i + 1]
        start = i + 1
        children = [t for item in group for t in item.children or ()]
        if any(t.type == "report_math" for t in children):
            st.markdown("".join(_formula_block(group)), text_alignment="right")
        else:
            for token in children:
                if token.type == "text":
                    token.content = _isolate(token.content)
            st.html(_PARSER.renderer.render(group, _PARSER.options, {"native_math": False}))

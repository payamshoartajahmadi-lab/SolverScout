"""Render delimited TeX in Markdown as inert, native MathML."""

import re
from html import escape, unescape
from xml.etree.ElementTree import tostring

from latex2mathml.converter import Converter
from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline


MAX_MATH_LENGTH = 4096
DELIMITERS = {r"\(": (r"\)", "inline"), r"\[": (r"\]", "block")}
TEX_ESCAPE = re.compile(r"\\.", re.DOTALL)
# Formulae need no user-defined macros. Disable expansion of definitions
# before passing model text to the converter.
MACRO_DEFINITION = re.compile(r"\\(?:def|newcommand|newenvironment|DeclareMathOperator)\b")
MATHML_ELEMENTS = frozenset("""
    math mrow mi mn mo mtext mspace ms mfrac msqrt mroot msub msup msubsup
    munder mover munderover mtable mtr mtd mlabeledtr mstyle mpadded mphantom
    menclose mfenced mmultiscripts mprescripts none merror
""".split())
MATHML_ARITY = {
    "mfrac": 2, "mroot": 2, "msub": 2, "msup": 2, "munder": 2, "mover": 2,
    "msubsup": 3, "munderover": 3,
}
MATHML_ATTRIBUTES = frozenset("""
    xmlns display displaystyle scriptlevel mathvariant mathsize width height depth
    lspace rspace voffset linethickness bevelled form fence separator stretchy
    symmetric largeop movablelimits accent accentunder minsize maxsize notation
    align columnalign rowalign columnspacing rowspacing columnspan rowspan
    columnlines rowlines frame framespacing open close separators
""".split())


def _delimited_math(state: StateInline, silent: bool) -> bool:
    opening = state.src[state.pos:state.pos + 2]
    if opening not in DELIMITERS:
        return False
    closing, display = DELIMITERS[opening]
    start = state.pos + 2
    limit = min(state.posMax, start + MAX_MATH_LENGTH + len(closing))
    for match in TEX_ESCAPE.finditer(state.src, start, limit):
        if match.group() != closing:
            continue
        content = state.src[start:match.start()].strip()
        if not content:
            return False
        if not silent:
            token = state.push("report_math", "math", 0)
            token.content = content
            token.meta = {"display": display, "raw": state.src[state.pos:match.end()]}
        state.pos = match.end()
        return True
    return False


def _mathml(tex: str, display: str) -> str | None:
    if MACRO_DEFINITION.search(tex):
        return None
    try:
        # convert() unescapes the entire serialization. Instead, decode
        # converter entities in text nodes, then let XML serialization escape them.
        tree = Converter(display=display).convert_to_element(tex)
        for node in tree.iter():
            if node.tag not in MATHML_ELEMENTS or len(node) != MATHML_ARITY.get(node.tag, len(node)):
                return None
            node.attrib = {name: value for name, value in node.attrib.items() if name in MATHML_ATTRIBUTES}
            if node.text:
                node.text = unescape(node.text)
            if node.tail:
                node.tail = unescape(node.tail)
        tree.set("dir", "ltr")
        return tostring(tree, encoding="unicode")
    except Exception:
        # Invalid TeX uses several distinct parser exceptions. Leave this
        # expression readable even if its conversion failed.
        return None


def _render_math(_renderer, tokens, idx, _options, env):
    token = tokens[idx]
    if env.get("native_math", True):
        if result := _mathml(token.content, token.meta["display"]):
            return result
    return f'<code dir="ltr">{escape(token.meta["raw"])}</code>'


def report_math(markdown: MarkdownIt) -> None:
    # Markdown's escape rule would consume the opening brackets first.
    markdown.inline.ruler.before("escape", "report_math", _delimited_math)
    markdown.add_render_rule("report_math", _render_math)

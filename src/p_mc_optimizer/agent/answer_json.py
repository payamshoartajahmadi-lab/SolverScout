"""Strict model JSON with local recovery of unescaped, delimited TeX in final prose."""
import json
import re

from p_mc_optimizer.domain.models import strict_json_loads

from .contracts import Final
from .report_math import DELIMITERS, MAX_MATH_LENGTH

_LIMIT = 65536
# A JSON string boundary is never an escaped quote. Do not try to recover missing quotes.
_MARKDOWN = re.compile(r'"answer_markdown"\s*:\s*"((?:[^"\\]|\\.)*)"')
_ESCAPE = re.compile(r'\\(\\?[][()]|[A-Za-z]+|.)')
# Keep this deliberately narrow. In particular \frac, \right, \times and \beta
# would otherwise silently become JSON control characters during the second parse.
_COMMANDS = frozenset("""
    in notin le ge leq geq ne neq approx equiv pm times cdot div to rightarrow
    left right frac dfrac sqrt sum prod int min max arg lim sin cos tan log ln exp
    alpha beta gamma delta epsilon theta lambda mu nu pi rho sigma tau phi omega
    nabla partial infty forall exists mathbb mathrm text quad qquad
""".split())


def _escape_math(text: str) -> str | None:
    # Mixed slash runs and encoded backslashes can hide an extra delimiter.
    if re.search(r"\\{3}[][()]|\\u005[cC]", text):
        return None
    close = None
    pieces = []
    copied = start = 0
    for match in _ESCAPE.finditer(text):
        token = match[1]
        marker = "\\" + token[-1]
        if marker in DELIMITERS:
            if close:
                return None
            close = DELIMITERS[marker][0]
            start = match.end()
        elif marker in (r"\)", r"\]"):
            if close != marker or match.start() - start > MAX_MATH_LENGTH or not text[start:match.start()].strip():
                return None
            close = None
        elif not close or token not in _COMMANDS:
            if close and token[0] in "bfnrt" and len(token) > 1:
                return None  # Ambiguous control escape or unsupported TeX command.
            continue
        if token.startswith("\\"):
            continue  # This delimiter already has its JSON escape.
        pieces.extend((text[copied:match.start()], "\\"))
        copied = match.start()
    if close or not pieces:
        return None
    return "".join([*pieces, text[copied:]])


def parse_answer_json(raw: str) -> tuple[object, bool]:
    """Return the parsed response and whether JSON escaping was repaired locally."""
    try:
        return strict_json_loads(raw, limit=_LIMIT), False
    except json.JSONDecodeError as error:
        if not error.msg.startswith("Invalid \\escape"):
            raise
        field = _MARKDOWN.search(raw)
        if not field or not field.start(1) <= error.pos < field.end(1):
            raise
        fixed = _escape_math(field[1])
        if fixed is None:
            raise
        try:
            body = strict_json_loads(raw[:field.start(1)] + fixed + raw[field.end(1):], limit=_LIMIT)
            final = Final.model_validate(body)
            if any(ord(char) < 32 and char not in "\t\r\n" for char in final.answer_markdown):
                raise ValueError("Unexpected control character")
        except ValueError:
            # Keep the original diagnosis for feedback. No partial repair is admitted.
            raise error from None
        return body, True

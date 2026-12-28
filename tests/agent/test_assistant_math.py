"""Offline display tests. No solver or provider is needed for saved text."""
from streamlit.testing.v1 import AppTest

from p_mc_optimizer.agent.report import render_answer_markdown


def render(text):
    app = AppTest.from_string(
        "from p_mc_optimizer.ui.assistant_math import render_message\n"
        f"render_message({text!r})"
    ).run()
    assert not app.exception
    assert all(not element.proto.allow_html for element in app.markdown)
    return "\n".join(el.proto.body for el in app.get("html")), "\n".join(el.value for el in app.markdown)


def test_persian_answer_isolates_plain_expressions_and_keeps_code_literal():
    values = "(x,y)=(-1.3230×10⁻⁸, 2.8502×10⁻⁹)"
    html, typeset = render(f"پاسخ {values} است. خطای `INVALID_ASSISTANT_CONTENT` و نمونهٔ `\\(x^2\\)`.")
    assert f"\u2066{values}\u2069" in html
    assert "<code>INVALID_ASSISTANT_CONTENT</code>" in html
    assert r"<code>\(x^2\)</code>" in html and not typeset


def test_saved_narrative_and_dollar_math_are_typeset_without_modifying_exporter():
    text = r"""توضیح مسئله

مقدار \(x\approx-1.3230\times10^{-8}\) و $y^2$ است.

\[
x^2+10(1-\cos(2\pi x))
\]

$$f(0,0)=0$$"""
    before = render_answer_markdown(text)
    html, typeset = render(text)
    assert "توضیح مسئله" in html
    assert r"$x\approx-1.3230\times10^{-8}$" in typeset and "$y^2$" in typeset
    assert "$$\nx^2+10(1-\\cos(2\\pi x))\n$$" in typeset and "$$\nf(0,0)=0\n$$" in typeset
    assert "<math" not in html and "<code" not in html
    assert render_answer_markdown(text) == before


def test_no_active_content_in_mixed_math_and_markup():
    html, typeset = render(r"""متن <script>alert(1)</script> و ![تصویر](https://bad.test/tracker)

آزمایش $x$ و ![عکس](https://bad.test/tracker) و <img src=x> و [متن](javascript:alert)

\(\href{https://bad.test/}{x}\) و \(\def\loop{\loop}\loop\)

```text
\(x_1\)
```""")
    assert "<script" not in html and "<img" not in html and r"\(x_1\)" in html
    assert "tracker" not in html + typeset and "$x$" in typeset
    assert "<img" not in typeset and r"$\href" not in typeset and r"$\def" not in typeset
    assert "javascript:" not in typeset


def test_money_and_plain_prose_do_not_trigger_formula_conversion():
    html, typeset = render("دو هزینهٔ $5 و $10 متفاوت‌اند.")
    assert not typeset and "$5" in html and "$10" in html


def test_inequalities_and_nested_formulae_in_lists_and_tables():
    html, typeset = render(r"""- شرط \(0<x<5\)
- جواب $x=3$

| متغیر | مقدار |
| --- | --- |
| x | \(x^2\) |""")
    assert "$0\\lt x\\lt 5$" in typeset and "$x=3$" in typeset
    assert "|---|---|" in typeset and "$x^2$" in typeset and not html

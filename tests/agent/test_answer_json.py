"""Offline regression of the final response rejected by A4-LIVE-02."""
import hashlib
import json

import pytest

from p_mc_optimizer.agent.answer_json import parse_answer_json
from p_mc_optimizer.agent.report_math import MAX_MATH_LENGTH
from p_mc_optimizer.domain.models import strict_json_loads

# Exact assistant content, without the provider envelope, credentials or session details.
_L3 = (
    r'{"kind":"final","answer_type":"computed_result","answer_markdown":"صورت‌بندی اصلاح‌شده شامل کمینه‌سازی '
    r'\(f(x)=(x-3)^2+2\) برای متغیر حقیقی \(x\in[-10,1]\)، بدون قید دیگر، بود. با روش ثابت SLSQP (نسخهٔ SciPy '
    r'1.16.3)، از نقطهٔ آغاز \(x_0=0\) اجرا شد؛ حل‌گر پس از ۲ تکرار و ۴ ارزیابی تابع با وضعیت همگرایی متوقف '
    r'شد.\n\nجواب به‌دست‌آمده \(x=1\) و مقدار تابع \(f(1)=6\) است. بررسی مستقل تأیید کرد که این جواب در بازهٔ '
    r'تعیین‌شده مجاز است و مقدار تابع در آن برابر ۶ است. همچنین، چون برای هر \(x\in[-10,1]\) مقدار \(3-x\) '
    r'مثبت است و با افزایش \(x\) کاهش می‌یابد، \((x-3)^2\) در این بازه در \(x=1\) کمینه می‌شود؛ بنابراین جواب،'
    r' کمینهٔ سراسری این مسئله است. وضعیت حل‌گر به‌تنهایی بهینگی را اثبات نمی‌کرد؛ نتیجهٔ بهینگی از استدلال '
    r'ریاضی بالا به دست '
    r'می‌آید.","problem_ref":"4b9067b7-2f06-4398-b5e2-32f42e0cd1f1",'
    r'"result_refs":["89691a3f-f574-4020-a4c7-a0b0829f433a"],"verification_refs":["708cfec8-cb7e-4db8-9964-d2b2da18473f"],"source_refs":[]}'
)


def _final(text):
    return r'{"kind":"final","answer_type":"conceptual","answer_markdown":"' + text + '"}'


def test_saved_l3_only_repairs_tex_escaping():
    assert hashlib.sha256(_L3.encode()).hexdigest() == "be6f03dd617052615312ee63f456d9372415b836368411a5497710176242df04"
    with pytest.raises(json.JSONDecodeError) as failure:
        strict_json_loads(_L3)
    assert (failure.value.lineno, failure.value.colno) == (1, 104)
    body, repaired = parse_answer_json(_L3)
    assert repaired
    # Read the expected prose directly, preserving numbers, punctuation and references.
    prefix, rest = _L3.split('"answer_markdown":"')
    text, suffix = rest.split('","problem_ref"')
    expected = json.loads(prefix + '"problem_ref"' + suffix)
    assert body == {**expected, "answer_markdown": text.replace(r"\n", "\n")}
    assert parse_answer_json(json.dumps(body)) == (body, False)


@pytest.mark.parametrize(("text", "expected"), [
    (r'\(\frac{a}{b}\times\beta\)', r'\(\frac{a}{b}\times\beta\)'),
    (r'\\(a\in B\\)', r'\(a\in B\)'),
    (r'\\[x\]\n\(y\\)', "\\[x\\]\n\\(y\\)"),
    (r'\"quoted\" \u03C0 \[\sqrt{x} \\leq 5\]', r'"quoted" π \[\sqrt{x} \leq 5\]'),
    (r'abc\\def \(x\) \\(y\\)', r'abc\def \(x\) \(y\)'),
])
def test_only_single_unescaped_tex_in_math_is_changed(text, expected):
    body, repaired = parse_answer_json(_final(text))
    assert repaired and body["answer_markdown"] == expected


@pytest.mark.parametrize("text", [
    r'\\(x\\)', r'\\(\\frac{1}{2}\\)', r'\n\t\u0645\\alpha', r'\f\r\n',
])
def test_valid_json_is_always_preserved(text):
    raw = _final(text)
    assert parse_answer_json(raw) == (strict_json_loads(raw), False)


@pytest.mark.parametrize("text", [
    r'\q', r'\in', r'\(x\]', r'\)', r'\(', r'\(\)', r'\[ \]', r'\(x\[y\]\)',
    r'\\\(x\\\)', r'\(x\u005C)\)', r'\(x\f\)', r'\(x\u0000\)',
    r'\(x\) unmatched \[', r'bad \q \(x\)', r'\(x\) \q', r'\(\bogus\)', r'\(\q\)',
    r'\(\uZZZZ\)', r'\(' + 'x' * (MAX_MATH_LENGTH + 1) + r'\)',
])
def test_unbalanced_or_unrelated_escapes_are_not_recovered(text):
    with pytest.raises(json.JSONDecodeError):
        parse_answer_json(_final(text))


@pytest.mark.parametrize("raw", [
    r'{"kind":"final","answer_markdown":"\(x\)"}',  # missing answer_type
    r'{"kind":"ask_user","message_fa":"\(x\)"}',
    r'{"kind":"final","answer_type":"computed_result","answer_markdown":"\(x\)"}',
    r'{"answer_markdown":"\(x\)","kind":"final","answer_type":"conceptual","problem_ref":"\(z\)"}',
    r'{"answer_markdown":"\(x\)","kind":"final","answer_type":"conceptual","problem_ref":"bad\q"}',
    r'{"answer_markdown":"\(x\)","kind":"final","answer_type":"conceptual","source_refs":[NaN]}',
    _final(r'\(x\)')[:-1] + ',"kind":"final"}',
    _final(r'\(x\)')[:-1] + ',"answer_markdown":"override"}',
    _final(r'\(x\)') + ' trailing',
    _final(r'\(x\)')[:-1],
    _final(r'\(x\)') + ' ' * 65536,
])
def test_strict_envelope_and_schema_are_not_relaxed(raw):
    with pytest.raises(ValueError):
        parse_answer_json(raw)


def test_repair_cannot_bypass_byte_limit():
    raw = _final(r'پاسخ \(x\)')
    raw += " " * (65536 - len(raw.encode()))
    with pytest.raises(json.JSONDecodeError):
        parse_answer_json(raw)

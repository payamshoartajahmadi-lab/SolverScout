"""Verify that the agent HTML export formats the stored answer as inert HTML."""
from html import unescape
from html.parser import HTMLParser
import json

from p_mc_optimizer.agent.report import report_html
from p_mc_optimizer.agent.storage import dump


def report_snapshot(markdown):
    return {
        "job_id": "report-html-fixture",
        "status": "completed",
        "termination_reason": "final_answer",
        "narrative_origin": "llm",
        "answer_markdown": markdown,
        "final": {"kind": "final", "answer_type": "computed_result", "answer_markdown": markdown,
                  "problem_ref": "fixture-problem", "result_refs": ["fixture-result"]},
        "facts": {"selected": {"check": {"objective_values": [9]}}, "example": "<script>evidence</script>"},
        "usage": {"model_calls": 0},
    }


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.feed(html)

    def handle_starttag(self, tag, attributes):
        self.tags.append((tag, dict(attributes)))


def test_html_formats_saved_assignment_and_preserves_snapshot():
    markdown = """## تخصیص کارها

هزینهٔ کل **۹** است.

| کارگر | کار |
|---|---|
| A | job2 |
| B | job1 |
| C | job3 |

- بررسی قیود

1. خواندن داده

کد `x < y`.

```python
print("A", "job2")
```
"""
    report = report_snapshot(markdown)
    original = dump(report)
    html = report_html(report)
    assert dump(report) == original
    assert '<html lang="fa" dir="rtl">' in html
    assert "code, pre { direction: ltr; unicode-bidi: isolate; }" in html
    assert "<h2>تخصیص کارها</h2>" in html
    assert "<p>هزینهٔ کل <strong>۹</strong> است.</p>" in html
    assert "<table>" in html and "<th>کارگر</th>" in html
    for worker, job in (("A", "job2"), ("B", "job1"), ("C", "job3")):
        assert f"<tr>\n<td>{worker}</td>\n<td>{job}</td>\n</tr>" in html
    assert "<ul>\n<li>بررسی قیود</li>" in html and "<ol>\n<li>خواندن داده</li>" in html
    assert "<code>x &lt; y</code>" in html
    assert '<pre><code class="language-python">print(&quot;A&quot;, &quot;job2&quot;)' in html
    assert "<details><summary>شواهد و مصرف</summary>" in html
    escaped_evidence = html.split('<pre dir="ltr">', 1)[1].split("</pre>", 1)[0]
    assert "&lt;script&gt;" in escaped_evidence
    assert json.loads(unescape(escaped_evidence)) == {"facts": report["facts"], "usage": report["usage"]}


def test_html_disables_active_content_and_keeps_safe_links():
    markdown = """<script>alert(1)</script>

<img src="https://invalid.example/raw.png" onerror="alert(1)">

![نمودار <b>](https://invalid.example/remote.png)

[ناامن](javascript:alert%281%29)
[کدگذاری‌شده](JaVaScRiPt&colon;alert%281%29)
[داده](data:text/html;base64,PHNjcmlwdD4=)
[طرح ناشناخته](customscheme:test)
[منبع](https://example.test/article)
"""
    html = report_html(report_snapshot(markdown))
    tags = Elements(html).tags
    assert not ({"img", "script", "iframe", "object", "link"} & {tag for tag, _ in tags})
    assert not any(name.startswith("on") for _, attrs in tags for name in attrs)
    assert [attrs["href"] for tag, attrs in tags if tag == "a"] == ["https://example.test/article"]
    assert "نمودار &lt;b&gt;" in html and "remote.png" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert any(attrs.get("http-equiv") == "Content-Security-Policy" and "default-src 'none'" in attrs["content"]
               for tag, attrs in tags if tag == "meta")

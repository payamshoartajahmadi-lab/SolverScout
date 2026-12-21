# تحویل اصلاحات SolverScout Agent — University Demo

تاریخ بررسی ۵ دسامبر ۲۰۲۶ · نسخهٔ برنامه و بسته `2.2.0a1`

| مبنا و خروجی | مقدار |
|---|---|
| شاخه | `feature/single-agent-tools` |
| SHA شروع محلی و راه‌دور | `97a996886518fcb4af0fbc14025b436d9b39bc6c`، برابر مبنای سند |
| SHA کد آزموده‌شده و `MANIFEST.json` | `32ca6b854fac8b9e08bfd207b4244f07decf1413` |
| کامیت بعدی شاخه | همین گزارش تحویل روی کد آزموده‌شده ثبت شده است |
| محیط بررسی | macOS 27.0.1، arm64، Python 3.12.16، `local_process` |

READMEهای فارسی و انگلیسی معماری عامل مرکزی و شش ابزار آن را معرفی می‌کنند. شروع سریع مراحل تنظیم مدل سازگار با فراخوانی ابزار، انتخاب و ذخیرهٔ اجرای محلی، و مشاهدهٔ گزارش را پوشش می‌دهد. نسخهٔ قبلی `2.1.0rc3` طبق مقایسهٔ نسخهٔ Python از هدف کوچک‌تر بود. نسخهٔ اجرایی و metadata نصب با `2.2.0a1` تطبیق داده شدند. پیش‌فرض محیط Python تغییری نکرد.

## نتیجهٔ آزمون همین نسخه

| بررسی | نتیجه |
|---|---|
| آزمون‌های هدفمند یکپارچهٔ زیر | **PASS** · ۴۱ موفق، صفر شکست و صفر آزمون کنارگذاشته‌شده در این فرمان |
| بازخورد ارجاع | **PASS** · مسیر فیلد و نوع مجاز به درخواست بعدی مدل آزمایشی رسید. ارجاع کار دیگر رد شد و پیشنهادها به انواع مجاز همان کار محدود شدند. |
| خطای Python | **PASS** · نوع و خط `NameError`، `ImportError` و `SyntaxError`، نتیجهٔ `partial`، خطای ساختاری `emit_result`، لغو و پایان مهلت بررسی شدند. محتوای آزمایشیِ خصوصی فایل به پیام مدل نرسید. |
| HTML و بازنمایی A4 تاریخی | **PASS** · جدول واقعی، هزینهٔ ۹، RTL، کد LTR و شواهد JSON بازشدنی در Chromium آفلاین تأیید شدند. آزمون محتوای نامعتبر شامل HTML خام، اسکریپت، event handler، تصویر راه‌دور و پیوند `javascript:` موفق شد. |
| ZIP و metadata | **PASS** · ۴۳۴ فایل فهرست‌شده از جمله راهنماها و lockها با کامیت تطبیق داشتند. برای پنج پیوند داخلی پرامپت، محتوای مقصد ثبت‌شده با عضو ZIP تطبیق داده شد. checksum و `--version` از کد استخراج‌شده تأیید شدند. |
| اجرای واقعی مدل و آزمون اتصال API | **NOT_TESTED** · صفر تماس واقعی و صفر آزمون اتصال در این مأموریت |
| Windows، اجرای واقعی کانتینر و نصب تمیز | **NOT_TESTED** · بررسی این مرحله روی venv موجود macOS انجام شد. |

```sh
.venv/bin/python -m pytest -q \
  tests/agent/test_final_reference_feedback.py tests/agent/test_python_diagnostics.py \
  tests/agent/test_report_html.py tests/agent/test_a4_alias_workflow.py \
  tests/agent/test_python_export_helper.py tests/agent/test_local_workflow.py \
  tests/agent/test_local_runner.py tests/agent/test_data.py \
  tests/agent/test_engine.py tests/agent/test_recovery.py
```

رگرسیون‌های A4 با انتقال آزمایشی مدل و محاسبهٔ واقعی محلی اجرا شدند. هر تست اصلی CSV در `test_a4_alias_workflow.py` و `test_local_workflow.py` یک ارزیابی معلومِ بررسی مستقل ثبت کرد. شمار ارزیابی‌های درون کد Python و جمع ارزیابی همهٔ تست‌ها اندازه‌گیری نشدند. setup کامل و smoke عددی ۱۰۰۲ ارزیابی آن اجرا نشدند.

### نمونه‌های رسیده به مدل آزمایشی

- `INVALID_REFERENCE` در `source_refs[0]`، نوع مجاز `source` و فهرست مجاز `[]`. راهنمای ارسالی از مدل خواست `source_refs` را خالی بگذارد و فایل ورودی را از `data_refs` و سوابق اجرای ابزار پیگیری کند.
- `PYTHON_CHILD_FAILED` با diagnostic برابر `{"error_type":"ImportError","line":9,"message":"Python could not resolve this import."}`. پیام ثابت از traceback یا متن exception چیزی کپی نکرد.

## فایل‌های تحویل محلی

- `dist/university-demo-2.2.0a1/p_mc_optimizer-2.2.0a1.zip`
- `dist/university-demo-2.2.0a1/p_mc_optimizer-2.2.0a1.zip.sha256`
- `dist/university-demo-2.2.0a1/A4-stored-report.html`

ZIP با `./scripts/package.sh --output dist/university-demo-2.2.0a1` ساخته شد. SHA-256 بسته برابر `7e4422849212ce1e0f4de290c7ca1dd1ebc270badc8a23ec264fad4e96a6f331` است.

نمونهٔ HTML از snapshot اصلی A4 با شناسهٔ `be40f66e-cce6-43c6-bc94-225428d0751b` به‌صورت فقط‌خواندنی ساخته شد. حل‌گر در زمان بازنمایی اجرا نشد. جدول، تخصیص `A→job2`، `B→job1`، `C→job3` و هزینهٔ ۹ را نشان داد. Chromium هیچ درخواست خارجی ثبت نکرد. SHA-256 دادهٔ خوانده‌شده پیش و پس از بازنمایی `39ef2f25b7e5a78a4e8b70e8a7437c69f6c8bb4a471148266e5edddb2b523ecb` بود.

[گزارش نمایش قبلی](UNIVERSITY_DEMO_RESULTS_FA.md) شواهد تاریخی A1 با ۵ تماس، A3 با ۴ تماس، A4 موفق با ۵ تماس و دو بار شکست A4 با مجموع ۱۲ تماس را حفظ می‌کند. آن پنج کار و ۲۵ آزمون آفلاین تاریخی جدا از آزمون‌های این تحویل‌اند.

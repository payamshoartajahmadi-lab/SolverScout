# شواهد قابل انتشار P3.1

نسخهٔ کد آزموده‌شده f024400e3fe22ab685363dd5b9446ffa420b174e و شاخهٔ fix/p3-1-advisor-evidence است. کمپین اول روی ccb01f65628513927040cb5378bd5582901b24a4 با وضعیت FAIL پایان یافت. پذیرش مجدد، A و B و C و همهٔ ۹ معیار را در همان دامنهٔ مصوب گذراند و برای بازبینی مستقل آماده است. تأیید نهایی بازبین هنوز ثبت نشده است.

[گزارش اصلی فارسی](../../P3_1_ACCEPTANCE_FA.md) · [جدول پذیرش](acceptance.csv) · [خلاصهٔ ماشینی](summary.json)

## راهنمای شواهد

| موضوع | فایل و کاربرد |
|---|---|
| هویت و طرح مصوب | [طرح قیمت‌دار فریز‌شده](campaign/frozen-plan.json)، [پیش‌پرواز](pre-run-plan.json) و [تأیید ثبت‌شده](approval.json) |
| مصرف واقعی | [دفتر ۸ ارسال و پاسخ](campaign/dispatches.jsonl)، [خلاصهٔ خام ابزار](campaign/summary.json) و [خلاصهٔ نهایی](summary.json) |
| A · صلاحیت و انتخاب | [چهار تنظیم و صلاحیت](campaign/A-qualification.json)، [گزارش JSON](campaign/A-report.json) و [HTML اصلی](campaign/A-report.html). ۹ پایلوت و یک اجرای اصلی، منشأ بهترین نقطه، جهت و بازحساب و شناسهٔ پیکربندی واقعی در گزارش ثبت شده‌اند. |
| B · LP و بررسی مستقل | [مدل قبل از تأیید](campaign/B-before-review.json)، [تأیید همان مدل](B-human-approval.json)، [کنترل ابزار](B-tool-control.json)، [JSON اصلی](campaign/B-report.json) و [HTML اصلی](campaign/B-report.html) |
| C · مشاهدهٔ تاریخچه بدون مصرف | [تطبیق ۶۱ جدول و ۴۶ فایل](C-history/C-history.json)، [گزارش مرورگر](C-history/C-browser.json)، [تصویر A](C-history/C-history-A.png)، [شناسهٔ تنظیم A](C-history/C-history-A-identity.png) و [تصویر B و ایراد ظاهری LaTeX](C-history/C-history-B.png) |
| نصب دقیق نسخه | [نصب و شروع/توقف](install-exact/install-verification.json)، [تطبیق منبع نصب‌شده](install-exact/installed-source-proof.json)، [کنترل آرشیو](install-exact/archive-verification.json)، [لاگ نصب](install-exact/clean-install.log) و [تصویر اجرای اول](install-exact/ui-cycle-1.png) و [دوم](install-exact/ui-cycle-2.png) |
| رگرسیون آفلاین | [JUnit نهایی](references/regression.xml) با ۱۳۹۳ PASS، ۴ SKIP، صفر FAIL و [گزارش کنسول](fix/tests/regression.log) که ۱ DESELECTED را هم ثبت می‌کند. [خلاصهٔ اصلاح](references/fix-summary.json) مربوط به پوشهٔ اصلی شواهد اصلاح است؛ مسیرهای نسبی آن در [fix/](fix/) و آزمون‌های مخزن موجودند. |
| بازنمایش F02 | [شاهد خواندن دوبارهٔ گزارش تاریخی](reference-replay/replay-result.json) که هش ۱۴ فایل و گزارش‌های مشتق را با صفر ارزیابی، حل و ارسال تازه تطبیق می‌دهد. |
| اصلاح محدود | [نمایش قبل](fix/evidence/advisor-baseline-exact.json)، [نمایش بعد](fix/evidence/advisor-fixed-exact.json)، [تست‌های runner قبل](fix/evidence/runner-before.log) و [بعد](fix/evidence/runner-after.log)، [تطبیق دو طرح](fix/plans/plan-comparison.json). پاسخ‌های واقعی اول در [شاهد کمپین اول](prior/advisor-attempts.json) و [fixture رگرسیون](../../../../tests/fixtures/p31_advisor_recorded_responses.json) نگهداری شده‌اند. اجرای MockTransport برای بازتولید قرارداد است و کمپین دوم شواهد واقعی مستقل دارد. |
| شکست قبلی و حفظ مصرف | [گزارش اول](prior/P3_1_ACCEPTANCE_FA.md)، [خلاصهٔ FAIL](prior/summary.json)، [دفتر دو ارسال واقعی](prior/campaign/dispatches.jsonl)، [تشخیص آفلاین](prior/offline-failure-diagnosis.json)، [خطای ابزار ثبت‌شده](prior/runner-failure.txt) و [کنترل تمامیت](integrity.json). |

## اصالت و حدود انتشار

[manifest.json](manifest.json) برای هر فایل، شناسهٔ کمپین منبع و مسیر نسبی، SHA-256 بایت‌های منبع ثبت‌شده در بستهٔ محلی، SHA-256 بایت‌های منتشرشده و نوع بازنمایی را مشخص می‌کند. پیش از تهیهٔ هر فایل، هش بایت‌های منبع با فهرست محلی تطبیق داده شد. شواهد اصلی و نسخه‌های پشتیبان خصوصی و سه آرشیو قبلی دست‌نخورده هستند.

دفترهای ارسال، طرح‌های مصوب، HTMLهای واقعی A و B، JSON واقعی B، JSON صلاحیت، مدل پیش از تأیید B، خلاصه‌های دو کمپین و ماتریس پذیرش به‌صورت بایت‌به‌بایت از شواهد اصلی حفظ شده‌اند. نسخه‌های عمومی JSON گزارش A هر دو کمپین تنها در شناسه‌های داخلی پروفایل و شناسه‌های پیگیری سرویس پالایش شده‌اند. هش اصلی آرشیو A در manifest و original_report_and_dispatch_hashes گزارش C محفوظ است. هش‌های درون‌گزارشی بایت‌های اصلی را توصیف می‌کنند و با هش نسخهٔ عمومی مشتق یکسان فرض نمی‌شوند.

متن خام تأیید کاربر حذف شده است؛ وجود تأیید صریح، زمان، هش و دامنهٔ مصوب و هویت مدل B ثبت شده‌اند. مسیرهای محلی و نام میزبان در گزارش‌های JUnit پالایش شده‌اند و نام همهٔ آزمون‌ها، نتیجه و زمان‌ها حفظ شده‌اند. فهرست ثابت هش تک‌فایل‌های نصب برای کاهش حجم در کپی عمومی خلاصه شده و هش آرشیو نصب و شمار ۱۱۶۰ فایل تأییدشده در دسترس است. در اسکریپت مستند بازنمایش C، تنها مسیر import اختصاصی Playwright به import عمومی تبدیل شده؛ همان مسیر عمومی روی مخزن دوباره اجرا نشده است. اصل اسکریپت و هش آن در شواهد محلی حفظ شده‌اند.

شواهد موجود برای بازبینی کد و تحلیل قراردادهای داده و سناریوها هستند. پایگاه دادهٔ خام، کلیدها، دادهٔ پروفایل خصوصی، پاسخ خصوصی گفتگو، فایل‌های کاربری و نسخه‌های پشتیبان خصوصی در شاخهٔ عمومی قرار ندارند. دو اجرای قبلی حفظ شده‌اند. محدودیت نمایش LaTeX در رابط B در تصویر واقعی و گزارش اصلی ثبت شده است.

برای بررسی فایل‌های منتشرشده، از دایرکتوری همین فایل استفاده کنید.

```sh
shasum -a 256 -c SHA256SUMS
```

[هش فایل‌های منتشرشده](SHA256SUMS) شامل manifest و همین راهنما و دستور Git برای حفظ بایت‌ها در checkout است.

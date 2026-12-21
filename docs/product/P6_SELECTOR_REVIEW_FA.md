# P6 | انتخاب‌گر مبتنی بر شواهد

**وضعیت نرم‌افزاری: P6 — READY_FOR_REVIEW**

**آموزش روی دادهٔ واقعی: BLOCKED** · **فعال‌سازی خودکار: BLOCKED**

هر ۱۱ کنترل پذیرش نرم‌افزاری سند P6 با دادهٔ مصنوعی، بازخوانی شواهد ثابت یا بازپخش کنترل‌شده اجرا شد. هیچ مدل آموزش‌دیدهٔ واقعی برای نصب یا پیشنهاد عملی موجود نیست. در نصب فعلی، انتخاب‌گر در حالت مشاهده قرار دارد و مسیر معتبر P5 ادامه می‌یابد.

## ۱. هویت و محدوده

| مورد | مقدار |
|---|---|
| شاخه | `product/p6-evidence-selector` |
| مبنای تأییدشدهٔ P5 | `47f12b157b06b4f6c49c0d32f252999a00fc045a` |
| SHA کد آزموده‌شده | `f474a629a959c07c666026c744b648b09218ea0a` |
| مرجع ثابت R1–R4 | `edf02e1a298cdcc9b0a9df183772c7fecd1b2b79` |
| SHA-256 سند توسعه | `0fea059cf60f0bd8b324aa533271cb8c9f7e4a69b46cae8ee75e759184c4385f` |
| زمان قطع داده، UTC | `2026-12-20T09:32:30.151151+00:00` |
| حالت محصول | `observe` یا `off` |
| نسخهٔ سیاست محصول | `selector_observe.v1` |

توسعه از مبنای مصوب P5 آغاز شد. نسخهٔ مرجع پژوهش در checkout مستقل خوانده شد. برنامهٔ محدودیت‌ها پیش از بازتولید ثبت شده است. شواهد تاریخی P4 و P5، قراردادهای پژوهشی، معیارهای عددی، بذرها و حل‌گرها حفظ شدند. [برنامهٔ آغاز](evidence/p6_evidence_selector/initial-plan.json) · [گزارش P4](P4_SELECTION_EVALUATION_FA.md) · [گزارش P5](P5_REVIEW_FA.md)

## ۲. تصمیم مربوط به دادهٔ واقعی

بازخوانی دقیق `handoff/eligibility.json` مصوب P4 برای هر دو بودجهٔ ۱۰٬۰۰۰ و ۲۰٬۰۰۰، وضعیت `BLOCKED` و `training_allowed=false` را تأیید کرد. ماتریس واقعی، metadata، manifest، references و runner دارای منشأ احرازشده، SHA تولیدکننده، مسیر صریح ELA و مجوز آموزش در آن بسته غایب‌اند. `authorization_sha256` و `training_index` تهی هستند. Gate 2 علمی و هزینهٔ قابل مقایسهٔ آنلاین هنوز `NOT_EVALUATED` است.

اسکریپت intake روی همین بسته با کد خروج ۲ و علت `P4_TRAINING_BLOCKED` خاتمه یافت. علت‌های مستقل `AUTHORIZATION_REQUIRED` و `TRAINING_INDEX_REQUIRED` نیز ثبت شدند. مجموعهٔ آموزش واقعی، نگاشت واقعی پیکربندی‌ها و مدل قابل نصب وجود ندارند. برای هر دو بودجه شمار سطرهای مجاز محصول صفر است. شواهد خصوصی تاریخچه وارد ویژگی، آموزش یا بستهٔ انتشار نشدند. [manifest](evidence/p6_evidence_selector/observed-blocked/model_manifest.json) · [exclusions](evidence/p6_evidence_selector/observed-blocked/exclusions.csv) · [coverage](evidence/p6_evidence_selector/observed-blocked/coverage.csv) · [نگاشت](evidence/p6_evidence_selector/observed-blocked/version_mapping.json)

## ۳. پیاده‌سازی

### دریافت آفلاین و بازتولید

- `scripts/p6_selector_training.py` مسیرهای observed و synthetic-contract را صریح می‌پذیرد. هویت checkout پژوهشی، منشأ P4، هش و طول فایل‌ها، مجوز، دامنه و زمان قطع بررسی می‌شوند. اعتبارسنج R1 ثابت فقط روی رکوردهای ذخیره‌شده فراخوانی می‌شود. کلید run و fold، هویت ریاضی مسئله، منشأ سطر و نسخهٔ پروفایل نگهداری می‌شوند. منبع تکراری یک‌بار شمرده می‌شود و تناقض یا نشت مسئله موجب رد می‌شود.
- `selector/knn.py` بازتولید مستقل سیاست kNN پژوهشی با شش ویژگی مشخص سند را عرضه می‌کند. میانهٔ بذرها، حذف ستون کاملاً مفقود، جایگزینی میانهٔ آموزش، حذف ستون ثابت، استانداردسازی جمعیت، فاصلهٔ اقلیدسی مجذور و قواعد تساوی R3 در هر fold حفظ شده‌اند.
- `selector/product.py` سیاست محافظه‌کارانهٔ نسخه‌دار محصول را اجرا می‌کند. گزینه‌های مقایسه تنها کارت‌های metered و qualified در مجموعهٔ مجاز P5 با هویت کامل پیاده‌سازی، `config_id`، `catalog_hash`، نسخه و پارامتر مؤثرند. سابقهٔ جمعیت ۳۰ برای جمعیت ۴۰ به کار نمی‌رود. بُعد، محیط، ارزیاب، جهت، FE و زمان کل و باقی‌مانده باید دقیقاً قابل مقایسه باشند. امتیاز از سه مسئلهٔ مستقل با حداقل دو گزینهٔ مشترک محاسبه می‌شود. گزینهٔ فاقد شاهد با NO_HISTORY دیده می‌شود؛ دادهٔ ناقص به امتیاز صفر تبدیل نمی‌شود.
- `selector/artifacts.py` اشاره‌گر نسخه و SHA-256 manifest را به همراه مجوز، نگاشت، snapshot Catalog، گروه‌های بذر و index یک fold ثابت اعتبارسنجی می‌کند. آثار مصنوعی قابل بارگذاری محصول نیستند. خروجی پژوهشی `training_folds.json` برای بازخوانی LOFO ساخته شده است.

برای تهیهٔ بستهٔ مشاهده‌ای آینده، علاوه بر مجوز و index معتبر P4، نگاشت بازبینی‌شدهٔ `selector_mapping.v1` و شاهد جداگانهٔ دارای مجوز، هش و تاریخ برای هزینهٔ پیش از تصمیم لازم است. قرارداد R1 ثابت، timestamp هر run و دفتر کامل زمان و FE در لحظهٔ انتخاب را ندارد. هزینهٔ پایانی اجرا برای استنتاج هزینهٔ قابل مقایسهٔ انتخاب کافی نیست. اسکریپت قرارداد سریال‌سازی یک بستهٔ خصوصی را با دادهٔ مصنوعی و loader mock آزموده است. بارگذاری قرارداد کامل نیز در دایرکتوری موقت با کارت mock-qualified و mock محدود به بررسی مجوز آزموده شد. خارج از mock، همان نمونه رد شد. هیچ‌یک به‌عنوان دادهٔ واقعی، مدل واقعی یا مجوز علمی عرضه نمی‌شود. [کنترل قرارداد](evidence/p6_evidence_selector/controls/training_probes/candidate_wire_contract/control.json) · [آزمون هسته](../../tests/test_p6_selector_core.py) · [نگاشت و الزام‌های دفتر هزینه](evidence/p6_evidence_selector/observed-blocked/version_mapping.json)

### اتصال به عامل و گزارش

`selector_observation.py` پس از ثبت تصمیم پیش از حل P5 و پیش از اعزام، یک مشاهدهٔ جدا ثبت می‌کند. پروفایل موجود همان job، نسخهٔ مسئله، هش فایل تاریخچه، دو مرحلهٔ نمونه‌گیری و مصرف ۸+۴۹۲ FE از رکوردهای موجود بررسی می‌شوند. استخراج ویژگی یا نمونه‌گیری تازه به واسطهٔ انتخاب‌گر انجام نمی‌شود. محدودیت‌های P5 هم‌چنان در همان مسیر فعلی کنترل می‌شوند. رکورد انتخاب‌گر به ورودی مدل زبانی افزوده نمی‌شود. مسیر عامل با کارت‌های Catalog از کنترل هویت مشترک `catalog/selection_binding.py` استفاده می‌کند. جریان قدیمی Catalog که رکورد تصمیم P5 ندارد مطابق قرارداد قبلی کار می‌کند.

`selector_records.py` مشاهدهٔ پیش از حل را به تصمیم P5، نسخهٔ صورت‌بندی، هش سیاست و پروفایل، مدل و مجموعهٔ آموزش، گزینه‌ها، همسایه‌ها، امتیازها و علت خودداری متصل می‌کند. اجرا و بررسی مستقل در رکوردهای نتیجهٔ جدا با ارجاع و هش تصمیم و نامزد پیوند می‌خورند. بازخوانی گزارش تاریخی به مدل انتخاب‌گر وابستگی ندارد. زمان استنتاج و زمان وارسی/مشاهده در خود رکورد ثبت می‌شوند؛ سهم بودجهٔ P5 از سربار این مشاهده محافظت می‌شود.

گزارش JSON، HTML و نمای نتیجهٔ Streamlit از رکورد ذخیره‌شده استفاده می‌کنند. روش پیشنهادی، انتخاب P5، اجرای پیوندخورده، بررسی مستقل و علت اختلاف در صورت وجود نمایش داده می‌شوند. فاصلهٔ همسایه‌ها و پشیمانی نرمال‌شده با معنی عددی خود نمایش داده می‌شوند. [نمونهٔ JSON](evidence/p6_evidence_selector/controls/P6-11-observed-fixture/report.json) · [HTML همان کار](evidence/p6_evidence_selector/controls/P6-11-observed-fixture/report.html) · [نمای UI آزموده‌شده](evidence/p6_evidence_selector/controls/P6-11-observed-fixture/ui-selector.html)

## ۴. نتایج بازتولید عددی آفلاین

داده‌های E2 و F از fixture ثابت P4/R4 با تطبیق هش ورودی خوانده شدند. اعداد زیر حاصل تحلیل رکوردهای مصنوعی‌اند. هر تصمیم شامل ویژگی‌های فعال، جایگزینی‌ها، همسایه‌ها و فاصله‌ها، امتیاز، مقدار دقیق و تساوی است. مقایسه ردیف‌به‌ردیف انجام شد.

| داده | بودجه | سطرهای منبع | fold | تصمیم مطابق R3 | مغایرت |
|---|---:|---:|---:|---:|---:|
| E2 | ۱۰٬۰۰۰ | ۱۴۴۰ | ۴ | ۳۶۰/۳۶۰ | ۰ |
| E2 | ۲۰٬۰۰۰ | ۱۴۴۰ | ۴ | ۳۶۰/۳۶۰ | ۰ |
| F | ۱۰٬۰۰۰ | ۱۴۴۰ | ۴ | ۳۶۰/۳۶۰ | ۰ |
| F | ۲۰٬۰۰۰ | ۱۴۴۰ | ۴ | ۳۶۰/۳۶۰ | ۰ |

در هر fixture، هر یک از ۸ تقسیم شامل ۲۷ مسئلهٔ آموزشی و ۹ مسئلهٔ آزمون با ۱۰ بذر است. مجموع index هر fixture برابر ۸۶۴۰ ارجاع آموزشی در foldهای مستقل است. هر بذر و هر نام روش رکورد منبع خودش را دارد. قرار دادن NR دیگری روی سطر آزمون انتخاب‌شده، هش آموزش و کل تصمیم پیش از حل را ثابت گذاشت. [تطبیق E2](evidence/p6_evidence_selector/synthetic-E2/r3_row_comparison.csv) · [تطبیق F](evidence/p6_evidence_selector/synthetic-F/r3_row_comparison.csv) · [index E2](evidence/p6_evidence_selector/synthetic-E2/synthetic_index.csv) · [foldها](evidence/p6_evidence_selector/synthetic-E2/training_folds.json) · [کنترل نشت](evidence/p6_evidence_selector/synthetic-E2/leakage_control.json)

در نمونهٔ بخش ۴ سند، امتیازهای دقیق و ترتیب زیر به دست آمدند.

| تنظیم مجاز | امتیاز | تعداد همسایه | رتبه |
|---|---:|---:|---:|
| DE | ۳/۲۰ = ۰٫۱۵ | ۳ | ۱ |
| ABC | ۱/۵ = ۰٫۲۰ | ۳ | ۲ |
| PSO | ۱/۴ = ۰٫۲۵ | ۳ | ۳ |

با حذف DE از گزینه‌های واجد شرایط، ABC با همان امتیاز ۰٫۲۰ جلو افتاد. این مثال شامل ورودی سه گروه و ارجاع هر سطر پشتیبان است. [خروجی کنترل مثال](evidence/p6_evidence_selector/controls/example-three-neighbors.json)

در نمونهٔ F، Gate 1 در هر دو بودجه PASS و Gate 2 شبیه‌سازی‌شده، هم در محاسبهٔ خام و هم با Holm، FAIL است. نتیجهٔ علمی رسمی `NOT_EVALUATED` و فعال‌سازی `BLOCKED` باقی ماندند. در E2 و F تعداد تنظیم‌های دارای نگاشت واقعی صفر است. برای ادعای برتری یک سیاست بر P5 در هزینهٔ برابر، دادهٔ واقعی مجاز و شواهد هزینهٔ متناظر لازم است. [activation F](evidence/p6_evidence_selector/synthetic-F/activation.json) · [activation observed](evidence/p6_evidence_selector/observed-blocked/activation.json) · [شواهد آماری ثابت P4](P4_SELECTION_EVALUATION_FA.md)

## ۵. بازپخش مشاهده و مصرف

در چهار مسیر بازپخش، یک job مصنوعی با تنظیم DE و جمعیت ۳۰، بذر ۱۴۰۵ و رزرو ۵۰۱ FE برای حل از مسیر عامل و قرارداد P5 عبور کرد. یکی از مسیرها پیشنهاد مصنوعی تنظیم جمعیت ۴۰ را ثبت کرد. نتیجهٔ fixture و بررسی مستقل متصل به همان run بودند. مسیر خراب به خودداری با علت `SELECTOR_EVIDENCE_UNAVAILABLE` رسید.

| دفتر mock هر مسیر | off | مشاهده بدون داده | مشاهده با پیشنهاد مصنوعی | مشاهدهٔ خراب |
|---|---:|---:|---:|---:|
| فراخوانی‌های fixture مدل | ۶ | ۶ | ۶ | ۶ |
| ابزار | ۵ | ۵ | ۵ | ۵ |
| FE ثبت‌شدهٔ fixture پروفایل/حل/بررسی | ۵۰۰/۵۰۰/۱ | ۵۰۰/۵۰۰/۱ | ۵۰۰/۵۰۰/۱ | ۵۰۰/۵۰۰/۱ |
| بذر و تنظیم اجرا | یکسان | یکسان | یکسان | یکسان |
| مقدار هدف بررسی‌شده در fixture | −۱ | −۱ | −۱ | −۱ |

این دفتر آزمایشی از mockهای مسیر P2/P5 ساخته شده و مصرف واقعی هر چهار بازپخش صفر است. انتخاب‌گر در مسیر بدون داده با پروفایل معتبر `NO_AUTHORIZED_TRAINING_DATA` گزارش داد. در مسیر پیشنهاد مصنوعی، نتیجهٔ P5 با `OBSERVATION_MODE_P5_ROUTE_PRESERVED` پیوند خورد و بازخوانی پس از شروع مجدد JSON و HTML را ثابت نگه داشت. [مقایسهٔ دفترها](evidence/p6_evidence_selector/controls/replay-comparison.json) · [تصمیم و نتیجهٔ پیوندخورده](evidence/p6_evidence_selector/controls/selector_decision.json) · [خودداری](evidence/p6_evidence_selector/controls/selector-abstention.json) · [خرابی](evidence/p6_evidence_selector/controls/selector-corruption.json)

| مصرف واقعی این فاز | مقدار |
|---|---:|
| تماس API مدل | ۰ |
| اجرای حل‌گر واقعی | ۰ |
| ارزیابی تازهٔ تابع هدف | ۰ |
| نمونهٔ تازهٔ پروفایل محصول | ۰ |
| اجرای Performance Matrix | ۰ |

## ۶. ماتریس پذیرش

| معیار | نتیجهٔ نرم‌افزاری | شاهد |
|---|---|---|
| P6-01 | PASS | نبود مجوز، ورودی با هش تغییرکرده و جمعیت ۴۰ به جای ۳۰ رد شدند. [شواهد منفی](evidence/p6_evidence_selector/controls/training_probes/) |
| P6-02 | PASS | مرجع تکراری یک‌بار شمرده شد؛ فایل تغییرنام‌یافته همان هش و تصمیم داشت؛ اشتراک هویت ریاضی بین foldها رد شد. [کنترل تکرار](evidence/p6_evidence_selector/controls/training_probes/duplicate_reference/control.json) · [تغییر نام](evidence/p6_evidence_selector/controls/training_probes/renamed_source/control.json) · [نشت](evidence/p6_evidence_selector/controls/training_probes/equivalent_hash/control.json) |
| P6-03 | PASS | ویژگی، هش آموزش، فاصله، امتیاز و تصمیم با تغییر نتیجهٔ پنهان آزمون ثابت ماندند. [قبل و بعد](evidence/p6_evidence_selector/synthetic-E2/leakage_control.json) |
| P6-04 | PASS | ۷۲۰/۷۲۰ E2 و ۷۲۰/۷۲۰ F با مرجع R3 منطبق بودند. [E2](evidence/p6_evidence_selector/synthetic-E2/r3_row_comparison.csv) · [F](evidence/p6_evidence_selector/synthetic-F/r3_row_comparison.csv) |
| P6-05 | PASS | ترتیب DE، ABC، PSO و پس از حذف DE ترتیب ABC، PSO ثبت شد. [مثال](evidence/p6_evidence_selector/controls/example-three-neighbors.json) |
| P6-06 | PASS | آزمون هستهٔ روش دقیق و درخواست صریح، guardهای P5 و replay انتخاب کاربر با دو تنظیم، FE و سازگاری را حفظ کردند. [بازپخش](evidence/p6_evidence_selector/controls/replay-comparison.json) · [تست‌ها](evidence/p6_evidence_selector/final-pytest.xml) |
| P6-07 | PASS | تک‌روش، بودجه یا بُعد نامشاهد، پروفایل قدیمی و محیط یا زمان ناسازگار، خودداری ثبت کردند. [کنترل‌ها](evidence/p6_evidence_selector/controls/abstention-controls.json) |
| P6-08 | PASS | چهار بازپخش با روش، بذر، تخصیص و دفتر یکسان؛ مصرف واقعی صفر. [دفتر](evidence/p6_evidence_selector/controls/replay-comparison.json) |
| P6-09 | PASS | نبود تأیید علمی و کنترل منفی F در هر دو بودجه، فعال‌سازی را مسدود کردند. [activation](evidence/p6_evidence_selector/observed-blocked/activation.json) |
| P6-10 | PASS | خرابی هش نسخه، بازگشت به pointer سالم در fixture دارای mock مجوز، خاموشی برای کارهای تازه و بازخوانی تاریخچه آزموده شدند. [تست‌ها](evidence/p6_evidence_selector/final-pytest.xml) · [رکورد خرابی](evidence/p6_evidence_selector/controls/selector-corruption.json) |
| P6-11 | PASS | رکوردهای یکسان در JSON، HTML و AppTest نمای واقعی Streamlit برای پیشنهاد مصنوعی و خودداری. [پیشنهاد](evidence/p6_evidence_selector/controls/P6-11-observed-fixture/) · [خودداری](evidence/p6_evidence_selector/controls/P6-11-abstained-fixture/) |

۱۱/۱۱، با صفر شکست نرم‌افزاری. آموزش مشاهده‌شده و پذیرش علمی مستقل مسدود و ارزیابی‌نشده باقی مانده‌اند. [CSV](evidence/p6_evidence_selector/acceptance.csv) · [خلاصهٔ ماشین‌خوان](evidence/p6_evidence_selector/summary.json)

## ۷. آزمون‌های اجراشده و بازتولید

نسخهٔ کد پس از آزمون‌های توسعه فریز شد و همهٔ کنترل‌های زیر روی checkout پاک همان SHA اجرا شدند. نصب محلی Python 3.12.16 با وابستگی‌های قبلی استفاده شد.

| مجموعه | نتیجه | زمان |
|---|---:|---:|
| هستهٔ P6 | ۱۷ PASS | داخل اجرای مشترک |
| intake و کنترل‌های پژوهشی P6 | ۱۰ PASS | داخل اجرای مشترک |
| بازپخش عامل P6 و ثبت/گزارش P6 | ۷ PASS | داخل اجرای مشترک |
| رگرسیون مرتبط P1/P2/P3.1/P5 با mock یا رکورد ذخیره‌شده | ۱۰۲ PASS | داخل اجرای مشترک |
| آزمون‌های قرارداد و تحلیل P4 | ۱۹ PASS | داخل اجرای مشترک |
| مجموع checkout محصول | ۱۵۵ PASS، صفر FAIL/skip | ۳۰٫۲۴ ثانیه |
| آزمون‌های اعتبارسنج، baseline، سیاست آفلاین و آمار R1–R4 در checkout ثابت | ۱۳۳ PASS، صفر FAIL/skip | ۳۳٫۶۴ ثانیه |
| CLI E2 و F | دو COMPLETE، هرکدام خروج ۰ | دو تحلیل مصنوعی |
| CLI observed | BLOCKED، خروج ۲ مورد انتظار | محدودیت P4 |

رگرسیون عددی کامل محصول برای P6 با الزام صفر حل و FE تازه اجرا نشده است (`NOT_RUN`). شاهد رگرسیون کامل قبلی P5، ۱۴۵۷ PASS، ۴ skip و یک آزمون زنده deselected، در همان گزارش تاریخی محفوظ است. [لاگ محصول](evidence/p6_evidence_selector/final-pytest.log) · [JUnit محصول](evidence/p6_evidence_selector/final-pytest.xml) · [لاگ R4](evidence/p6_evidence_selector/frozen-r4-pytest.log) · [JUnit R4](evidence/p6_evidence_selector/frozen-r4-pytest.xml) · [نتیجهٔ P5](evidence/p5_numerical_acceptance/summary-final.json)

برای بازتولید، یک checkout پاک از R4 با SHA جدول بالا در `P4_RESEARCH_DIR` معرفی کنید و از محیط Python نصب محلی محصول استفاده کنید. خروجی CLI باید در پوشهٔ تازه و خارج از checkout و فایل‌های ورودی ایجاد شود. بازسازی fixtureها فقط سازندهٔ دادهٔ مصنوعی ثابت را اجرا می‌کند.

```bash
export PYTHONPATH=src
export OPENBLAS_NUM_THREADS=1
export P4_RESEARCH_DIR=/path/to/clean-r4-checkout
export P6_RESEARCH_DIR="$P4_RESEARCH_DIR"
P4=docs/product/evidence/p4_selection_evaluation
CUTOFF=2026-12-20T09:32:30.151151+00:00
python -B "$P4/research-examples/generate_synthetic_examples.py" \
  "$P4_RESEARCH_DIR" ../p6-fixtures-new
export P6_FIXTURE_DIR=../p6-fixtures-new/E2/input
python -B scripts/p6_selector_training.py --data-kind synthetic-contract \
  --p4-dir "$P4/p4-E2" --research-dir "$P4_RESEARCH_DIR" \
  --input-dir "$P6_FIXTURE_DIR" --cutoff "$CUTOFF" --output-dir ../p6-E2-new
python -B scripts/p6_selector_training.py --data-kind synthetic-contract \
  --p4-dir "$P4/p4-F" --research-dir "$P4_RESEARCH_DIR" \
  --input-dir ../p6-fixtures-new/F/input --cutoff "$CUTOFF" --output-dir ../p6-F-new
python -B scripts/p6_selector_training.py --data-kind observed \
  --p4-dir "$P4/p4-observed-blocked" --research-dir "$P4_RESEARCH_DIR" \
  --cutoff "$CUTOFF" --output-dir ../p6-observed-new
# Exit 2 is expected for the published observed intake.
export P6_EVIDENCE_DIR=../p6-controls-new
python -B -m pytest -q -p no:cacheprovider \
  tests/test_p6_selector_core.py tests/test_p6_selector_training.py \
  tests/agent/test_p6_observation_integration.py tests/agent/test_p6_selector_records.py \
  tests/agent/test_p1_config_identity.py tests/agent/test_p1_fix_agent.py \
  tests/agent/test_p2_configuration_profile.py tests/agent/test_p2_fix_active_profile.py \
  tests/agent/test_p5_dispatch_guards.py tests/agent/test_p5_routing_classification.py \
  tests/agent/test_p5_routing_records.py tests/agent/test_p5_structured_contracts.py \
  tests/agent/test_dynamic_report_contract.py tests/agent/test_report_html.py \
  tests/agent/test_agent_workspace_ui.py tests/test_p31_advisor_contract.py \
  tests/test_p31_runner_failure.py tests/test_p4_selection_evaluation.py
```

آزمون‌های مستقل تحلیل پژوهش در checkout پاک R4 قابل اجرا هستند.

```bash
(cd "$P4_RESEARCH_DIR" && python -B -m pytest -q -p no:cacheprovider \
  tests/test_validate_performance_matrix.py tests/test_eval_policies.py \
  tests/test_offline_policies.py tests/test_paired_statistics.py)
```

## ۸. نگهداری و تصمیم مرحلهٔ بعد

تنظیم محلی در `selector/settings.json` زیر دایرکتوری دادهٔ برنامه ذخیره می‌شود. در نبود این فایل، حالت پیش‌فرض observe با اشاره‌گر تهی است. برای خاموش کردن مشاهده در کارهای تازه، تابع زیر را با مسیر دادهٔ همان نصب اجرا کنید.

```python
from p_mc_optimizer.selector import save_settings

save_settings(data_dir, {"mode": "off"})
```

برای بازگشت به حالت مشاهده بدون مدل، مقدار `{"mode": "observe"}` معتبر است. در صورت تهیهٔ نسخهٔ بازبینی‌شدهٔ مدل مشاهده‌ای آینده، گزینه‌های `model_version` و `model_manifest_sha256` باید هم‌زمان به نسخهٔ کامل و هش manifest اشاره کنند. کارهای ثبت‌شده تنظیم خود را فریز می‌کنند؛ تصمیم تاریخی در زمان خواندن به شکل اولیه باقی می‌ماند. نسخهٔ خراب با علت دقیق به خودداری منجر می‌شود.

پیشنهاد عملی، مقایسهٔ مستقل با P5 در هزینهٔ برابر و فعال‌سازی به دادهٔ واقعی مجاز P4، نگاشت بازبینی‌شده، دفتر کامل هزینهٔ پیش از تصمیم، نتیجهٔ علمی قابل دفاع و تصمیم جداگانهٔ مسئول فنی وابسته‌اند. وضعیت این موارد BLOCKED باقی مانده است. P6 در سطح نرم‌افزاری برای بازبینی مستقل آماده است و مبنای علمی یا اجازهٔ ورود به P7 صادر نشده است.

[بستهٔ شواهد](evidence/p6_evidence_selector/) · [manifest](evidence/p6_evidence_selector/manifest.json) · [SHA256SUMS](evidence/p6_evidence_selector/SHA256SUMS)

# P7 | اجرای تطبیقی در بودجهٔ ثابت

**P7 — READY_FOR_REVIEW**

هر ۱۱ معیار پذیرش در دامنهٔ نرم‌افزاری بررسی شد. سه مقایسهٔ عددی محلی روی یک مسئلهٔ مصنوعی با سقف‌های برابر، حل‌گرهای واقعی، بررسی مستقل و مدل fixture اجرا شدند. آموزش با دادهٔ واقعی P4 و فعال‌سازی خودکار انتخاب‌گر P6 همچنان BLOCKED هستند. نتیجهٔ علمی دربارهٔ برتری سیاست تطبیقی NOT_EVALUATED است.

## ۱. هویت و دامنه

| مورد | مقدار |
|---|---|
| شاخه | `product/p7-adaptive-execution` |
| مبنای تأییدشدهٔ P6 | `98c6882f81fb308fc224b4574faabe549995e1f2` |
| SHA کد آزموده‌شده | `c785d8ef365a165f492a75c873687ef2f8829aa5` |
| SHA-256 سند توسعه | `813d8e8e9dd5fa8664616a85602bbe517fa472711ff0d278a93a20621f7cbb5d` |
| سیاست | `adaptive_v1` |
| هش سیاست | `279226789bbefdf264baff95a6a3d03584cf2706628fd8265a225764146bfdf0` |
| اجرای پیش‌فرض | off، مسیر P5 |
| حالت P6 | observe/off، بدون اثر روی اجرا |
| تغییر مبتنی بر پیشرفت | DISABLED |

توسعه از SHA مصوب P6 آغاز شد. نسخهٔ P5 و P6، قراردادهای پژوهشی و شواهد تاریخی حفظ شدند. فایل سیاست و طرح مقایسهٔ محلی پیش از اجرای عددی در کامیت کد ثبت شدند. [قرارداد فاز](evidence/p7_adaptive_execution/phase-contract.json) · [policy.json](evidence/p7_adaptive_execution/policy.json) · [طرح فریز‌شده](evidence/p7_adaptive_execution/numerical-plan.json)

محدودیت‌های دادهٔ واقعی از P4 و P6 دوباره کنترل شدند. اجازهٔ آموزش، index واقعی، نگاشت واقعی بازبینی‌شده و تأیید علمی قابل استفاده وجود ندارند. پیشنهاد P6 در تصمیم‌های P7 اعمال نمی‌شود و درخواست `basis=selector` به علت `P7_SELECTOR_INACTIVE` رد می‌شود. هیچ دادهٔ خصوصی یا دادهٔ واقعی پژوهش وارد مجموعهٔ آموزش P7 نشده است. [وضعیت P4](evidence/p4_selection_evaluation/p4-observed-blocked/handoff/eligibility.json) · [وضعیت فعال‌سازی P6](evidence/p6_evidence_selector/observed-blocked/activation.json) · [کنترل رد درخواست](evidence/p7_adaptive_execution/controls/agent_integration/rejected-selector/summary.json)

## ۲. قابلیت محصول

در تنظیمات پیشرفتهٔ عامل، گزینهٔ «اجرای تطبیقی در بودجهٔ ثابت» با انتخاب صریح کاربر فعال می‌شود. سقف FE و زمان محاسبه قابل تعیین است. مسیر مستقیم، از جمله مسیرهای دقیق، با بودجهٔ معتبر P5 در دسترس است. گزینهٔ روش ثابت برای درخواست صریح کاربر وجود دارد. بازبینی انسانی همچنان پیش از اعزام همان صورت‌بندی انجام می‌شود.

فیلد اختیاری `adaptive_stage` در فراخوانی موجود `run_solver` تنها برای حالت انتخاب‌شدهٔ کاربر در schema ابزار عرضه می‌شود. حالت خاموش و روش ثابت همان قرارداد قبلی را در اختیار مدل می‌گذارند.

| مرحله | قاعده |
|---|---|
| مستقیم | حفظ مسیر P5؛ انتخاب مدل یا کاربر در میان گزینه‌های سازگار |
| مقایسه | حداکثر یک دور، دو پیکربندی متمایز واجد صلاحیت Catalog، یک تکرار برابر برای هرکدام |
| اجرای اصلی | یک اجرا؛ در وجود مقایسهٔ کامل همان برندهٔ ثبت‌شده، در غیر این صورت انتخاب صریح واجد صلاحیت با علت |
| پالایش | حداکثر یک اجرا با SLSQP سازگار P5، از نامزد بررسی‌شدهٔ اجرای اصلی همان نسخه |
| بررسی | مصرف و ارجاع مستقل؛ بهترین نقطهٔ بررسی‌شده در نتیجهٔ نهایی حفظ می‌شود |

دامنهٔ مراحل تطبیقی به مدل‌های عبارتی قطعی، حقیقی، تک‌هدفه، کراندار، بدون قید عمومی و سازگار با کارت‌های واجد صلاحیت Catalog محدود است. مسیرهای خارج از این دامنه در P5 حل می‌شوند. الزام بهینگی سراسری، مسیر دقیق LP/MILP و روش ثابت کاربر حفظ می‌شوند. برای پالایش، سازگاری SLSQP در تصمیم P5 همان صورت‌بندی لازم است؛ درخواستی که جست‌وجوی سراسری تقریبی را به‌عنوان الزام ثبت کرده است با پالایش ناسازگار تغییر داده نمی‌شود.

پیشنهاد مقایسه به زوج دقیق پیکربندی‌ها، snapshot، مجوز عددی، FE و زمان صریح، بذر پایهٔ کار و نسخهٔ مسئله متصل است. سهم برابر باید برای هر دو نامزد، شروع اجرای اصلی و بررسی بعدی کافی باشد. برنده فقط با دو اجرای کامل و موفق، سهم و بذر برابر و شواهد هویت صحیح ثبت می‌شود. قاعدهٔ تساوی به ترتیب شناسهٔ روش و تنظیم ثبت شده است. در صورت ناتمام بودن مقایسه، رتبه‌بندی قطعی صادر نمی‌شود.

برای اجرای اصلی می‌توان نمایندهٔ تأییدشدهٔ P2 را با همان `profile_ref`، `solver_id` و `config_id` استفاده کرد. این اتصال با fixture مسیر P2، ۸+۴۹۲ ارزیابی mock نمونه‌گیری، ۵۰۰ ارزیابی mock اجرای اصلی و یک ارزیابی mock بررسی موفق شد. [شاهد نمایندهٔ P2](evidence/p7_adaptive_execution/controls/agent_integration/p2-qualified-representative/report.json)

## ۳. دفتر مصرف و بازیابی

`adaptive_execution.py` برنامهٔ `execution_plan.v1` را در تراکنش `BEGIN IMMEDIATE` پیش از اعزام ثبت می‌کند. مالک رزرو همان سطر `agent_invocations` است. شناسه و هش برنامه نیز در همان سطر قرار می‌گیرند. حسابداری FE و زمان از دفتر اصلی خوانده می‌شود و تقسیم مرحله‌ها مصرف تازه‌ای ایجاد نمی‌کند. رزرو فعال، تسویهٔ ناقص و دو مدعی هم‌زمان به اعزام دوم منجر نمی‌شوند. بازخوانی بعد از قطع فرایند از رکوردهای ذخیره‌شده انجام می‌شود.

برنامه شامل هویت دقیق صورت‌بندی و قرارداد ارزیابی، انتخاب کاربر، تصمیم و گزینه‌های P5، هش سیاست P7 و P6، برنامهٔ قبلی، سهم FE، زمان، بذر، تنظیم انتخابی، ذخیرهٔ بررسی و گزارش و علت تصمیم است. زمان محاسبه و زمان فعال، شمار ابزار و ارسال مدل به‌صورت مستقل کنترل می‌شوند. در مرحلهٔ هزینه‌دار، سهم FE بررسی و زمان بررسی از بودجه و سهم ارسال نهایی مدل با استفاده از timeout فعلی مدل محاسبه می‌شود. مسیر میان مرحله‌ها نیز آخرین جای ابزار بررسی و جای پاسخ نهایی را حفظ می‌کند. رویداد رد اعزام در ترتیب زمانی شواهد ذخیره می‌شود.

در آزمون دفتر سند با سقف ۶۰۰۰ FE، ۱۵۰۰ FE قبلی، رزرو ۳۰۰۰ و ذخیرهٔ بررسی ۲، سهم آزاد ۱۴۹۸ به دست آمد. پس از تسویهٔ قطعی ۲۷۰۰ FE، سهم آزاد ۱۷۹۸ بود و درخواست ۱۷۹۹ رد شد. اگر ۲۵۰ FE معلوم باشد و خاتمهٔ رزرو ۳۰۰۰ نامعلوم بماند، ۲۷۵۰ FE نامعلوم فقط یک‌بار در حساب منظور می‌شود. زمان معلوم و باقی‌ماندهٔ نامعلوم در دو واحد محاسبه و فعالیت مستقل محاسبه می‌شوند. [حساب دستی](evidence/p7_adaptive_execution/controls/ledger-arithmetic.json) · [دفتر invocation](evidence/p7_adaptive_execution/controls/invocation-ledger.json) · [تسویهٔ مبهم](evidence/p7_adaptive_execution/controls/uncertain-reservation.json) · [دو مدعی هم‌زمان](evidence/p7_adaptive_execution/controls/atomic-claimants.json)

### پیشرفت و تغییر روش

تغییر مبتنی بر پیشرفت در سیاست عملیاتی فعلی خاموش است، چون پنجره و آستانهٔ کاربردی برای خانوادهٔ موردنظر تثبیت نشده‌اند. تابع کنترل پیشرفت با نمونه‌های مصنوعی سند بررسی شد. در جهت کمینه‌سازی داخلی، از ۱۰۰ تا ۹۹ بهبود نسبی ۰٫۰۱ ثبت شد و تغییر در مرز مجاز نبود. بهبود ۰٫۰۰۹ در آزمون قراردادی امکان بررسی تغییر داشت. ۰٫۰۱۱، مقدار نامتناهی یا دادهٔ ناقص موجب پیشنهاد تغییر نشدند. آزمون جهت بیشینه‌سازی با وارونه‌کردن علامت نمرهٔ داخلی نتیجهٔ متناظر داشت. هیچ مقدار آزمایشی به آستانهٔ عملیاتی تبدیل نشده است. [کنترل‌های پیشرفت](evidence/p7_adaptive_execution/controls/progress-controls.json)

### پالایش و بهترین نتیجه

`adaptive_binding.py` نامزد و بررسی مستقل را با هش برنامه، اجرا، نامزد، نسخهٔ مسئله، قرارداد، پارامترها و نتیجهٔ واقعی ابزار تطبیق می‌دهد. ترتیب متغیرها از صورت‌بندی ثبت‌شده استخراج می‌شود. برنامه `x0` را از مقادیر بررسی‌شده در همان ترتیب می‌سازد. پارامترهای پالایش از تنظیم ثبت‌شدهٔ SLSQP، `maxiter=100` و `ftol=1e-6`، می‌آیند؛ بردار و پارامتر دلخواه مدل برای این مسیر رد می‌شوند. کار مستقیم SLSQP قرارداد قبلی را دارد.

در ثبت `result_binding.v1`، بهترین جواب بررسی‌شده به مرحلهٔ تولید، نامزد و بررسی مستقل خودش متصل می‌شود. نتیجهٔ پالایش بدتر، نامعتبر یا ناقص موجب از دست رفتن جواب معتبر اجرای اصلی نمی‌شود. نتیجهٔ محاسبه‌شدهٔ نهایی با ارجاع جواب ضعیف‌تر رد و شناسهٔ صحیح برای اصلاح پاسخ ارائه می‌شود. در صورت قطع یا تمام‌شدن بودجه، گزارش از شواهد همان کار بازخوانی می‌شود. [کنترل بهتر](evidence/p7_adaptive_execution/controls/binding_controls/improved/result_binding.json) · [بدتر](evidence/p7_adaptive_execution/controls/binding_controls/worse/result_binding.json) · [ناموفق](evidence/p7_adaptive_execution/controls/binding_controls/failed/result_binding.json) · [نامعتبر](evidence/p7_adaptive_execution/controls/binding_controls/invalid/result_binding.json)

## ۴. پذیرش عددی محلی و محدود

طرح مستقل این پذیرش پیش از اجرای حل ثبت شد. سقف‌ها برای این سه کار مصنوعی انتخاب شدند و عدد مثال حسابداری ۶۰۰۰ FE به‌عنوان بودجهٔ پیش‌فرض یا مجوز مصرف استفاده نشد.

مسئلهٔ مشترک هر سه کار کمینه‌سازی `(x-1.25)**2+3*(y+0.75)**2` با متغیرهای حقیقی در بازهٔ `[-5,5]` است. مرجع تحلیلی مقدار صفر است. سقف هر کار ۱۸۰۰ FE، ۹۰ ثانیهٔ محاسبه، ۶۰۰ ثانیهٔ فعال، ۱۲ ارسال مدل fixture و ۱۵ ابزار است. همهٔ اجراها بذر ۱۴۰۵ دارند. مجموع سقف مستقل ۵۴۰۰ FE برای سه کار و سقف شش اجرای حل‌گر و چهار بررسی مستقل ثبت شد. هیچ دور یا تلاش اضافه اجرا نشد.

سه کارت واقعاً صلاحیت‌سنجی‌شدهٔ P5 از snapshot ذخیره‌شدهٔ همان پذیرش با هش `9ae8451c5fc6f2fe3097f3d6b98416800f166f18abd7c4940b95ace800359e7e` استفاده شدند. هش پایگاه دادهٔ fixture و همهٔ ۲۱ فایل Catalog انتخاب‌شده، شامل ۱۸ تاریخچهٔ صلاحیت، قبل و بعد تطبیق داده شد. فقط جداول Catalog و آثار صلاحیت به دایرکتوری‌های مستقل منتقل شدند. صلاحیت‌سنجی تاریخی P5، ۷۵۰۳ FE، در مصرف تازهٔ کارها محاسبه نشده است. [طرح و منشأ](evidence/p7_adaptive_execution/numerical-plan.json) · [snapshot در پذیرش عددی](evidence/p7_adaptive_execution/numerical/adaptive/catalog_snapshot.json) · [شاهد تاریخی P5](evidence/p5_numerical_acceptance/catalog/raw-state-integrity.json)

### مقایسهٔ هزینه و نتیجه

| مسیر | روش تولید جواب | FE واقعی | زمان محاسبه (ثانیه) | زمان دیواری (ثانیه) | هدف بازحساب‌شده |
|---|---|---:|---:|---:|---:|
| مستقیم | SLSQP | ۱۲ | ۰٫۴۰۸ | ۰٫۶۱۹ | ۴٫۵۲۰×۱۰⁻¹⁷ |
| سیاست قبلی P5، انتخاب fixture با Random(1405) از کارت‌های مرتب‌شده | ABC | ۱۸۰۰ | ۱٫۰۵۳ | ۱٫۲۷۰ | ۱٫۸۸۴×۱۰⁻⁹ |
| P7 با مقایسه و پالایش | DE | ۱۶۰۵ | ۲٫۸۸۹ | ۳٫۶۱۳ | ۱٫۷۳۹×۱۰⁻⁸ |

هر سه کار جواب بررسی‌شده و پوشش کامل FE دارند. مسیر مستقیم در این مسئلهٔ هموار ساده بهترین مقدار هدف را با کمترین هزینه به دست آورد. مسیر P7 میان دو کارت DE و ABC با سهم برابر ۲۵۰ FE مقایسه کرد. DE برندهٔ همان مقایسهٔ کوتاه شد و با سهم ۱۱۰۰ FE در اجرای اصلی اجرا شد. پس از یک بررسی، SLSQP نقطهٔ DE را به‌عنوان `x0` دریافت کرد. سه FE در پالایش و یک FE دیگر در بررسی مصرف شدند. مقدار هدف پالایش با مقدار اجرای اصلی برابر بود. نتیجهٔ `PREVIOUS_NOT_WORSE` و نام تولیدکنندهٔ اصلی DE در گزارش باقی ماند.

| مرحلهٔ واقعی P7 | سهم FE | FE مصرف‌شده | بذر | نتیجه |
|---|---:|---:|---:|---|
| مقایسه DE | ۲۵۰ | ۲۵۰ | ۱۴۰۵ | completed |
| مقایسه ABC | ۲۵۰ | ۲۵۰ | ۱۴۰۵ | completed |
| اجرای اصلی DE | ۱۱۰۰ | ۱۱۰۰ | ۱۴۰۵ | completed |
| بررسی اجرای اصلی | ۱ | ۱ | — | verified_feasible |
| پالایش SLSQP | ۱۰۰ | ۳ | ۱۴۰۵ | converged |
| بررسی پالایش | ۱ | ۱ | — | verified_feasible |
| مجموع | ۱۷۰۲ | ۱۶۰۵ | — | ۱۹۵ FE آزاد از سقف ۱۸۰۰ |

در اجرای واقعی، نقطهٔ آغاز پالایش و جواب اجرای اصلی هر دو برابر `[1.2500923105123776, -0.7499456307997229]` بودند. نامزد برگزیده به run و بررسی مستقل DE متصل است. [comparison.csv](evidence/p7_adaptive_execution/comparison.csv) · [execution_trace.jsonl](evidence/p7_adaptive_execution/numerical/adaptive/execution_trace.jsonl) · [result_binding.json](evidence/p7_adaptive_execution/numerical/adaptive/result_binding.json) · [گزارش HTML تطبیقی](evidence/p7_adaptive_execution/numerical/adaptive/report.html)

این مقایسه یک آزمون عددی کوچک روی مسئلهٔ ثبت‌شده و از پیش تعیین‌شده است. مزیت علمی سیاست P7، برتری برای خانواده‌های دیگر و توجیه فعال‌سازی پیش‌فرض نیازمند شواهد مستقل مجاز هستند. هزینه و کیفیت ضعیف‌تر P7 نسبت به مسیر مستقیم در همین نمونه حفظ شده است. نرخ جواب بررسی‌شده در این سه کار ۳/۳ و تعداد پالایش بدون بهبود یک بود.

### مصرف واقعی

| مورد | مصرف |
|---|---:|
| اجرای حل‌گر محلی روی دادهٔ مصنوعی | ۶ |
| بررسی عددی مستقل | ۴ |
| FE واقعی کل | ۳۴۱۷ از ۵۴۰۰ |
| FE پروفایل تازه | ۰ |
| FE صلاحیت‌سنجی تازه | ۰ |
| تماس fixture مدل | ۱۹ |
| ارسال واقعی API | ۰ |
| اجرای Performance Matrix | ۰ |

## ۵. ماتریس پذیرش

| شناسه | نتیجه | شاهد |
|---|---|---|
| P7-01 | PASS | چهار حالت مستقیم/خاموش/ثابت، تأیید انسانی LP پیش از worker و کنترل UI/schema. [مسیر مستقیم](evidence/p7_adaptive_execution/controls/agent_integration/direct-default/summary.json) · [ثابت](evidence/p7_adaptive_execution/controls/agent_integration/direct-fixed/summary.json) · [LP](evidence/p7_adaptive_execution/controls/agent_integration/lp-human-approval/summary.json) |
| P7-02 | PASS | ۱۴۹۸ و ۱۷۹۸، رد رزرو ۱۷۹۹ و تسویهٔ دفتر. [دفتر](evidence/p7_adaptive_execution/controls/ledger-arithmetic.json) |
| P7-03 | PASS | دو مدعی هم‌زمان تنها یک برنامه داشتند؛ قطع/تسویهٔ مبهم و بازگشت، اعزام دوباره را مسدود کردند. [رقابت](evidence/p7_adaptive_execution/controls/atomic-claimants.json) · [قطع](evidence/p7_adaptive_execution/controls/agent_integration/interrupted-active-reservation/summary.json) |
| P7-04 | PASS | تنظیم خارج از صلاحیت و سهم شروع ناکافی رد شدند. نمایندهٔ تأییدشدهٔ P2 با همان هویت استفاده شد. [تنظیم](evidence/p7_adaptive_execution/controls/agent_integration/rejected-disabled_config/summary.json) · [حد شروع](evidence/p7_adaptive_execution/controls/agent_integration/rejected-startup/summary.json) · [P2](evidence/p7_adaptive_execution/controls/agent_integration/p2-qualified-representative/summary.json) |
| P7-05 | PASS | ۱٪، کمتر/بیشتر از مرز، پنجره ناقص، مقدار نامتناهی و بیشینه‌سازی کنترل شدند؛ تغییر عملیاتی پیشرفت خاموش است. [ردپا](evidence/p7_adaptive_execution/controls/progress-controls.json) |
| P7-06 | PASS | پایلوت نابرابر و برندهٔ غیرمستند رد شدند. درخواست اثرگذاری P6 رد شد. پایلوت واقعی DE/ABC سهم برابر داشت. [نابرابر](evidence/p7_adaptive_execution/controls/agent_integration/unequal-comparison/summary.json) · [P6](evidence/p7_adaptive_execution/controls/agent_integration/rejected-selector/summary.json) · [اجرای واقعی](evidence/p7_adaptive_execution/numerical/adaptive/execution_trace.jsonl) |
| P7-07 | PASS | ترتیب و نسخه، پارامترهای ثبت‌شده و x0 با ارجاع نامزد و بررسی کنترل شدند؛ بردار دست‌کاری‌شده و نسخهٔ نادرست رد شدند. [پیوند ورودی](evidence/p7_adaptive_execution/controls/binding_controls/improved/input_binding.json) · [آزمون‌ها](evidence/p7_adaptive_execution/final-offline.xml) |
| P7-08 | PASS | پالایش بهتر، بدتر، ناموفق و نامعتبر در fixture؛ پالایش برابر در اجرای واقعی، با حفظ منشأ نقطهٔ DE. [شواهد fixture](evidence/p7_adaptive_execution/controls/binding_controls/) · [پیوند واقعی](evidence/p7_adaptive_execution/numerical/adaptive/result_binding.json) |
| P7-09 | PASS | محافظت مستقل FE، زمان، ابزار، مدل و ذخیرهٔ بررسی؛ توقف لغو و مهلت و جلوگیری از مصرف آخرین محل ابزار بررسی. [ذخیره ابزار](evidence/p7_adaptive_execution/controls/agent_integration/verification-slot-reserved/summary.json) · [مدل](evidence/p7_adaptive_execution/controls/agent_integration/reserve-model/summary.json) · [زمان](evidence/p7_adaptive_execution/controls/agent_integration/refinement-verification-reserve/summary.json) |
| P7-10 | PASS | پس از قطع شبیه‌سازی‌شده و بازخوانی گزارش، شاهد و دفتر دوباره محاسبه نشدند و تکرار worker رد شد. [بازیابی](evidence/p7_adaptive_execution/controls/agent_integration/interrupted-active-reservation/summary.json) |
| P7-11 | PASS | سه اجرای عددی محلی مصنوعی با سقف برابر و گزارش هزینه، کیفیت و منشأ؛ برتری علمی واقعی همچنان ارزیابی‌نشده است. [مقایسه](evidence/p7_adaptive_execution/comparison.csv) · [طرح](evidence/p7_adaptive_execution/numerical-plan.json) |

[ماتریس CSV](evidence/p7_adaptive_execution/acceptance.csv) · [خلاصه JSON](evidence/p7_adaptive_execution/summary.json)

## ۶. آزمون‌های نسخهٔ فریز‌شده

| مجموعه | نتیجه |
|---|---:|
| کنترل‌های هسته، دفتر، پیوند نتیجه، UI و عامل P7 (mock/synthetic) | ۳۸ PASS |
| آزمون‌های قبلی مرتبط P1/P2/P3.1/P4/P5/P6 | ۱۵۵ PASS |
| کل رگرسیون آفلاین انتخاب‌شده | ۱۹۳ PASS، صفر FAIL/skip، ۳۸٫۹۰ ثانیه |
| پذیرش عددی محلی جداگانه طبق طرح | ۳ PASS، صفر FAIL/skip، ۷٫۰۶ ثانیه |

محیط Python 3.12.16 همان نصب محلی قبلی بود. آزمون‌های مرتبط P1–P6 شامل کنترل‌های پژوهشی آفلاین P4 روی SHA ثابت R4، بررسی حفظ پیکربندی P2، guardها و گزارش P5/P6 و fixtureهای عامل است. اجرای کامل رگرسیون عددی محصول خارج از سقف طرح P7 قرار دارد و در این فاز `NOT_RUN` ثبت شده است. آزمون‌ها و پذیرش عددی پیش از انتشار روی SHA کد فریز‌شده انجام شدند. [لاگ آفلاین](evidence/p7_adaptive_execution/final-offline.log) · [JUnit آفلاین](evidence/p7_adaptive_execution/final-offline.xml) · [لاگ عددی](evidence/p7_adaptive_execution/numeric-final.log) · [JUnit عددی](evidence/p7_adaptive_execution/numeric-final.xml)

در کنترل‌های بازیابی و گزارش، تصمیم‌ها، تسویه، مقادیر نقطه و ارجاع بررسی در JSON و HTML یکسان و در AppTest رابط قابل بازخوانی بودند. سپس بازخوانی تاریخچه بدون ارسال مدل و بدون حل دوباره تأیید شد. [نمونهٔ ثبت و HTML fixture](evidence/p7_adaptive_execution/controls/binding_controls/improved/) · [نمونهٔ HTML واقعی](evidence/p7_adaptive_execution/numerical/adaptive/report.html)

## ۷. بازتولید

در محیط محلی نصب‌شدهٔ SolverScout، رگرسیون آفلاین مرتبط با checkout پاک R4 از SHA `edf02e1a298cdcc9b0a9df183772c7fecd1b2b79` و fixture مصنوعی E2 ثبت‌شدهٔ P4 بازتولید می‌شود. روش ساخت fixture در [گزارش P6](P6_SELECTOR_REVIEW_FA.md) آمده است.

```bash
export PYTHONPATH=src
export OPENBLAS_NUM_THREADS=1
export P4_RESEARCH_DIR=/path/to/clean-r4-checkout
export P6_RESEARCH_DIR="$P4_RESEARCH_DIR"
export P6_FIXTURE_DIR=/path/to/frozen-p4-E2/input
export P7_EVIDENCE_DIR=../p7-controls-new
python -B -m pytest -q -p no:cacheprovider \
  tests/test_p7_policy_ledger.py tests/agent/test_p7_adaptive_integration.py \
  tests/agent/test_p7_binding.py tests/agent/test_p7_request_ui.py \
  tests/agent/test_p6_observation_integration.py tests/agent/test_p6_selector_records.py \
  tests/test_p6_selector_core.py tests/test_p6_selector_training.py \
  tests/agent/test_p1_config_identity.py tests/agent/test_p1_fix_agent.py \
  tests/agent/test_p2_configuration_profile.py tests/agent/test_p2_fix_active_profile.py \
  tests/agent/test_p5_dispatch_guards.py tests/agent/test_p5_routing_classification.py \
  tests/agent/test_p5_routing_records.py tests/agent/test_p5_structured_contracts.py \
  tests/agent/test_dynamic_report_contract.py tests/agent/test_report_html.py \
  tests/agent/test_agent_workspace_ui.py tests/test_p31_advisor_contract.py \
  tests/test_p31_runner_failure.py tests/test_p4_selection_evaluation.py
```

آزمون عددی جداگانه عمداً در فایل `tests/agent/p7_numeric_acceptance.py` قرار دارد و تنها با فراخوانی صریح اجرا می‌شود. برای بازتولید همین شرایط، ورودی P5 باید snapshot اصلی fixture با هش‌های ثبت‌شده در طرح باشد. پایگاه دادهٔ محلی fixture حاوی داده‌های داخلی آزمایش است و فقط snapshot مجاز و شواهد عمومی آن منتشر شده‌اند. فرمان زیر اجرای محدود عددی را با همان طرح، محیط محلی و مدل mock انجام می‌دهد؛ خروجی تازه و تخصیص مستقل همان سقف لازم است.

```bash
export PYTHONPATH="$PWD/src"
export OPENBLAS_NUM_THREADS=1
export OMP_NUM_THREADS=1
export P7_NUMERIC_PLAN="$PWD/docs/product/evidence/p7_adaptive_execution/numerical-plan.json"
export P7_CATALOG_SOURCE=/path/to/approved-P5-04-raw-test-state
export P7_NUMERIC_EVIDENCE_DIR=../p7-numeric-new
python -B -m pytest -q -p no:cacheprovider tests/agent/p7_numeric_acceptance.py
```

## ۸. نگهداری و بازگشت

پذیرش کار تطبیقی تازه به انتخاب `execution_policy=adaptive_v1` وابسته است. کارهای تازه با مقدار `off` همان مسیر قبلی را دریافت می‌کنند. انتخاب روش ثابت از گزینهٔ UI یا فیلد `fixed_method_requested` امکان‌پذیر است. سیاست کار هنگام ایجاد ثبت می‌شود و بازخوانی گزارش به اجرای تازه وابستگی ندارد. هر شروع مجدد روش در این نسخه یک worker تازه با بذر و سهم مشخص است. دفاتر ثبت‌شده برای تسویه و نتیجهٔ تاریخی باقی می‌مانند.

پیشرفت‌محور شدن تغییر روش و استفادهٔ خودکار از انتخاب‌گر P6، به شواهد علمی مجاز و تصمیم بازبینی مستقل وابسته‌اند. وضعیت این موارد بسته نشده است. فاز P7 برای بازبینی مستقل آماده است و شروع P8 در انتظار تصمیم جداگانه باقی می‌ماند.

[بستهٔ شواهد](evidence/p7_adaptive_execution/) · [manifest](evidence/p7_adaptive_execution/manifest.json) · [SHA256SUMS](evidence/p7_adaptive_execution/SHA256SUMS)

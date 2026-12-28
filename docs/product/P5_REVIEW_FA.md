# SolverScout | گزارش نهایی بازبینی توسعهٔ P5، تشخیص خانوادهٔ مسئله و انتخاب مسیر حل مجاز

**وضعیت نهایی: P5 — READY_FOR_REVIEW**

| دامنه | وضعیت |
|---|---|
| پیاده‌سازی تشخیص، مجوز اعزام، آداپتورهای ثبت‌شده و ثبت شواهد | PASS |
| اجرای عددی اختصاصی | ۱۲ آزمون PASS، صفر FAIL |
| پذیرش معیارهای P5-01 تا P5-12 | ۱۲/۱۲ PASS |
| رگرسیون آفلاین کامل مخزن | ۱۴۵۷ PASS، صفر FAIL/ERROR، ۴ SKIP، ۱ deselected |
| نصب و اجرای واقعی افزونهٔ اختیاری | PASS |
| تماس API واقعی، اجرای Performance Matrix و ورود به P6 | صفر |

پس از انتشار گزارش اولیهٔ کد، مسئول فنی در همین جلسه اجرای محلی را با سقف‌های پیشنهادی تأیید کرد. [تأیید مجوز و پیش‌پرواز](evidence/p5_numerical_acceptance/authorization-preflight.json) شامل SHA طرح فریز‌شده، هش هر شش فایل ورودی/آزمون و نسخهٔ آزموده‌شده است. هیچ‌یک از بذرها، مراجع، تلرانس‌ها یا سقف‌های طرح تغییر نکردند. سه مجموعهٔ پذیرش اختصاصی هرکدام دقیقاً یک‌بار در پوشهٔ تازه اجرا شدند. عامل آزمون از `httpx.MockTransport` و پاسخ‌های fixture استفاده کرد؛ محاسبات ثبت‌شدهٔ solver و verify واقعی و محلی بودند. نتیجه و مصرف تاریخی مرحلهٔ قبل و شواهد پیش از حل در همان commit و پوشهٔ [شواهد اولیه](evidence/p5_problem_routing) محفوظ است. [گزارش منتشرشده پیش از مجوز](https://github.com/payamshoartajahmadi-lab/SolverScout/blob/3bbfd4c8ec19e59c45a03fe9dcccf649d72dd991/docs/product/P5_REVIEW_FA.md)

## ۱. نسخه و تفاوت با مبنای طراحی

| مرجع | SHA |
|---|---|
| P4 مصوب، شاخهٔ `product/p4-selection-evaluation` | `54725635c8d010e2582a093f1796284224ad2d27` |
| مبنای طراحی سند | `ccb01f65628513927040cb5378bd5582901b24a4` |
| گزارش محلی P3 FIX | `0d692ef22b2cbccb46b3da53b12c51125e7be3d6` |
| SHA کد فریز‌شدهٔ P5 | `4a7c07bc9ef65240f7832b79c3644f3a3ed1f532` |
| HEAD آزمون عددی و رگرسیون کامل | `3bbfd4c8ec19e59c45a03fe9dcccf649d72dd991` |
| تحلیل‌گر پژوهشی P4/R4 برای رگرسیون مستقل | `edf02e1a298cdcc9b0a9df183772c7fecd1b2b79` |

SHA-256 سند `03_P5_FA.md` برابر `f4930beb289cf581e1d10381dc7eb0fa8f30cc2e7db395ee9c076b7c996dbede` است. مبنای P4 از GitHub تأیید شد و شاخهٔ `product/p5-problem-routing` در checkout جدا از آن ایجاد شد. اختلاف کد P4 مصوب با مبنای طراحی شامل اصلاح قرارداد و پرامپت گزارش Advisor در P3.1، اصلاح ثبت خطای runner پذیرش P3، اسکریپت مستقل P4 و آزمون‌های آن‌ها بود. زیرساخت agent و فایل‌های fixture در دامنهٔ این مقایسه تغییر نکرده بودند. شواهد P3.1/P4 در تاریخچه محفوظ‌اند.

نتیجهٔ علمی P4 به علت نبود دادهٔ واقعی مجاز `NOT_EVALUATED` است. P5 هیچ سیاست آموخته‌شده یا رتبه‌بندی تجربی P4 را فعال نمی‌کند.

## ۲. تغییرات پیاده‌سازی

### تشخیص ساختاری

در [routing.py](../../src/p_mc_optimizer/agent/routing.py)، تحلیل ساختاری از مدل ثبت‌شده و توابع موجود تحلیل عبارت انجام می‌شود. در مدل عبارتی، برای هدف‌ها و تک‌تک قیود affine بودن بررسی می‌شود. نوع صحیح و دودویی حفظ شده، خطی پیوسته به LP و خطی صحیح/آمیخته به MILP هدایت می‌شود. محصول ثابت در متغیر و مدل با کران `null` به شکل معتبر باقی می‌ماند. قید درجهٔ دو با هدف خطی از LP خارج است.

گواه همواری بر مبنای ساختار عبارت و دامنهٔ معتبر بررسی می‌شود. یک عبارت ناموفق در تحلیل یا دامنهٔ نامعلوم، خودبه‌خود هموار محسوب نمی‌شود. SLSQP برای مدل هموار پیوسته پیشنهاد می‌شود و شواهد محلی آن ادعای بهینگی سراسری ایجاد نمی‌کند. چند هدف در مدل حفظ شده و هیچ حل‌گر ثبت‌شدهٔ تک‌هدفه برای آن مجاز نیست. برای ورودی چندهدفه مسیر کشف و محدودیت‌ها آشکار می‌شوند.

فیلد اختیاری `routing_requirement` در ثبت صورت‌بندی سه حالت auto، global_approximate و global_optimality_required دارد. تغییر آن در مدل ثبت‌شده revision تازه می‌خواهد. درخواست تضمین بهینگی فقط مسیرهای سازگار دقیق را مجاز می‌کند. در MILP فاصلهٔ توقف صفر اعمال و درخواست فاصلهٔ مثبت رد می‌شود. پاسخ موفق با چنین درخواست صریحی به نامزد بررسی‌شده و رکورد معتبر همان اجرای ثبت‌شدهٔ دارای وضعیت optimal وابسته است. گزارش ادعای حل‌گر، شدنی‌بودن و نبود اثبات مستقل ریاضی را تفکیک می‌کند.

### تعیین مجوز و اجرای مجدد کنترل در اعزام

پیش از query و صفحه‌بندی list_capabilities، مجموعهٔ کامل کارت‌های مجاز و علت رد هر کارت تعیین می‌شود. نسخه و import کتابخانه، اثرانگشت محیط منجمد، نوع مدل، زمان و FE باقی‌مانده، وضعیت صلاحیت و شناسهٔ دقیق Catalog بررسی می‌شوند. در اعزام، همان بررسی دوباره انجام می‌شود. مقدار زمان یا FE پیشنهادی فراخوانی مستقیم نمی‌تواند سقف منجمد کار را بالا ببرد. وجود مصرف قبلی نامعلوم زیر سقف سخت FE مسیر محاسبات جدید را مسدود می‌کند.

شناسهٔ `solver_id` برای Catalog با `implementation_id` و شناسهٔ کامل `config_id` و `catalog_hash` پیوند دارد. تنظیم نامعتبر جایگزین حدسی نمی‌شود. گزینه‌های MEALPY مطابق دامنه و صلاحیت موجود عرضه می‌شوند؛ برای جست‌وجوی سراسری تقریبی، مدل باید در حدود تک‌هدفه، قطعی، حقیقی، ۲ تا ۳۰ متغیر با کران متناهیِ متمایز و بدون قید عمومی قرار بگیرد. ELA اختیاری باقی مانده و در مسیر LP/MILP لازم نیست. سیاست پایلوت Catalog تغییری نکرده است.

برای تناقض کران یا جهت هدف نامعلوم، موتور همان کار به وضعیت waiting_user می‌رود، پرسش مشخص فارسی تولید می‌کند و فراخوانی محاسباتی بعدی در همان batch پذیرفته نمی‌شود. پس از پاسخ کاربر همان شناسهٔ کار ادامه می‌یابد.

### مسیرهای داده‌محور

در [structured_solver.py](../../src/p_mc_optimizer/agent/problems/structured_solver.py) قرارداد `agent.assignment_problem/1` برای ثبت تخصیص مربع کامل معرفی شد. ابزار read_data فایل را با alias همان job می‌خواند و ثبت صریح شناسهٔ سطر، معنای سطر و ستون، واحد هزینه، جهت کمینه و الزام یک‌به‌یک لازم است. ساخت از دادهٔ اصلی، متغیرهای دودویی برای هر جفت، دو مجموعه قید مساوی یک و هدف مجموع `costs[i][j]*x_i_j` تولید می‌کند. محدودیت‌های اندازه و AST مدل و ورودی CSV معتبر کنترل می‌شوند. قید اضافه‌ای که قرارداد پایه پوشش نمی‌دهد با دلیل سازگاری رد می‌شود. هش منبع، مشخصات فایل و نگاشت متغیر به سطر/ستون ذخیره می‌شوند. در verify_solution علاوه بر بررسی مدل عبارتی هزینه و یکتایی بر اساس فایل اصلی همان job بازحساب می‌شود.

دو آداپتور OR-Tools با شناسه‌های `ortools.routing.tsp_cycle` و `ortools.cp_sat.job_shop` ثبت شدند. run_solver در این دو مورد تنها مدل اجرایی دارای قرارداد دقیق checker و فایل معتبر را می‌پذیرد. محاسبه در پردازهٔ عددی موجود و با مهلت و مالکیت پردازهٔ همان invocation اجرا می‌شود. فایل با SHA-256 کنترل و کپی محدود می‌گردد؛ هیچ کد evaluator تولیدی مدل به‌عنوان آداپتور اجرا نمی‌شود. در TSP هزینه‌های صحیح، نامنفی و جهت‌دار، ظرفیت schema جواب و حد جمع امن کنترل می‌شود و بررسی مستقل دور را بازحساب می‌کند. در job-shop تقدم و ماشین، مدت، عدم هم‌پوشانی، پایان آخر و کامل‌بودن عملیات بررسی می‌شوند. پایان مهلت و جواب صرفاً شدنی از optimal جدا هستند. نصب موجود بدون OR-Tools ادامه دارد. افزودن افزونه به محیط دیگر مستلزم کار تازه است.

### ثبت شواهد و نمایش

[routing_records.py](../../src/p_mc_optimizer/agent/routing_records.py) دو رکورد append-only در ذخیره‌سازی فعلی ایجاد می‌کند. مدل، شناسه و هش فایل‌ها، اثرانگشت محیط، بودجه، سیاست، گزینه‌های مجاز/ردشده، دلیل و تصمیم قبل از محاسبه ثابت می‌مانند. نتیجهٔ اعزام، هویت و پارامتر واقعی روش، ارجاع اجرا و نامزد و سپس نتیجهٔ verify با هش تصمیم و نسخهٔ همان مدل پیوند می‌خورند. رکورد اولیه با نتیجه بازنویسی نمی‌شود. گزارش JSON، HTML و نمای کاربر از همین شواهد پایدار استفاده می‌کنند. گزارش‌های قدیمی فاقد این رکورد همچنان قابل بازخوانی‌اند. هیچ مهاجرت مخرب داده یا تغییر وابستگی پایه انجام نشد.

## ۳. شاهدهای پیش از حل

با عامل fixture و منع کامل اجرای solver/Python، مدل‌ها در API و مسیر واقعی ثبت شدند و list_capabilities روی همان job اجرا شد. شواهد `routing_decision.json` قبل از حل صادر شده‌اند.

| سناریو | خانوادهٔ تشخیص‌داده‌شده | نتیجهٔ تشخیص |
|---|---|---|
| P5-01 | linear | `scipy.linprog.highs` پیشنهاد شد |
| P5-02 صحیح و آمیخته | mixed_integer_linear | `scipy.milp.highs` در هر دو مدل؛ نوع B متفاوت حفظ شد |
| P5-03 | smooth_nonlinear | `scipy.minimize.slsqp` با حدود محلی |
| P5-04 | bounded_continuous | دو تنظیم مجزای Catalog در fixture صلاحیت mock مجازند؛ رتبهٔ برنده تحمیل نشده |
| P5-05 دو فایل هم‌نام | assignment | MILP دودویی، دو سنجهٔ هش و نگاشت متمایز |
| P5-06 نصب پایه | routing.tsp_cycle.v1 | DEPENDENCY_UNAVAILABLE |
| P5-06 نصب افزونه | routing.tsp_cycle.v1 | `ortools.routing.tsp_cycle` پیشنهاد شد |
| P5-07 نصب پایه | scheduling.job_shop.v1 | DEPENDENCY_UNAVAILABLE |
| P5-07 نصب افزونه | scheduling.job_shop.v1 | `ortools.cp_sat.job_shop` پیشنهاد شد |
| P5-10 دو مدل | linear | LP بدون کران مصنوعی؛ حل و طبقه‌بندی نتیجه هنوز اجرا نشده |

این جدول بازخوانی پیش از حل است و به معنای دستیابی به جواب‌های عددی مرجع نیست. [شواهد مسیر پایه](evidence/p5_problem_routing/base-routing-examples/evidence) · [شواهد مسیر افزونه](evidence/p5_problem_routing/addon-routing-examples/evidence)


## ۴. ماتریس پذیرش نهایی و نتایج واقعی

| معیار | نتیجه | شاهد |
|---|---|---|
| P5-01 | PASS | HiGHS LP، `x=2,y=2,f=10`، بررسی مستقل feasible، فیلدهای `mip_gap`، `objective_bound` و `nodes` تهی |
| P5-02 | PASS | HiGHS MILP صحیح `A=2,B=2,f=160`؛ آمیخته `A=3,B=5/3,f=520/3`؛ حفظ نوع متغیر و بازحساب هر دو |
| P5-03 | PASS | SLSQP `x=3,f=2`، converged، verified_feasible و not_proven |
| P5-04 | PASS | صلاحیت واقعی ۳ تنظیم با ۱۸ کنترل موفق، ABC دقیق منتخب از کارت‌های مجاز؛ `x=-1,y=1,f=-1`، فاصلهٔ مرجع صفر، بررسی مستقل موفق |
| P5-05 | PASS | دو اجرای MILP دودویی روی snapshotهای هم‌نام با هش متفاوت؛ فایل اصلی A→job2/B→job1/C→job3 و فایل جابه‌جاشده A→job1/B→job2/C→job3، هر دو هزینهٔ ۹ با بررسی مستقل فایل |
| P5-06 | PASS | OR-Tools واقعی، دور `0→1→3→2→0` با هزینهٔ ۸۰؛ هر سه کنترل درست؛ دور تکراری رد و هزینهٔ جهتی ۶ در برابر ۱۸ |
| P5-07 | PASS | OR-Tools CP-SAT، آخرین پایان ۵، هر شش کنترل صحیح؛ برنامهٔ ناقص و هم‌پوشان رد شدند |
| P5-08 | PASS | LP برای قید غیرخطی رد شد؛ دو fixture کران و جهت نامشخص با پرسش فارسی در همان job ادامه یافتند و اعزام عددی نامجاز صفر بود |
| P5-09 | PASS | FE سخت، زمان و سقف درخواست مستقیم، افزونهٔ غایب، تنظیم غیرمجاز و مصرف نامعلوم؛ ردها پیش از اجرای worker |
| P5-10 | PASS | HiGHS برای دو مدل متفاوت infeasible و unbounded ثبت کرد؛ درخواست ۰٫۰۱ ثانیه timed_out/unknown شد و سه وضعیت متمایز ماندند |
| P5-11 | PASS | چند هدف حفظ شد، هیچ حل‌گر ثبت‌شدهٔ اسکالر مجاز نبود و اعزام مستقیم رد شد |
| P5-12 | PASS | گزارش واقعی P5-01 روی همان job پس از شروع مجدد در JSON و HTML یکسان و نمای Streamlit منطبق؛ صفر تماس و اعزام تازه |

[CSV تمامی معیارها](evidence/p5_numerical_acceptance/acceptance-final.csv) · [جدول مصرف و جواب هر کار](evidence/p5_numerical_acceptance/numerical-results.csv) · [خلاصهٔ عددی](evidence/p5_numerical_acceptance/numerical-results.json) · [خلاصهٔ نهایی](evidence/p5_numerical_acceptance/summary-final.json)

### P5-01 تا P5-03

نتایج LP و MILP به ترتیب از سه مدل مستقل با نسخهٔ SciPy ۱٫۱۶٫۳ آمدند. هر سه حل‌گر وضعیت optimal گزارش کردند و مقدار هدف هر پاسخ با `verify_solution` بازحساب شد. مدل صحیح سود ۱۶۰ و مدل آمیخته سود ۱۷۳٫۳۳۳۳۳۳۳۳۳۳۳۳۳۴ داشتند؛ کران گزارش‌شدهٔ حل‌گر و مقدار هدف یکسان و MIP gap صفر بود. در LP همان fields مرتبط با MIP مقدار null دارند. SLSQP پس از ۵ ارزیابی تابع در حل و یک ارزیابی در بررسی به نقطهٔ ۳ رسید؛ `not_proven` مطابق دامنهٔ روش محلی حفظ شد. [P5-01](evidence/p5_numerical_acceptance/base/evidence/P5-01/report.json) · [P5-02 صحیح](evidence/p5_numerical_acceptance/base/evidence/P5-02-integer/report.json) · [P5-02 آمیخته](evidence/p5_numerical_acceptance/base/evidence/P5-02-mixed/report.json) · [P5-03](evidence/p5_numerical_acceptance/base/evidence/P5-03/report.json)

### P5-04، انتخاب سراسری تقریبی Catalog

سه تنظیم پیش از حل به‌صورت واقعی صلاحیت‌سنجی شدند. در ۱۸ کنترل، ۷۵۰۳ FE از رزرو ۹۰۰۰ FE مصرف و ۱۴۹۷ FE آزاد ماند، `charged_unknown=0` بود و هر سه کارت qualified شدند. زمان ثبت‌شدهٔ صلاحیت حدود ۱۵٫۱۶ ثانیه از حد ۱۲۰ ثانیه بود. هش هر ۱۸ تاریخچهٔ صلاحیت‌سنجی با گزارش ذخیره‌شده تطبیق داده شد. انتخاب بر پایهٔ قاعدهٔ نمونه‌گیری فریز‌شده با بذر ۱۴۰۵ از کارت‌های مجاز و مرتب‌شده صورت گرفت. روش منتخب `mealpy:swarm_based.ABC:OriginalABC` با نسخهٔ ۳٫۰٫۳، تنظیم کامل `2c4cf36fd0e40c2ef065e4ce80b34ce5a8084e271132bd30f852a03d1160c0c6` و پارامترهای `pop_size=30, epoch=100000, n_limits=50` است. اجرای اصلی از همان زوج و catalog_hash دقیق `9ae8451c5fc6f2fe3097f3d6b98416800f166f18abd7c4940b95ace800359e7e` استفاده کرد. حل ۵۵۰۱ FE و بازحساب یک FE داشت، جمعاً ۵۵۰۲ FE از سقف ۵۵۰۲. مقدار هدف -۱ با بازحساب مستقل شدنی و فاصلهٔ صفر از مرجع ثبت شد. سطح مدرک بهینگی `not_proven` باقی ماند. [صلاحیت](evidence/p5_numerical_acceptance/catalog/P5-04/qualification.json) · [تطبیق ۱۸ هش](evidence/p5_numerical_acceptance/catalog/raw-state-integrity.json) · [تصمیم و نتیجه](evidence/p5_numerical_acceptance/catalog/P5-04/routing_decision.json) · [گزارش](evidence/p5_numerical_acceptance/catalog/P5-04/report.json)

### P5-05، تخصیص دو فایل هم‌نام

هش فایل اصلی `7791f92e448f19630acdaeef21b79746d1420ce19a7417ccec5d3f9ee45ee0e7` و نسخهٔ جابه‌جاشده `c13e5aa840bca25dcf37c68069edc2031411de7e0e95e6e8c81c3f56934077da` بود. هر دو مدل از فایل همان job، ۹ متغیر دودویی و ۶ قید مساوی یک ساختند. نگاشت واقعی در جدول بالا آمده است. بررسی‌های عبارت، قید و هزینهٔ فایل اصلی به‌طور مستقل موفق شدند. هزینهٔ هر دو ۹ بود؛ برای هر کار دو FE معلوم در بررسی و شمار نامعلوم در HiGHS ثبت شد. [شاهد فایل اصلی](evidence/p5_numerical_acceptance/base/evidence/P5-05-original/reference-check.json) · [شاهد فایل جابه‌جاشده](evidence/p5_numerical_acceptance/base/evidence/P5-05-swapped/reference-check.json)

### P5-06 و P5-07، آداپتورهای اختیاری واقعی

هر دو از OR-Tools ۹٫۱۰٫۴۰۶۷ استفاده کردند. TSP با `PATH_CHEAPEST_ARC` و `GREEDY_DESCENT` دور به هزینهٔ ۸۰ رساند. بذر در درخواست ۱۴۰۵ و بذر مؤثر این آداپتور null است زیرا backend مربوط پارامتر بذر اعمال‌شده ندارد. وضعیت converged بود و بهینگی اثبات نشد. در CP-SAT، J1/M1 در [۰،۳]، J1/M2 در [۳،۵]، J2/M2 در [۰،۲] و J2/M1 در [۳،۴] ثبت شد. backend optimal و بررسی مستقل با کنترل کامل مدت، تقدم و ماشین موفق بود. پایان آخر ۵ است. نتیجهٔ بهینگی از گزارش solver می‌آید؛ checker صحت برنامه را احراز می‌کند. کنترل‌های منفی روی پاسخ دستکاری‌شده و دادهٔ جهت‌دار در فایل‌های reference-check ثبت شدند. [گزارش TSP](evidence/p5_numerical_acceptance/addon/evidence/P5-06/report.json) · [کنترل TSP](evidence/p5_numerical_acceptance/addon/evidence/P5-06/reference-check.json) · [گزارش زمان‌بندی](evidence/p5_numerical_acceptance/addon/evidence/P5-07/report.json) · [کنترل زمان‌بندی](evidence/p5_numerical_acceptance/addon/evidence/P5-07/reference-check.json)

### P5-08 تا P5-12، گاردها، وضعیت توقف و تاریخچه

کنترل‌های P5-08، P5-09 و P5-11 در مجموعهٔ آفلاین روی همان کد فریز‌شده اجرا شده‌اند. شاهدهای اولیهٔ آن‌ها در [شواهد کنترل‌ها](evidence/p5_problem_routing/mock-probe-evidence) باقی مانده‌اند. P5-10 سه اجرای واقعی مستقل داشت. مدل ناسازگار `solver_reported_infeasible`، مدل نامحدود `solver_reported_unbounded` و اجرای سوم `COMPUTE_TIMEOUT` با backend_status=unknown و verification=no_feasible_found داشتند. سقف درخواست سوم ۰٫۰۱ ثانیه بود، worker ثبت‌شده شروع شد و نتیجهٔ معتبر تولید نکرد. compute_seconds مرحلهٔ solve با خاتمه حدود ۰٫۰۱۲۴۴ ثانیه، شامل ۰٫۰۰۱۳۳ ثانیه cleanup بود؛ compute_seconds بررسی بدون نامزد ۰٫۱۳۵۷۳ ثانیه بود. زمان کل ابزارها (elapsed_seconds) به ترتیب ۰٫۰۳۷۴۳ و ۰٫۱۵۰۷۸ ثانیه ثبت شد. شمار FE اجرای متوقف‌شده نامعلوم ثبت شد. [ناشدنی](evidence/p5_numerical_acceptance/base/evidence/P5-10-infeasible/report.json) · [نامحدود](evidence/p5_numerical_acceptance/base/evidence/P5-10-unbounded/report.json) · [توقف](evidence/p5_numerical_acceptance/base/evidence/P5-10-timeout/report.json)

P5-12 روی اجرای واقعی LP کار `a4eb9978-16dc-4a80-9210-ea5e3fe010ab` بازگشایی شد. شمار تماس fixture قبل/بعد ۵، شمار اعزام عددی قبل/بعد ۲ و SHA-256 HTML `1f60d11232e9c68b7eaf16dfa457004bc64b9f796c8daa0c89607f7c4abef8ae` بود. JSON، HTML بایت‌به‌بایت و محتوای routing مشترک Streamlit تطابق داشتند. بازخوانی هیچ حل یا تماس تازه‌ای ایجاد نکرد. [رکورد بازگشایی](evidence/p5_numerical_acceptance/base/evidence/P5-01/replay.json) · [HTML واقعی نمونه](evidence/p5_numerical_acceptance/base/evidence/P5-01/report.html) · [نمای بازگشایی‌شدهٔ رابط](evidence/p5_numerical_acceptance/base/evidence/P5-01/reopened-ui-routing.html)

## ۵. مصرف واقعی و محیط

| مؤلفهٔ پذیرش اختصاصی | مصرف |
|---|---:|
| صلاحیت Catalog | ۷۵۰۳ FE معلوم / ۹۰۰۰ رزرو، ۰ مجهول شارژشده |
| حل و بررسی Catalog | ۵۵۰۲ FE معلوم / ۵۵۰۲ سقف |
| ۹ کار محیط پایه | ۱۳ FE معلوم (۵ حل، ۸ بررسی)، ۸ فراخوانی محاسباتی unmetered |
| ۲ کار OR-Tools | ۰ FE ثبت‌شدهٔ معلوم، ۴ فراخوانی محاسباتی unmetered |
| کل پذیرش اختصاصی با صلاحیت | ۱۳۰۱۸ FE معلوم |
| شمار واقعی کامل FE در کل | نامعلوم (حسابداری partial برای ۱۲ فراخوانی) |
| اعزام run_solver و verify_solution در ۱۲ کار | ۱۲ + ۱۲ |
| کنترل‌های صلاحیت | ۱۸ |
| زمان محاسبات ثبت‌شدهٔ ۱۲ کار (بدون صلاحیت) | ۵٫۶۵۸ ثانیه |
| تماس‌های fixture مدل | ۶۴ |
| تماس واقعی API مدل، تست اتصال واقعی، اجرای Performance Matrix | صفر |

شمار معلوم FE شامل ۵۵۰۶ FE حل و ۹ FE بررسی مستقل در کارها، و ۷۵۰۳ FE صلاحیت است. مجموع FE نامعلوم HiGHS/OR-Tools و اجرای timeout به‌عنوان صفر محاسبه نشده است. زمان‌های pytest مجموعه‌ها به دلیل اجرای مستقل و هم‌زمان جمع نمی‌شوند. مصرف اختصاصی از [دفتر عددی](evidence/p5_numerical_acceptance/numerical-results.json) استخراج شد. رگرسیون کامل نیز در چارچوب مجوز آفلاین اجرا شد؛ دفتر FE جامع و قابل تفکیک از mock برای همهٔ آزمون‌های قدیمی وجود ندارد و لذا عدد تجمعی FE رگرسیون ادعا نمی‌شود.

| آزمون | نتیجه | زمان | محیط |
|---|---|---:|---|
| پذیرش واقعی پایه P5 | ۹ PASS، ۲ deselected (افزونه) | ۷٫۶۷ ثانیه | پایه |
| پذیرش واقعی افزونه P5 | ۲ PASS، ۹ deselected (پایه) | ۲٫۹۵ ثانیه | addon |
| پذیرش واقعی Catalog | ۱ PASS | ۱۷٫۹۶ ثانیه | پایه |
| رگرسیون کامل آفلاین مخزن با P4 ثابت | ۱۴۵۷ PASS، صفر FAIL/ERROR، ۴ SKIP، ۱ deselected | ۶۹۴٫۰۵ ثانیه (۱۱ دقیقه و ۳۴ ثانیه) | پایه |
| کنترل‌های ساختاری قبلی P5 + رگرسیون مرتبط | ۱۰۵ PASS | ۱۶٫۶۱ ثانیه | پایه |
| کنترل‌های قبلی ساختاری/اعزام در افزونه | ۳۹ PASS | ۲٫۴۳ ثانیه | addon |

نسخهٔ Python 3.12.16، macOS arm64، SciPy 1.16.3، NumPy 1.26.0 و MEALPY 3.0.3 در محیط پایه و OR-Tools 9.10.4067 در محیط افزونهٔ جداگانه ثابت ماندند. نصب افزونه طبق lock انجام شده بود و محیط پایه فاقد OR-Tools است. رگرسیون با pytest و نشان `not live_provider` اجرا شد. سه آزمون Docker واقعی به دلیل DOCKER_CLI_UNAVAILABLE و یک آزمون resolver ویندوز روی macOS اجرا نشدند. آزمون علامت‌خوردهٔ live_provider نیز طبق دستور کار خارج از مجموعه بود. این موارد PASS اعلام نشده‌اند. شمار مجموعه‌های هم‌پوشان جمع نشده است.

[لاگ پایه](evidence/p5_numerical_acceptance/base-acceptance.log) · [لاگ افزونه](evidence/p5_numerical_acceptance/addon-acceptance.log) · [لاگ Catalog](evidence/p5_numerical_acceptance/catalog-acceptance.log) · [لاگ رگرسیون](evidence/p5_numerical_acceptance/full-offline-regression.log) · [JUnit رگرسیون](evidence/p5_numerical_acceptance/full-offline-regression.xml)

## ۶. فرمان بازتولید، شواهد و تحویل

روی نسخهٔ فریز‌شده یا HEAD عددی تأییدشده و محیط پایهٔ نصب‌شده:

```sh
export PYTHONPATH=src
export OPENBLAS_NUM_THREADS=1
export OMP_NUM_THREADS=1
# checkout پاک R4 دقیقاً edf02e1a298cdcc9b0a9df183772c7fecd1b2b79
export P4_RESEARCH_DIR=/path/to/r4-checkout
python -B -m pytest -q -p no:cacheprovider --tb=short -r fEs -m 'not live_provider'
```

فرمان‌های پذیرش عددی زیر برای بازبینی مستقل و با مجوز و پوشهٔ شواهد تازه‌اند. در این مأموریت هر دستور دقیقاً یک‌بار اجرا شد.

```sh
export P5_EVIDENCE_DIR=/path/to/new-p5-base-evidence
python -B -m pytest -vv -p no:cacheprovider --tb=short \
  tests/agent/p5_numeric_acceptance.py -k 'not native'
P5_EVIDENCE_DIR=/path/to/new-p5-catalog-evidence \
  python -B -m pytest -vv -p no:cacheprovider --tb=short tests/agent/p5_catalog_acceptance.py
# در Python 3.12 محیط افزونهٔ دارای lock
P5_EVIDENCE_DIR=/path/to/new-p5-addon-evidence \
  python -B -m pytest -vv -p no:cacheprovider --tb=short tests/agent/p5_numeric_acceptance.py -k native
```

همهٔ [شواهد انتشار](evidence/p5_numerical_acceptance/manifest.json) دارای SHA-256 اصل و نسخهٔ منتشرشده‌اند. رکوردهای routing، گزارش JSON و شواهد درج‌شده در HTML برای هر ۱۲ کار تطبیق داده شدند. فایل‌های کامل شواهد عددی و پایگاه‌های دادهٔ آزمون در محیط محلی باقی ماندند؛ DB، تاریخچهٔ خام پردازه و مسیرهای خصوصی دستگاه در انتشار نیامده‌اند. نمونه‌های عددی به دامنهٔ مسئله‌های تعریف‌شده در P5 محدودند. جست‌وجوی سراسری تقریبی و SLSQP ادعای تضمین سراسری ندارند. آداپتورهای unmetered زیر سقف سخت FE مجاز نیستند.

## ۷. جمع‌بندی

هر ۱۲ معیار و رگرسیون کامل در دامنهٔ نصب محلی آزموده‌شده موفق شدند. پذیرش و رگرسیون روی HEAD `3bbfd4c` اجرا شدند که کد آن با SHA فریز‌شدهٔ `4a7c07b` یکسان است. کامیت مستندات بعدی هیچ تغییری در کد یا آزمون‌ها ندارد. شاخهٔ مستقل `product/p5-problem-routing` برای بازبینی مستقل منتشر می‌شود. هیچ تغییر شاخه‌های پژوهشی، main/dev یا شاخهٔ استاد و هیچ ادغام یا انتشار Release انجام نشده است. پس از این تحویل، آغاز P6 به تصمیم جداگانهٔ مسئول فنی و نتیجهٔ بازبینی مستقل نیاز دارد.

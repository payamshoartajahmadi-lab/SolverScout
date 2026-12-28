# P10 · ثبت تجربه و سنجش پیشنهاد انتخاب‌گر

**P10 — READY_FOR_REVIEW** · هر هفت معیار نرم‌افزاری [سند P10](roadmap/P10_LEARNING_FA.md) برقرار است. ۴۱۱ آزمون آفلاین مرتبط گذشت. در دادهٔ مصنوعی، انتخاب‌گر ۱۴۴۰ تصمیم مرجع را بازتولید کرد. شواهد فعلی برای ادعای برتری پیشنهاد بر P5 در کارهای واقعی کافی نیست.

| موضوع | نتیجه | دامنه |
|---|---|---|
| پذیرش نرم‌افزاری | `PASS` | ۷ از ۷، در انتظار بازبینی مستقل |
| مجوز دادهٔ واقعی | `BLOCKED` | `P4_TRAINING_BLOCKED` برای هر دو بودجه، بدون مجوز و index معتبر |
| اعتبار علمی | `NOT_EVALUATED` | آزمون قراردادی مصنوعی و بازخوانی آمار ذخیره‌شده |
| فعال‌سازی | `BLOCKED` | انتخاب‌گر فقط در `off` و `observe` باقی می‌ماند. P5 و P7 مسیر واقعی را تعیین می‌کنند. |

[خلاصهٔ ماشینی](evidence/p10_selector_evaluation/summary.json) · [جدول پذیرش](evidence/p10_selector_evaluation/acceptance.csv) · [ریز آزمون‌ها](evidence/p10_selector_evaluation/tests.json) · [فهرست هش‌ها](evidence/p10_selector_evaluation/SHA256SUMS)

## مبنا و بازبینی داخلی P9

شاخهٔ `product/p10-selector-evaluation` از [نسخهٔ منتشرشدهٔ P9](https://github.com/payamshoartajahmadi-lab/SolverScout/commit/1e301e102565ec585341e626fb0ad4f60cfa624e) با SHA دقیق `1e301e102565ec585341e626fb0ad4f60cfa624e` ساخته شد. [کامیت کد آزموده‌شده](https://github.com/payamshoartajahmadi-lab/SolverScout/commit/cd1ad809e7591572c288e93523c5a7324db575f5) برابر `cd1ad809e7591572c288e93523c5a7324db575f5` است. کامیت مستندات پس از آزمون فقط گزارش و شواهد را اضافه می‌کند.

[طرح پیش از تغییر](evidence/p10_selector_evaluation/plan.json) نسخه‌های محیط، ورودی‌ها و سقف‌های صفر را ثبت کرده است. شناسهٔ کاتالوگ P8 برابر `c1b5e53c7dfdc47acba0cd20486927156a8be3f4e90330c660a0a07a297b624f` و SHA-256 طرح P9 برابر `d9a5df728063c509beb2c1dcdd404d785cc094224c4678892fffff127c71565e` است.

- [بازبینی داخلی](evidence/p10_selector_evaluation/p9-review.json) شامل ۲۳ آزمون P9، کنترل ۲۰ هش، بررسی ۶۳ گزارش و ۴۲ جفت کامل بود. با تغییر جداگانهٔ ارجاع بررسی مستقل، پیکربندی و بذر در نسخه‌های آزمایشی، هر ۱۸۹ نمونهٔ ناسازگار رد شدند. بازسازی چهار خروجی تحلیل با مرجع محلی و [روش بازخوانی P9](P9_REVIEW_FA.md) تطابق داشت. بازبینی مستقل بیرونی انجام نشده است.
- اعداد ۳۷۸٬۰۰۰ ارزیابی، ۲۱ پروفایل، ۱۰۵ اجرای حل‌گر و ۶۳ بررسی به **دور قبلی P9** تعلق دارند. نسبت برد، تساوی و باخت مسیر تطبیقی در برابر DE برابر ۱، ۱۵، ۵ و در برابر ABC برابر ۳، ۱۵، ۳ بود. برتری پایدار مشاهده نشد. مانع نرم‌افزاری برای شروع P10 پیدا نشد.
- هیچ‌یک از سوابق P9 برای آموزش استفاده نشد. در این مرحله شمار تماس واقعی مدل، اجرای حل‌گر، ارزیابی تازهٔ هدف، اجرای ماتریس، گردآوری داده و سطر آموزش واقعی همگی صفر بود.

## تفاوت قابل مشاهده برای کاربر

در حالت مشاهده، گزارش همان کار پیشنهاد انتخاب‌گر، روش و شناسهٔ تنظیم اجراشده، دلیل خودداری، وضعیت اجرا، نتیجهٔ بررسی و دلیل کنارگذاری را جدا نمایش می‌دهد. در حالت خاموش دلیل `SELECTOR_DISABLED` ثبت می‌شود. در هیچ حالت انتخاب‌گر اختیار تغییر اجرا ندارد.

1. [ثبت مشاهده](../../src/p_mc_optimizer/agent/selector_observation.py) و [دفتر تصمیم](../../src/p_mc_optimizer/agent/selector_records.py) پیش از استنتاج و اجرا، زمان قطع و هزینهٔ معلوم تا همان لحظه را ثبت می‌کنند. هزینهٔ مجهول صفر فرض نمی‌شود. سقف ابزار با زمان سپری‌شده یکسان گرفته نمی‌شود.
2. [نمای محلی نسخهٔ یک](../../src/p_mc_optimizer/agent/selector_experience.py) برای هر تصمیم یک سطر دارد. بخش پیش از حل شامل هویت مسئله و نسخه، محیط، سیاست، گزینه‌ها و تنظیم‌ها، منشأ ELA، سقف و مانده و هش مستقل است. نتیجه با ارجاع‌های همان کار، ترتیب ثبت، هش اجرا و نامزد و بررسی مستقل پیوند می‌خورد. نبود اجرای قابل انتساب، شکست، لغو، دادهٔ ناقص و اختلاف محیط یا تنظیم علت مجزا دارند. رکورد قدیمی بازنویسی نمی‌شود.
3. [گزارش JSON](../../src/p_mc_optimizer/agent/report.py) نمای ثابت را نگه می‌دارد. [نمایش مشترک رابط و HTML](../../src/p_mc_optimizer/agent/report_sections.py) از همان داده می‌خواند. جدول خلاصه پیشوند ۱۲ نویسه‌ای تنظیم را نشان می‌دهد و هویت کامل در جزئیات می‌ماند.
4. [خروجی پژوهشی](../../src/p_mc_optimizer/agent/selector_export.py) یک تابع محلی با نام `research_projection` است. مجوز صریح مالک باید `approved=True`، شناسهٔ همان کار، هش همان نما، هدف `offline_selector_research`، فهرست دقیق `FIELDS` و زیرمجموعهٔ غیرتکراری ارجاع‌های تصمیم را مشخص کند. خروجی پیش‌فرض صفر سطر است. در صورت مجوز، فقط سطرهای قابل انتساب با یک بررسی، مصرف ثبت‌شده و فیلدهای مجاز صادر می‌شوند. هش مجوز، دامنه، منشأ و هش سطرها در manifest می‌آید. متن، مکالمه، مسیر، فایل و کلید صادر نمی‌شود. این تابع انتقال خودکار، احراز هویت شخص ثالث یا اجازهٔ آموزش ایجاد نمی‌کند.
5. [بررسی ورودی واقعی](../../scripts/p10_intake.py) از کنترل‌های P4 و P6 برای منشأ، مجوز، index، خانواده، زمان، نگاشت نسخه‌دار، snapshot کاتالوگ، هزینهٔ پیش از حل و محیط استفاده می‌کند. بستهٔ مسدود در همان ابتدای مسیر متوقف شد. بررسی نگاشت و دفتر هزینه با قرارداد مصنوعی جدا آزمایش شد. مسیر مثبت با دادهٔ واقعی اجرا نشده است.

## پذیرش نرم‌افزاری

| معیار | نتیجه | مشاهده و شاهد |
|---|---|---|
| P10-01 | PASS | پیش و پس از حل یک سطر و یک هش پیش از حل باقی ماند. بررسی کار دیگر حتی پس از محاسبهٔ دوبارهٔ هش بیرونی رد شد. بازخوانی، لغو، شکست و رد درخواست در [آزمون کار](../../tests/agent/test_p10_experience.py) پوشش دارند. |
| P10-02 | PASS | [کنترل محرمانگی](evidence/p10_selector_evaluation/export-control.json) هر ۸ مجوز نامعتبر را رد کرد. یک سطر مصنوعی با مجوز درست صادر شد. تعداد نشانه‌های خصوصی و سطرهای آموزش هر دو صفر بود. |
| P10-03 | PASS | [ورودی P4](evidence/p10_selector_evaluation/intake.json) با کد خروج ۲ مسدود شد. [۲۴ آزمون](../../tests/test_p10_intake.py) شامل تغییر هش، تنظیم، زمان، منشأ، snapshot، محیط و فقدان مستقل هزینهٔ زمانی یا FE هستند. |
| P10-04 | PASS | تغییر امتیاز پنهان، هش آموزش و تصمیم پیش از حل را تغییر نداد. در [۱۶ کنترل هم‌ارزی](evidence/p10_selector_evaluation/replay/leakage_control.json) مسئلهٔ معادل با شناسهٔ دیگر رد شد. هم‌پوشانی منبع، شناسه و خانواده هم آزموده شد. |
| P10-05 | PASS | [۱۴۴۰ تصمیم](evidence/p10_selector_evaluation/replay/decisions.csv) با روش و شاهد R3 تطبیق داشت. نتیجهٔ شبیه‌سازی‌شدهٔ F پیش و پس از Holm در هر دو بودجه `FAIL` ماند. |
| P10-06 | PASS | [کنترل محصول](evidence/p10_selector_evaluation/product-control.json) با دو همسایه یا یک گزینه خودداری کرد. با سه مسئلهٔ مستقل، ترتیب DE، ABC، PSO و امتیازهای `3/20`، `1/5` و `1/4` حفظ شد. |
| P10-07 | PASS | [ردپای اجرای مصنوعی](evidence/p10_selector_evaluation/execution-control.json) در حالت خاموش، پیشنهاد متفاوت، اثر خراب و دادهٔ مجاز ناموجود یکسان بود. علت JSON و HTML تطبیق داشت. |

در کنترل آخر، پیکربندی DE با پیشوند `e1984096244b`، بذر ۱۴۰۵ و جواب `-1` ثابت ماند. دفتر ساختگی شامل ۵۰۰ واحد پروفایل، ۵۰۰ حل، ۱ بررسی و ۶ پیام مدلِ شبیه‌سازی‌شده است. این اعداد فقط برای مقایسهٔ رفتار برنامه‌اند. در حین توسعه، الزام به وجود فیلد اختیاری `feasible` در یکی از آزمون‌ها باعث رد نادرست نتیجهٔ معتبر شد. مطابق [قرارداد بررسی](../../src/p_mc_optimizer/agent/problems/verification.py)، وضعیت `verified_feasible` در بررسی و سطر نامزد لازم است و اگر پرچم اختیاری ثبت شده باشد باید با آن سازگار باشد. پس از اصلاح، همهٔ آزمون‌ها دوباره اجرا شدند.

## بازپخش ثابت و حدود نتیجه

[بازپخش R3](../../scripts/p10_replay.py) فقط E2 و F را پس از تطبیق [فهرست هش ورودی‌ها](evidence/p10_selector_evaluation/replay/input_manifest.json) می‌پذیرد. از هر مجموعه ۲۸۸۰ رکورد مصنوعی و ۸۶۴۰ ارجاع index در foldها بررسی شد. فایل runner فقط برای کنترل هش خوانده شد. هر دو بار بازپخش، هفت فایل یکسان تولید کرد.

| مجموعه | بودجه | کل / واجد شرایط / پیشنهاد | خودداری / شکست | میانگین NR سیاست / SBS / VBS | Gate 1 | Gate 2 شبیه‌سازی، خام و Holm |
|---|---:|---|---|---|---|---|
| E2 | ۱۰٬۰۰۰ | ۳۶۰ / ۳۶۰ / ۳۶۰ | ۰ / ۰ | `1/20 · 1/4 · 1/20` | PASS | PASS / PASS |
| E2 | ۲۰٬۰۰۰ | ۳۶۰ / ۳۶۰ / ۳۶۰ | ۰ / ۰ | `1/20 · 1/4 · 1/20` | PASS | PASS / PASS |
| F | ۱۰٬۰۰۰ | ۳۶۰ / ۳۶۰ / ۳۶۰ | ۰ / ۰ | `7/20 · 7/20 · 1/20` | PASS | FAIL / FAIL |
| F | ۲۰٬۰۰۰ | ۳۶۰ / ۳۶۰ / ۳۶۰ | ۰ / ۰ | `7/20 · 7/20 · 1/20` | PASS | FAIL / FAIL |

- در [هر fold](evidence/p10_selector_evaluation/replay/folds.csv)، یکی از چهار خانوادهٔ Sphere، Rosenbrock، Rastrigin و Ackley کنار گذاشته شد. ۲۷ مسئله برای آموزش مصنوعی و ۹ مسئله برای آزمون با بذرهای ۱۴۰۵ تا ۱۴۱۴ وجود داشت. هر خانواده در هر بودجه و مجموعه ۹۰ تصمیم واجد شرایط و ۹۰ پیشنهاد با صفر خودداری و شکست داشت. پیش‌پردازش و SBS فقط از بخش آموزش به دست می‌آیند. VBS با اطلاع از نتایج، صرفاً مرجع پس از اجراست. واحد مقایسهٔ آماری در هر بودجه ۳۶ مسئله است.
- [آمار بودجه‌ها](evidence/p10_selector_evaluation/replay/budgets.csv) با خروجی ثابت R4 و هر شش مقایسهٔ برنامه‌ریزی‌شده تطبیق داده شد. آزمون آماری تازه‌ای انجام نشد. در E2 اختلاف میانگین SBS منهای سیاست `1/5` و در F صفر است. Gate 2 رسمی در همهٔ ردیف‌ها `NOT_EVALUATED` است.
- برای E2 و F دفتر هزینهٔ پیش از تصمیم و نتیجهٔ متناظر P5 در دسترس نبود. [هر ۱۴۴۰ تصمیم](evidence/p10_selector_evaluation/replay/exclusions.csv) از مقایسه با P5 حذف شد. مخرج صفر و اختلاف با P5 نامعلوم است. برای گزینهٔ اجرا‌نشده امتیاز تولید نشد.
- [بازپخش جداگانهٔ محصول](../../src/p_mc_optimizer/selector/replay.py) از منطق فعلی P6 با حداقل سه همسایهٔ مستقل و دو گزینهٔ مشترک استفاده می‌کند. مثال P6 با شش درخواست مصنوعی، پنج درخواست واجد شرایط، پنج پیشنهاد، یک خودداری و یک شکست داشت. تنها دو جفت هم‌هزینه و بررسی‌شده میانگین NR برابر `1/4` برای هر سمت و اختلاف پیشنهاد منهای P5 برابر صفر دادند. نبود نتیجه، اختلاف هزینه، نبود مقدار تابع و کمبود گزینه هرکدام یک مورد را از مخرج حذف کردند. این مقادیر برای کنترل محاسبات ساخته شده‌اند و برآورد عملکرد واقعی نیستند.

## روش بازتولید آفلاین

محیط اجرا Python 3.12.16 روی macOS arm64 با وابستگی‌های [طرح](evidence/p10_selector_evaluation/plan.json) است. رگرسیون مرتبط با P2، P4 تا P10 و دستیار شامل **۴۱۱ قبولی، صفر شکست، صفر خطا و صفر پرش** در ۹۰٫۴۹ ثانیه بود. ۶۴ آزمون P10 در همین عدد هستند. کل مجموعهٔ پروژه خارج از این دامنه اجرا نشد. [آزمون بازپخش ثابت](../../tests/test_p10_replay.py) و [آزمون مقایسهٔ محصول](../../tests/test_p10_selector_replay.py) دو مسیر را مستقل پوشش می‌دهند.

از ریشهٔ مخزن، در محیط فعال پروژه با Python 3.12 و checkout تمیز مرجع پژوهشی در `P4_RESEARCH_DIR` اجرا کنید. در این دور ورودی مصنوعی از قبل موجود بود. دستور تولید fixture فقط برای بازسازی محلی فایل‌های آزمون مصنوعی است. اجرای ماتریس انجام نمی‌دهد. اگر مسیر ثابت موجود است، همان پوشهٔ والد E2 و F را به `FIXTURES` بدهید. نبود این متغیرها ممکن است به پرش آزمون‌ها بینجامد.

```sh
set -e
export PYTHONPATH="$PWD/src:$PYTHONPATH"
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
P4=docs/product/evidence/p4_selection_evaluation
E=docs/product/evidence/p10_selector_evaluation
OUT="$(mktemp -d)"
test "$(git -C "$P4_RESEARCH_DIR" rev-parse HEAD)" = edf02e1a298cdcc9b0a9df183772c7fecd1b2b79
test -z "$(git -C "$P4_RESEARCH_DIR" status --porcelain)"
export P6_RESEARCH_DIR="$P4_RESEARCH_DIR"
if test -z "$FIXTURES"
then
  FIXTURES="$OUT/synthetic"
  python -B "$P4/research-examples/generate_synthetic_examples.py" "$P4_RESEARCH_DIR" "$FIXTURES"
fi
export P6_FIXTURE_DIR="$FIXTURES/E2/input"
export P10_CONTROL_OUTPUT="$OUT/controls"
(cd "$E" && shasum -a 256 -c SHA256SUMS)
rc=0
python -B scripts/p10_intake.py --p4-dir "$P4/p4-observed-blocked" \
  --cutoff 2026-12-20T09:32:30.151151+00:00 > "$OUT/intake.json" || rc=$?
test "$rc" = 2
cmp "$E/intake.json" "$OUT/intake.json"
python -B scripts/p10_replay.py --fixtures-dir "$FIXTURES" --output-dir "$OUT/replay"
diff -r "$E/replay" "$OUT/replay"
python -B -m pytest -p no:cacheprovider -q --tb=short \
  tests/test_p10*.py tests/agent/test_p10*.py tests/test_p9*.py tests/agent/test_p9*.py \
  tests/test_p7_policy_ledger.py tests/agent/test_p7_adaptive_integration.py \
  tests/agent/test_p7_binding.py tests/agent/test_assistant_automatic.py \
  tests/test_p2_*.py tests/agent/test_p2_*.py tests/test_p4_selection_evaluation.py \
  tests/agent/test_p5_*.py tests/test_p6_selector*.py tests/agent/test_p6_*.py \
  tests/test_p8*.py tests/agent/test_p8*.py tests/agent/test_p7_request_ui.py
python -B - <<'PY'
import json
from pathlib import Path
from p_mc_optimizer.selector.replay import synthetic_report
root = Path("docs/product/evidence")
example = json.loads((root / "p6_evidence_selector/controls/example-three-neighbors.json").read_text())
expected = json.loads((root / "p10_selector_evaluation/product-control.json").read_text())
assert synthetic_report(example) == expected
PY
```

پیش از هر بررسی واقعی بعدی، منشأ و مجوز داده، نگاشت نسخه‌دار، هزینهٔ پردازش و طرح مقایسه باید تأیید شوند. فعال‌سازی محصول به تصمیم جداگانه دربارهٔ دامنه، پایش و بازگشت نیاز دارد. این تحویل در P10 متوقف می‌شود.

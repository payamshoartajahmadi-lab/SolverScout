# مقایسهٔ آماری زوجی سیاست‌ها با SBS

**آزمون نرم‌افزار با دادهٔ مصنوعی**

سلامت اجرا `COMPLETE` است. Gate 2 رسمی و نتیجهٔ پژوهش `NOT_EVALUATED` هستند.

| بودجه | Gate 1 | وضعیت تحلیل | Gate 2 شبیه‌سازی خام | شبیه‌سازی Holm | علت |
|---:|---|---|---|---|---|
| 10000 | PASS | EVALUATED | PASS | PASS | — |
| 20000 | PASS | EVALUATED | PASS | PASS | — |

Holm روی خانوادهٔ ثابت 6 مقایسه گزارش می‌شود. مقدار p برای 6 مقایسه در دسترس بود و 0 مقایسه مقدار p ندارد.

## بودجهٔ 10000

| سیاست | وضعیت | زوج کامل | برد / باخت / تساوی | میانگین d | نسبت مجموع‌ها | W مثبت | W منفی | p خام | p Holm |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|
| random_solver | EVALUATED | 36/36 | 23/12/1 | -17/600 | -17/120 | 276.0 | 354.0 | 4538205411/8589934592 | 1 |
| rule_based | EVALUATED | 36/36 | 0/12/24 | -1/10 | -1/2 | 0.0 | 78.0 | 1/2048 | 1/512 |
| ela_knn | EVALUATED | 36/36 | 24/0/12 | 1/5 | 1 | 300.0 | 0.0 | 1/8388608 | 3/4194304 |

- `random_solver` · خام `FAIL` (INSUFFICIENT_GAP_CLOSURE، NO_POSITIVE_DIRECTION، NOT_SIGNIFICANT) · Holm `FAIL` (INSUFFICIENT_GAP_CLOSURE، NO_POSITIVE_DIRECTION، NOT_SIGNIFICANT)

- `rule_based` · خام `FAIL` (INSUFFICIENT_GAP_CLOSURE، NO_POSITIVE_DIRECTION) · Holm `FAIL` (INSUFFICIENT_GAP_CLOSURE، NO_POSITIVE_DIRECTION)

- `ela_knn` · خام `PASS` (—) · Holm `PASS` (—)

سیاست‌های عبوری در شبیه‌سازی خام ela_knn و در تحلیل حساسیت Holm ela_knn هستند.

| سیاست | شاخص | بازهٔ صدکی ۹۵٪ | تکرار معتبر | وضعیت |
|---|---|---|---:|---|
| random_solver | delta_nr | -0.0383333333333 تا -0.0183333333333 | 10000/10000 | EVALUATED |
| random_solver | ratio_of_sums | -0.191666666667 تا -0.0916666666667 | 10000/10000 | EVALUATED |
| random_solver | mean_defined_ratios | 0.2125 تا 0.295833333333 | 10000/10000 | EVALUATED |
| rule_based | delta_nr | -0.1 تا -0.1 | 10000/10000 | DEGENERATE |
| rule_based | ratio_of_sums | -0.5 تا -0.5 | 10000/10000 | DEGENERATE |
| rule_based | mean_defined_ratios | 0 تا 0 | 10000/10000 | DEGENERATE |
| ela_knn | delta_nr | 0.2 تا 0.2 | 10000/10000 | DEGENERATE |
| ela_knn | ratio_of_sums | 1 تا 1 | 10000/10000 | DEGENERATE |
| ela_knn | mean_defined_ratios | 1 تا 1 | 10000/10000 | DEGENERATE |

| خانواده | سیاست | زوج کامل | برد / باخت / تساوی | میانگین d | میانهٔ d | نسبت مجموع‌ها | میانگین نسبت‌ها |
|---|---|---:|---|---:|---:|---:|---:|
| sphere | random_solver | 9/9 | 5/3/1 | -1/25 | 3/100 | -1/5 | 1/5 |
| rosenbrock | random_solver | 9/9 | 6/3/0 | -3/100 | 3/50 | -3/20 | 1/4 |
| rastrigin | random_solver | 9/9 | 6/3/0 | -1/75 | 3/50 | -1/15 | 19/60 |
| ackley | random_solver | 9/9 | 6/3/0 | -3/100 | 3/50 | -3/20 | 1/4 |
| sphere | rule_based | 9/9 | 0/3/6 | -1/10 | 0 | -1/2 | 0 |
| rosenbrock | rule_based | 9/9 | 0/3/6 | -1/10 | 0 | -1/2 | 0 |
| rastrigin | rule_based | 9/9 | 0/3/6 | -1/10 | 0 | -1/2 | 0 |
| ackley | rule_based | 9/9 | 0/3/6 | -1/10 | 0 | -1/2 | 0 |
| sphere | ela_knn | 9/9 | 6/0/3 | 1/5 | 3/10 | 1 | 1 |
| rosenbrock | ela_knn | 9/9 | 6/0/3 | 1/5 | 3/10 | 1 | 1 |
| rastrigin | ela_knn | 9/9 | 6/0/3 | 1/5 | 3/10 | 1 | 1 |
| ackley | ela_knn | 9/9 | 6/0/3 | 1/5 | 3/10 | 1 | 1 |

## بودجهٔ 20000

| سیاست | وضعیت | زوج کامل | برد / باخت / تساوی | میانگین d | نسبت مجموع‌ها | W مثبت | W منفی | p خام | p Holm |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|
| random_solver | EVALUATED | 36/36 | 23/12/1 | -17/600 | -17/120 | 276.0 | 354.0 | 4538205411/8589934592 | 1 |
| rule_based | EVALUATED | 36/36 | 0/12/24 | -1/10 | -1/2 | 0.0 | 78.0 | 1/2048 | 1/512 |
| ela_knn | EVALUATED | 36/36 | 24/0/12 | 1/5 | 1 | 300.0 | 0.0 | 1/8388608 | 3/4194304 |

- `random_solver` · خام `FAIL` (INSUFFICIENT_GAP_CLOSURE، NO_POSITIVE_DIRECTION، NOT_SIGNIFICANT) · Holm `FAIL` (INSUFFICIENT_GAP_CLOSURE، NO_POSITIVE_DIRECTION، NOT_SIGNIFICANT)

- `rule_based` · خام `FAIL` (INSUFFICIENT_GAP_CLOSURE، NO_POSITIVE_DIRECTION) · Holm `FAIL` (INSUFFICIENT_GAP_CLOSURE، NO_POSITIVE_DIRECTION)

- `ela_knn` · خام `PASS` (—) · Holm `PASS` (—)

سیاست‌های عبوری در شبیه‌سازی خام ela_knn و در تحلیل حساسیت Holm ela_knn هستند.

| سیاست | شاخص | بازهٔ صدکی ۹۵٪ | تکرار معتبر | وضعیت |
|---|---|---|---:|---|
| random_solver | delta_nr | -0.0383333333333 تا -0.0183333333333 | 10000/10000 | EVALUATED |
| random_solver | ratio_of_sums | -0.191666666667 تا -0.0916666666667 | 10000/10000 | EVALUATED |
| random_solver | mean_defined_ratios | 0.2125 تا 0.295833333333 | 10000/10000 | EVALUATED |
| rule_based | delta_nr | -0.1 تا -0.1 | 10000/10000 | DEGENERATE |
| rule_based | ratio_of_sums | -0.5 تا -0.5 | 10000/10000 | DEGENERATE |
| rule_based | mean_defined_ratios | 0 تا 0 | 10000/10000 | DEGENERATE |
| ela_knn | delta_nr | 0.2 تا 0.2 | 10000/10000 | DEGENERATE |
| ela_knn | ratio_of_sums | 1 تا 1 | 10000/10000 | DEGENERATE |
| ela_knn | mean_defined_ratios | 1 تا 1 | 10000/10000 | DEGENERATE |

| خانواده | سیاست | زوج کامل | برد / باخت / تساوی | میانگین d | میانهٔ d | نسبت مجموع‌ها | میانگین نسبت‌ها |
|---|---|---:|---|---:|---:|---:|---:|
| sphere | random_solver | 9/9 | 5/3/1 | -1/25 | 3/100 | -1/5 | 1/5 |
| rosenbrock | random_solver | 9/9 | 6/3/0 | -3/100 | 3/50 | -3/20 | 1/4 |
| rastrigin | random_solver | 9/9 | 6/3/0 | -1/75 | 3/50 | -1/15 | 19/60 |
| ackley | random_solver | 9/9 | 6/3/0 | -3/100 | 3/50 | -3/20 | 1/4 |
| sphere | rule_based | 9/9 | 0/3/6 | -1/10 | 0 | -1/2 | 0 |
| rosenbrock | rule_based | 9/9 | 0/3/6 | -1/10 | 0 | -1/2 | 0 |
| rastrigin | rule_based | 9/9 | 0/3/6 | -1/10 | 0 | -1/2 | 0 |
| ackley | rule_based | 9/9 | 0/3/6 | -1/10 | 0 | -1/2 | 0 |
| sphere | ela_knn | 9/9 | 6/0/3 | 1/5 | 3/10 | 1 | 1 |
| rosenbrock | ela_knn | 9/9 | 6/0/3 | 1/5 | 3/10 | 1 | 1 |
| rastrigin | ela_knn | 9/9 | 6/0/3 | 1/5 | 3/10 | 1 | 1 |
| ackley | ela_knn | 9/9 | 6/0/3 | 1/5 | 3/10 | 1 | 1 |

اختلاف هر زوج `d = S − P` و فاصلهٔ `g = S − V` است. `ratio_of_sums` برابر `sum(d)/sum(g)` و `mean_defined_ratios` میانگین `d/g` در زوج‌های دارای g مثبت است. صفرهای d در پوشش می‌مانند و فقط از رتبه‌بندی Wilcoxon حذف می‌شوند. اگر همهٔ اختلاف‌ها صفر باشند p برابر یک گزارش می‌شود.

شبیه‌سازی Gate 2 به حداقل ۳۰ زوج کامل، نسبت مجموع‌های دست‌کم ۰٫۳۰، میانگین اختلاف و تفاضل رتبهٔ مثبت و منفی هر دو مثبت و `p < 0.05` نیاز دارد.

۳۶ مسئله در چهار خانواده قرار دارند. هم‌بستگی درون خانواده و هم‌پوشانی دادهٔ آموزش LOFO تفسیر آزمون شرطی علامت‌ها را محدود می‌کنند. bootstrap درون سلول خانواده و بُعد و با پیش‌بینی‌های ثابت انجام می‌شود. این بازه‌ها عدم‌قطعیت آموزش دوباره یا تعمیم به خانواده‌های تازه را اندازه نمی‌گیرند.

تعریف اثر اصلی، آزمون دوطرفه و برخورد با تساوی و صفر، جهت بهبود، شمار زوج‌ها، خانوادهٔ شش‌تایی Holm و نقش توقف Gate 1، و طراحی bootstrap برای تحلیل واقعی در انتظار تأیید استادند.

شواهد بالادست در [validation.json](validation.json)، [summary.json](summary.json) و [policy_summary.json](policy_summary.json) آمده‌اند. جزئیات دقیق در [statistics.json](statistics.json) ثبت شده‌اند.
جدول‌های [سیاست‌ها](statistics.csv)، [زوج‌ها](statistical_pairs.csv) و [خانواده‌ها](family_statistics.csv) برای بازبینی در دسترس‌اند.

فرمان بازتولید با مسیر خروجی تازه

````sh
python -B scripts/eval_policies.py --matrix <P4_OUTPUT>/research-examples/E2/input/performance_matrix.jsonl --manifest <P4_OUTPUT>/research-examples/E2/input/benchmark_research.json --runner <P4_OUTPUT>/research-examples/E2/input/run_performance_matrix.py --seed-count 10 --data-kind synthetic --metadata <P4_OUTPUT>/research-examples/E2/input/performance_matrix.meta.json --references <P4_OUTPUT>/research-examples/E2/input/references.json --ela-path landscape_features --expected-commit 711236d1d737a0eee3869e2b549d65ff1c87cf48 --with-policies --with-statistics --output-dir <P4_OUTPUT>/p4-E2/analysis-replay
````

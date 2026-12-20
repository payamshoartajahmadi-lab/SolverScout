# مقایسهٔ سیاست‌های آفلاین — دادهٔ مصنوعی

وضعیت تحلیل `COMPLETE` است. Gate 2 و نتیجهٔ پژوهش `NOT_EVALUATED` هستند.

| بودجه | میانگین فاصلهٔ R2 | Gate 1 | وضعیت R3 | علت |
|---:|---:|---|---|---|
| 10000 | 0.2 | `PASS` | `EVALUATED` | — |
| 20000 | 0.2 | `PASS` | `EVALUATED` | — |

| بودجه | سیاست | وضعیت | زوج کامل | تصمیم مفقود | شکست | پایان مهلت | میانگین NR سیاست | نسبت مجموع‌ها | میانگین نسبت‌ها |
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|
| 10000 | random_solver | EVALUATED | 36 | 0 | 0 | 0 | 0.2783333333333333 | -0.14166666666666666 | 0.25416666666666665 |
| 10000 | rule_based | EVALUATED | 36 | 0 | 0 | 0 | 0.35 | -0.5 | 0.0 |
| 10000 | ela_knn | EVALUATED | 36 | 0 | 0 | 0 | 0.05 | 1.0 | 1.0 |
| 20000 | random_solver | EVALUATED | 36 | 0 | 0 | 0 | 0.2783333333333333 | -0.14166666666666666 | 0.25416666666666665 |
| 20000 | rule_based | EVALUATED | 36 | 0 | 0 | 0 | 0.35 | -0.5 | 0.0 |
| 20000 | ela_knn | EVALUATED | 36 | 0 | 0 | 0 | 0.05 | 1.0 | 1.0 |

نسبت مجموع‌ها (`ratio_of_sums`)، مجموع بهبود نسبت به SBS را بر مجموع فاصلهٔ SBS تا VBS تقسیم می‌کند. صورت کسر شامل سهم مسئله‌های کامل با فاصلهٔ صفر هم می‌شود. میانگین نسبت‌ها (`mean_defined_ratios`) فقط مسئله‌های با فاصلهٔ مثبت را در نظر می‌گیرد. مخرج صفر یا گروه ناقص در دادهٔ ماشین‌خوان با مقدار null و علت ثبت می‌شود.

در هر بودجه ۳۶ مسئله از چهار خانواده داریم و مسئله‌های هم‌خانواده ممکن است هم‌بسته باشند. هزینه و زمان از ردیف انتخاب‌شده خوانده می‌شوند. بازپخش آفلاین زمان استنتاج آنلاین یا اولین رسیدن به هدف را اندازه نمی‌گیرد.

تجمیع ده بذر، تفکیک بودجه‌ها، ترتیب تساوی، برخورد با فقدان نتیجه، شش ویژگی، k=3، مقیاس‌بندی و دو تعریف کاهش فاصله برای تحلیل واقعی در انتظار تأیید استادند.

جزئیات بودجه‌ها در [policy_summary.json](policy_summary.json) و شواهد R2 در [summary.json](summary.json) آمده‌اند.
برای بازسازی تصمیم‌ها از [تقسیم‌ها](policy_folds.json)، [پیش‌بینی‌ها](predictions.csv)، [امتیازهای مسئله‌ای](policy_instances.csv) و [خلاصهٔ گروه‌ها](policy_summary.csv) استفاده کنید.

فرمان بازتولید با پوشهٔ خروجی تازه

````sh
python -B scripts/eval_policies.py --matrix <P4_OUTPUT>/research-examples/E2/input/performance_matrix.jsonl --manifest <P4_OUTPUT>/research-examples/E2/input/benchmark_research.json --runner <P4_OUTPUT>/research-examples/E2/input/run_performance_matrix.py --seed-count 10 --data-kind synthetic --metadata <P4_OUTPUT>/research-examples/E2/input/performance_matrix.meta.json --references <P4_OUTPUT>/research-examples/E2/input/references.json --ela-path landscape_features --expected-commit 711236d1d737a0eee3869e2b549d65ff1c87cf48 --with-policies --output-dir <P4_OUTPUT>/p4-E2/analysis-replay
````

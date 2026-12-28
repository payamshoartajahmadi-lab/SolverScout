# تحلیل آفلاین SBS و VBS — دادهٔ مصنوعی

وضعیت تحلیل `COMPLETE` و نتیجهٔ پژوهش `NOT_EVALUATED` است. نوع داده از برچسب فراخواننده خوانده می‌شود.

شناسهٔ تولیدکننده `711236d1d737a0eee3869e2b549d65ff1c87cf48` و شناسهٔ تحلیل‌گر `edf02e1a298cdcc9b0a9df183772c7fecd1b2b79` است.

| بودجه | وضعیت تحلیل | میانگین NR برای SBS | میانگین NR برای VBS فرضی | میانگین فاصله | Gate 1 | علت |
|---:|---|---:|---:|---:|---|---|
| 10000 | `EVALUATED` | 0.25 | 0.05 | 0.2 | `PASS` | — |
| 20000 | `EVALUATED` | 0.25 | 0.05 | 0.2 | `PASS` | — |

در بودجهٔ 10000 میانگین فاصله به آستانهٔ ۰٫۱۰ رسید. این نتیجه فقط ظرفیت بهبود نسبت به SBS را نشان می‌دهد.

در بودجهٔ 20000 میانگین فاصله به آستانهٔ ۰٫۱۰ رسید. این نتیجه فقط ظرفیت بهبود نسبت به SBS را نشان می‌دهد.

| بودجه | ردیف‌ها | شمار | وضعیت اجراها | میانگین FE شارژشده | میانگین زمان دیواری موجود | شمار زمان‌های موجود | هدف ۰٫۱۰ | هدف ۰٫۰۱ |
|---:|---|---:|---|---:|---:|---:|---:|---:|
| 10000 | همهٔ ورودی‌ها | 1440 | `completed`=1440 | 9950.0 | 6.0 | 1440 | — | — |
| 10000 | SBS | 360 | `completed`=360 | 9950.0 | 6.0 | 360 | 120/360 | 0/360 |
| 10000 | VBS فرضی | 360 | `completed`=360 | 9950.0 | 6.0 | 360 | 360/360 | 0/360 |
| 20000 | همهٔ ورودی‌ها | 1440 | `completed`=1440 | 19950.0 | 6.0 | 1440 | — | — |
| 20000 | SBS | 360 | `completed`=360 | 19950.0 | 6.0 | 360 | 120/360 | 0/360 |
| 20000 | VBS فرضی | 360 | `completed`=360 | 19950.0 | 6.0 | 360 | 360/360 | 0/360 |

در تحلیل کامل هر بودجه ۳۶ مسئله از چهار خانواده داریم. مسئله‌های یک خانواده ممکن است هم‌بسته باشند و ۲۸۸۰ ردیف ورودی مشاهده‌های آماری مستقل نیستند. میانگین‌ها از NR ثبت‌شده می‌آیند. زمان و FE نخستین رسیدن به هدف `N/A` است.

فرض‌های تجمیع ده بذر، تعریف VBS، ترتیب تساوی، تفکیک بودجه‌ها و برخورد با شکست یا NR مفقود برای تفسیر رسمی دادهٔ واقعی در انتظار بررسی استادند.

شواهد R1 در [validation.json](validation.json) و [issues.csv](issues.csv) آمده‌اند. محاسبات، هش‌ها و محدودیت‌ها در [summary.json](summary.json) ثبت شده‌اند.
جدول‌های [تقسیم‌ها](folds.csv)، [مبناهای مسئله‌ای](baselines.csv) و [خلاصه‌ها](summary.csv) برای بودجه‌های محاسبه‌شده موجودند.

فرمان بازتولید با یک پوشهٔ خروجی تازه

````sh
python -B scripts/eval_policies.py --matrix <P4_OUTPUT>/research-examples/E2/input/performance_matrix.jsonl --manifest <P4_OUTPUT>/research-examples/E2/input/benchmark_research.json --runner <P4_OUTPUT>/research-examples/E2/input/run_performance_matrix.py --seed-count 10 --data-kind synthetic --metadata <P4_OUTPUT>/research-examples/E2/input/performance_matrix.meta.json --references <P4_OUTPUT>/research-examples/E2/input/references.json --ela-path landscape_features --expected-commit 711236d1d737a0eee3869e2b549d65ff1c87cf48 --output-dir '<new-output-dir>'
````

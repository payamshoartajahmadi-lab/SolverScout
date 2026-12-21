# نصب آفلاین SolverScout P3 FIX

بستهٔ منبع `p_mc_optimizer-2.3.0a2.zip` را در یک پوشهٔ تازه استخراج کنید. `MANIFEST.json` شناسهٔ کامیت منبع و SHA-256 فایل‌های بسته را ثبت می‌کند. در macOS یا Linux، با فایل checksum کنار ZIP می‌توانید پیش از استخراج، صحت دانلود را بررسی کنید.

```sh
shasum -a 256 -c p_mc_optimizer-2.3.0a2.zip.sha256
```

فرمان‌های زیر را از ریشهٔ پوشهٔ استخراج‌شده اجرا کنید. به Python 3.12 و پوشه‌ای از wheelهای سازگار با محیط نیاز دارید. در آن پوشه، وابستگی‌های `requirements.lock` و wheel ساخت `setuptools>=80` قرار می‌گیرند. برای نصب آفلاین، مسیر آن پوشه را در `P3_WHEELHOUSE` تعیین کنید. ZIP منبع، وابستگی‌های Python را همراه خود ندارد.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip --disable-pip-version-check install --no-index --find-links "$P3_WHEELHOUSE" -r requirements.lock
.venv/bin/python -m pip --disable-pip-version-check install --no-index --find-links "$P3_WHEELHOUSE" --no-deps .
.venv/bin/python -m pip --disable-pip-version-check check
.venv/bin/python -m p_mc_optimizer --version
P3_CHECK_DATA=$(mktemp -d)
.venv/bin/python -m p_mc_optimizer doctor --data-dir "$P3_CHECK_DATA"
```

این مسیر، نصب بسته، سلامت وابستگی‌ها، SQLite، FTS و سازگاری NumPy/Arrow را در مسیر دادهٔ مستقل بررسی می‌کند. اسکریپت پیش‌فرض `setup.sh` یک حل آزمایشی ۱٬۰۰۲ ارزیابی دارد. برای بازبینی محدود این بسته از فرمان‌های مستقیم بالا استفاده کنید. در این بازبینی، راه‌اندازی رابط، آماده‌سازی Catalog، حل نمونه و آزمون اتصال مدل اجرا نمی‌شوند.

HTMLهای ذخیره‌شدهٔ دمو را می‌توانید آفلاین باز کنید. راهنمای قبلی، سناریوها و محیط آزموده‌شدهٔ تحویل `2.3.0a1` را ثبت می‌کند. برای پذیرش زندهٔ نسخهٔ اصلاح‌شده، طرح باید با SHA تازه ساخته و جداگانه تأیید شود. [راهنمای نمایش P3](P3_INSTALL_DEMO_FA.md) · [طرح پذیرش زنده](P3_LIVE_ACCEPTANCE_FA.md)

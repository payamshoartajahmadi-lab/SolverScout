# مبنای توسعه عامل

- سند نسخه 1.0 با SHA-256 فایل `ea7bdd40efc46c13810ca018661a0950c5a6524fbbbdf020b31e3adb6f688608`.
- checkout اصلی `main` و SHA `92d1e2bee678faaef4f110cb9c972081f7e4b24e` با مبنای سند برابر بود. در آغاز، سرشاخهٔ `origin/dev` معادل همان درخت فایل بود. دو ZIP کاربر در index اصلی staged بودند.
- توسعه در worktree جدا روی `feature/single-agent-tools` از HEAD فعلی انجام می‌شود. دو ZIP و index اصلی جزو این تغییر نیستند.
- مسیر پیشین با ProblemInput و گراف ثابت حفظ می‌شود. موتور عامل از Repository و حفاظت محلی API، gateway و keyring، LangGraph، کتابخانه و supervisor عددی موجود استفاده می‌کند. قرارداد مسئله و ledger عامل مستقل‌اند.
- lock میزبان Python 3.12 و محیط Docker جدا ارزیابی می‌شوند. در شروع Docker CLI و برنامهٔ شناخته‌شدهٔ Docker در مک پیدا نشد.

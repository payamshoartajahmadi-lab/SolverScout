"""Explicit catalog preparation. Merely opening this page never schedules work."""
import re
import streamlit as st

_STATUS = {
    "preview": "پیش‌نمایش", "running": "در حال بررسی", "paused": "متوقف تا ادامه",
    "completed": "پایان بررسی", "partial": "بخشی از بررسی انجام شد", "cancelled": "لغو شد",
    "failed": "بررسی ناموفق", "blocked": "ادامه ممکن نیست",
}
_ROOT = "/catalog/portfolio"


def _cost(usage):
    return (f"شروع‌شده {usage['started_evaluations']:,} · مصرف نامعلوم منظورشده {usage['charged_unknown']:,} "
            f"· رزرو فعال {usage['reserved_active']:,}")


def portfolio_panel(attempt):
    with st.expander("آماده‌سازی گستردهٔ روش‌ها"):
        st.caption("پیش‌نمایش فقط موجودی محلی را بررسی می‌کند. آزمون عددی با تأیید شما شروع خواهد شد.")
        if st.button("ساخت پیش‌نمایش سبد", key="portfolio-preview"):
            plan = attempt("POST", f"{_ROOT}/preview")
            if plan:
                st.session_state["portfolio-id"] = plan["plan_id"]
        with st.form("portfolio-resume"):
            prior = st.text_input("شناسهٔ طرح قبلی", max_chars=64)
            if st.form_submit_button("بازخوانی طرح"):
                if re.fullmatch("[a-f0-9]{64}", prior):
                    st.session_state["portfolio-id"] = prior
                else:
                    st.error("شناسه باید ۶۴ نویسهٔ هگزادسیمال داشته باشد.")
        plan_id = st.session_state.get("portfolio-id")
        if not plan_id:
            return
        path = f"{_ROOT}/{plan_id}"
        plan = attempt("GET", path)
        if not plan:
            return
        state = plan["status"]
        overall = plan["counts"]
        selected = plan["selected_counts"]
        st.subheader(_STATUS.get(state, state))
        st.text(plan_id)
        st.caption(f"کل کاتالوگ · {overall['implementations']} پیاده‌سازی واجد صلاحیت با "
                   f"{overall['configurations']} تنظیم در {overall['families']} خانواده · "
                   f"{overall['pilot_compatible']} تنظیم سازگار با پایلوت ۵۰۰")
        st.write(f"از {len(plan['targets'])} هدف، {selected['implementations']} پیاده‌سازی با "
                 f"{selected['configurations']} تنظیم در {selected['families']} خانواده آماده است. "
                 f"{selected['pilot_compatible']} تنظیم با پایلوت ۵۰۰ سازگار است.")
        st.caption("مصرف پیش از طرح · " + _cost(plan["previous_usage"]))
        st.caption("مصرف این طرح · " + _cost(plan["usage"]))
        st.dataframe([{"روش": t["implementation_id"], "وضعیت": t["status"], "اقدام": t["action"],
                       "مانع": t.get("reason") or "—", "شناسهٔ تنظیم": t["config_id"]}
                      for t in plan["targets"]], hide_index=True)
        for i, batch in enumerate(plan["batches"], 1):
            label = "پایه" if batch["scope"] == "base" else "گواهی عددی"
            st.text(f"دستهٔ {i} · {label} · {len(batch['config_ids'])} تنظیم · "
                    f"{batch['max_evaluations']:,} ارزیابی · {batch['max_seconds']} ثانیه · {batch['status']}")
        st.json({k: plan[k] for k in ("catalog_hash", "environment", "batches", "exclusions")}, expanded=False)
        if plan.get("error_code"):
            st.error(plan["error_code"])
        caps = {k: plan[k] for k in ("max_evaluations", "max_seconds")}
        if state in ("preview", "paused") and plan["batches"]:
            consent = st.checkbox(
                f"آزمون محلی تا {caps['max_evaluations']:,} ارزیابی و {caps['max_seconds']:,} ثانیه را تأیید می‌کنم.",
                key=f"approve-{plan_id}-{state}",
            )
            if st.button("شروع بررسی" if state == "preview" else "ادامهٔ همان طرح", disabled=not consent):
                if attempt("POST", path + "/approve", caps):
                    st.rerun()
        if state in ("running", "paused", "preview"):
            if st.button("انصراف از طرح" if state == "preview" else "لغو ادامهٔ بررسی"):
                if attempt("POST", path + "/cancel"):
                    st.rerun()
        if state == "running":
            st.button("تازه‌سازی وضعیت طرح")


def evidence_panel(attempt):
    with st.expander("تطبیق ادعای منابع محلی با روش‌های نصب‌شده"):
        st.caption("ادعای مستندات به‌تنهایی مجوز اجرا یا امتیاز روش ایجاد نمی‌کند. "
                   "سازگاری با مسئله پس از ثبت صورت‌بندی بررسی می‌شود.")
        offset = st.number_input("شروع از سند", min_value=1, value=1, step=10, key="p8-document-offset") - 1
        if not st.button("بررسی محلی شواهد", key="p8-evidence"):
            return
        page = attempt("GET", f"/agent/method-evidence?offset={offset}&limit=10")
        if not page:
            return
        for error in page["errors"]:
            st.warning(error["reason"])
        if not page["items"]:
            st.info("در این صفحه شاهد دارای عنوان کلاس پیدا نشد. آمادگی عددی روش‌ها مستقل است.")
        if page["has_next"]:
            st.caption(f"برای صفحهٔ بعد از سند {offset + 11} شروع کنید.")
        for item in page["items"]:
            match = item["match"]
            st.text(item["claim"]["class_path"])
            st.caption(f"منبع {item['source_id']} · نسخهٔ نصب {match['installed_version'] or 'نامشخص'} · "
                       f"تطبیق {match['reason']}")
            if item["stale"]:
                st.warning("شاهد قدیمی است. سیاست سخت‌گیرانه آن را کنار می‌گذارد.")
            if item["conflicts"] or item["conflicting_values"]:
                st.warning("ادعاهای متفاوت نیاز به بررسی دارند.")
            for config in item["configurations"]:
                label = "دارای صلاحیت" if config["eligible"] else config["reason"]
                st.text(f"{label} · {config['config_id']}")
            st.json(item, expanded=False)

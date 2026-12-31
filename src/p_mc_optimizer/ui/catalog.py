"""Browse the installed catalog and explicitly qualify solver configurations."""

from __future__ import annotations

import json
from math import ceil
from urllib.parse import urlencode
from uuid import uuid4

import streamlit as st

CATALOG_ROUTE = "/catalog/implementations"
CONFIGURATIONS_ROUTE = "/catalog/configurations"
STATUSES = {
    "discovered": "کشف‌شده",
    "needs_configuration": "نیازمند پیکربندی",
    "qualified": "تأییدشده",
    "rejected": "ردشده",
    "disabled": "غیرفعال",
}
ACTIVE_BATCH = {"queued", "running"}


def _catalog_counts(result):
    columns = st.columns(3)
    columns[0].metric("کشف‌شده", result.get("discovered_count", 0))
    columns[1].metric("تأییدشده", result.get("qualified_count", 0))
    columns[2].metric("غیرفعال", result.get("counts", {}).get("disabled", 0))
    if "qualified_configuration_count" in result:
        st.caption(f"پیکربندی‌های تأییدشده · {result['qualified_configuration_count']}")


def configuration_label(row):
    label = row["class_name"]
    config = row.get("configuration")
    if not config:
        return label
    parameters = {item["name"]: item["value"] for item in config.get("parameters", [])}
    name = "pop_size" if "pop_size" in parameters else next(iter(parameters), None)
    details = [label]
    if name is not None:
        details.append(f"{name}={parameters[name]}")
    details.append(row["config_id"][:8])
    if row.get("is_default"):
        details.append("پیش‌فرض")
    return " · ".join(details)


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("نام پارامتر تکراری است.")
    return obj


def _configuration_panel(attempt, implementations):
    if not implementations:
        return ()
    methods = {row["implementation_id"]: row for row in implementations}
    st.subheader("پیکربندی‌های یک روش")
    implementation = st.selectbox("پیاده‌سازی", methods, index=None, format_func=lambda key: methods[key]["class_name"])
    if implementation is None:
        return ()
    with st.form(f"register-configuration:{implementation}", clear_on_submit=False):
        text = st.text_area("پارامترهای جایگزین (JSON)", "{}", max_chars=4096, placeholder='{"pop_size": 40}')
        if st.form_submit_button("ثبت پیکربندی"):
            try:
                overrides = json.loads(text, object_pairs_hook=_unique_object)
                if not isinstance(overrides, dict) or not all(
                    value is None or type(value) in (bool, int, float, str) for value in overrides.values()
                ):
                    raise ValueError("پارامترها باید مقادیر سادهٔ یک شیء JSON باشند.")
                json.dumps(overrides, allow_nan=False)
            except ValueError as error:
                st.error(f"پارامترها نامعتبرند. {error}")
            else:
                if attempt("POST", CONFIGURATIONS_ROUTE, {
                    "implementation_id": implementation, "overrides": overrides,
                }) is not None:
                    st.success("پیکربندی ثبت شد. وضعیت تأیید را در فهرست ببینید.")

    params = {"implementation_id": implementation, "limit": 25}
    page = attempt("GET", f"{CONFIGURATIONS_ROUTE}?{urlencode(params)}")
    if not page:
        return ()
    if page["total"] > params["limit"]:
        index = st.number_input("صفحهٔ پیکربندی‌ها", 1, ceil(page["total"] / params["limit"]),
                                key=f"configuration-page:{implementation}:{page['total']}")
        if index > 1:
            params["offset"] = (index - 1) * params["limit"]
            page = attempt("GET", f"{CONFIGURATIONS_ROUTE}?{urlencode(params)}")
    items = (page or {}).get("items", ())
    for row in items:
        config_id = row["config_id"]
        disabled = row["disabled"]
        status = ("ثبت‌شده، در انتظار تأیید" if row["status"] == "discovered" and not row.get("is_default")
                  else STATUSES.get(row["status"], row["status"]))
        with st.expander(f"{configuration_label(row)} · {status}"):
            st.text(config_id)
            st.json(row["configuration"], expanded=False)
            if row.get("implementation_disabled"):
                st.caption("پیاده‌سازی غیرفعال است.")
            if st.button("فعال‌کردن" if disabled else "غیرفعال‌کردن", key=f"config-availability:{config_id}"):
                if attempt("PUT", f"{CONFIGURATIONS_ROUTE}/{config_id}/availability",
                           {"expected_disabled": disabled, "disabled": not disabled}) is not None:
                    st.rerun()
    return items


def _qualification_monitor(attempt, batch_id):
    @st.fragment(run_every=2)
    def monitor():
        batch = attempt("GET", f"/catalog/qualifications/{batch_id}")
        if not batch:
            return
        st.text(f"{batch_id} · {batch['status']}")
        used = batch.get("started_evaluations", 0)
        limit = batch.get("max_evaluations", 0)
        st.caption(
            f"FE آزمون سازگاری · {used:,} / {limit:,} | "
            f"مصرف نامعلوم · {batch.get('charged_unknown', 0):,}"
        )
        if batch.get("cancel_requested"):
            st.info("درخواست لغو ثبت شد.")
        elif batch["status"] in ACTIVE_BATCH:
            if st.button("لغو آزمون سازگاری", key=f"cancel-qualification:{batch_id}"):
                attempt("POST", f"/catalog/qualifications/{batch_id}/cancel", idempotency_key=str(uuid4()))
                st.rerun(scope="app")
        for report in batch.get("reports", []):
            with st.expander(f"{report.get('config_id', report.get('base_config_id'))} · {report['status']}"):
                st.json(report, expanded=False)
        if batch["status"] not in ACTIVE_BATCH and st.button("بازخوانی وضعیت کاتالوگ"):
            st.rerun(scope="app")

    monitor()


def _qualification_actions(attempt, result, configurations=()):
    scope = st.selectbox("نوع تأیید", ["base", "budget_horizon.v1"], format_func=lambda value: {
        "base": "تأیید سازگاری پایه", "budget_horizon.v1": "آزمون تنظیم اجرا با بودجه",
    }[value])
    adapted = scope == "budget_horizon.v1"
    explicit = {row["config_id"]: row for row in configurations}
    options = {
        row["config_id"]: row
        for row in [*result.get("suggested_configurations", []), *configurations]
        if row.get("config_id") and (
            row.get("status") == "qualified" and row.get("budget_policy_status") == "NUMERIC_POLICY_QUALIFICATION_REQUIRED"
            if adapted else row.get("status") in {"discovered", "rejected"}
            or row.get("status") == "qualified" and row["config_id"] in explicit
        )
    }
    st.subheader("آزمون سازگاری پیکربندی‌ها")
    st.caption("آزمون‌ها با مسائل نمونه و در فرایند عددی جدا اجرا می‌شوند. مصرف آن‌ها مستقل از اجراهای حل است.")
    if options:
        selected = st.multiselect(
            "پیکربندی‌ها", list(options), key=f"qualification-configs:{scope}:{result.get('catalog_hash')}",
            format_func=lambda config_id: configuration_label(options[config_id]),
            max_selections=8,
        )
        seconds = 300 if adapted else st.number_input("سقف زمان آزمون (ثانیه)", 1, 120, 120)
        quota = result.get("budget_policy_fe_per_config" if adapted else "qualification_fe_per_config",
                           31996 if adapted else 3000) * len(selected)
        st.caption(f"{len(selected)} پیکربندی · حداکثر {quota:,} FE و {seconds} ثانیه")
        if st.button("شروع آزمون سازگاری", type="primary", disabled=not selected):
            data = {"config_ids": selected, "max_seconds": seconds, "scope": scope}
            pending = st.session_state.get("pending_qualification")
            if not pending or pending["payload"] != data:
                pending = {"payload": data, "key": str(uuid4())}
                st.session_state.pending_qualification = pending
            batch = attempt("POST", "/catalog/qualifications", data, idempotency_key=pending["key"])
            if batch:
                st.session_state.qualification_id = batch["qualification_id"]
                st.session_state.pop("pending_qualification", None)
                st.rerun()
    else:
        st.info("پیکربندی پیشنهادی در انتظار آزمون وجود ندارد.")
    if batch_id := st.session_state.get("qualification_id"):
        _qualification_monitor(attempt, batch_id)


def catalog_page(attempt):
    st.header("الگوریتم‌ها")
    st.caption("کلاس‌های کتابخانهٔ نصب‌شده و وضعیت پیکربندی‌هایی که این محیط می‌تواند اجرا کند.")
    from p_mc_optimizer.ui.preparation import preparation_panel
    preparation_panel(attempt)
    from .portfolio import portfolio_panel
    portfolio_panel(attempt)
    if st.button("بازخوانی کتابخانهٔ نصب‌شده"):
        if attempt("POST", "/catalog/discover", idempotency_key=str(uuid4())) is not None:
            st.rerun()
    result = attempt("GET", f"{CATALOG_ROUTE}?limit=1")
    if result is None:
        return
    _catalog_counts(result)
    if result.get("library_version"):
        st.caption(f"MEALPY · {result['library_version']}")
    columns = st.columns(3)
    query = columns[0].text_input("جست‌وجوی نام یا شناسه", max_chars=150).strip()
    family = columns[1].selectbox("خانواده", ["", *result.get("family_ids", [])],
                                 format_func=lambda value: value or "همه")
    status = columns[2].selectbox("وضعیت", ["", *STATUSES],
                                 format_func=lambda value: STATUSES.get(value, "همه"))
    compatible = st.checkbox("فقط سازگار با پایلوت ۵۰۰ FE")
    filters = {key: value for key, value in {
        "query": query, "family": family, "status": status,
        "pilot_500_compatible": "true" if compatible else "",
    }.items() if value}
    size = 25
    params = {"limit": size, **filters}
    page = attempt("GET", f"{CATALOG_ROUTE}?{urlencode(params)}") if filters else None
    if filters and page is None:
        return
    total = (page or result).get("total", 0)
    if total > size:
        index = st.number_input("صفحه", 1, ceil(total / size), key=f"catalog-page:{query}:{family}:{status}:{compatible}")
        params["offset"] = (index - 1) * size
        if index > 1:
            page = None
    page = page or attempt("GET", f"{CATALOG_ROUTE}?{urlencode(params)}")
    if page and page.get("items"):
        for item in page["items"]:
            name = item["class_name"]
            state = STATUSES.get(item["status"], item["status"])
            with st.expander(f"{name} · {state}"):
                st.text(item["implementation_id"])
                st.caption(f"خانواده {item['family_id']} · MEALPY {item['library_version']}")
                if item.get("reason"):
                    st.text(item["reason"])
                if item.get("config_id"):
                    st.text(f"پیکربندی · {item['config_id']}")
                if item.get("configuration"):
                    st.json(item["configuration"], expanded=False)
                if report := item.get("qualification"):
                    st.caption(
                        "سازگار با پایلوت ۵۰۰ FE" if report.get("pilot_500_compatible")
                        else "سازگاری پایلوت ۵۰۰ FE ثبت نشده است."
                    )
                    st.json(report, expanded=False)
                if item.get("budget_policy_status") not in (None, "not_applicable"):
                    st.caption("تنظیم اجرا با بودجه تأیید شده است." if item["budget_policy_status"] == "qualified"
                               else "تنظیم اجرا با بودجه به آزمون جداگانه نیاز دارد.")
                    if item.get("budget_policy_qualification"):
                        st.json(item["budget_policy_qualification"], expanded=False)
    elif page is not None:
        st.info("الگوریتمی با این فیلترها پیدا نشد.")
    configs = _configuration_panel(attempt, (page or {}).get("items", ()))
    _qualification_actions(attempt, result, configs)

"""Scoped, deterministic research for the agent. No model calls are made here."""

from __future__ import annotations

from hashlib import sha256
import re
import sqlite3
from time import monotonic

from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.research.search import SEARCH_ERROR_MESSAGES
from p_mc_optimizer.research.contracts import SearchHit, SourceRule, SourceSnapshot
from p_mc_optimizer.research.evidence import keywords
from p_mc_optimizer.research.extraction import metadata_date
from p_mc_optimizer.research.library_retrieval import LibraryRetriever, _by_source, _passages, target_sections
from p_mc_optimizer.research.library_store import LibraryEntry
from p_mc_optimizer.research.source_policy import SourcePolicy, SourcePolicyError, effective_permissions
from p_mc_optimizer.research.transport import ResearchError


_STARTING_RULES = (
    ("mealpy_docs", "مستندات MEALPY", "mealpy.readthedocs.io", "/en/latest"),
    ("scipy_docs", "مستندات SciPy", "docs.scipy.org", "/doc/scipy"),
    ("ortools_docs", "مستندات OR-Tools", "developers.google.com", "/optimization"),
    ("pymoo_docs", "مستندات pymoo", "pymoo.org", "/"),
)
_CLASS_HEADING = re.compile(r"^## ([A-Za-z_][A-Za-z0-9_.]{0,255})\n\n", re.MULTILINE)
_CAMEL_WORDS = re.compile(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+")


def initial_source_rules():
    """Offer presets for explicit activation. Keep existing source revisions intact."""
    return tuple(SourceRule(source_id=key, label=label, hostname=hostname, path_prefixes=(path,),
                            source_kind="official_docs", enabled=False)
                 for key, label, hostname, path in _STARTING_RULES)


def freeze_policy(settings, source_policy_id=None, *, source_ids=None, allow_search=True,
                  allow_web=True, max_age_hours=168, allow_stale=False, library=None):
    try:
        revision = int(source_policy_id) if source_policy_id is not None else None
    except (ValueError, TypeError):
        raise ApiError(422, "INVALID_SOURCE_POLICY", "شناسهٔ سیاست منابع معتبر نیست.") from None
    snapshot = settings.get_sources(revision)
    current = settings.get_sources()
    active = {rule.source_id for rule in snapshot.active_sources} & {
        rule.source_id for rule in current.active_sources
    }
    selected = sorted(active) if source_ids is None else sorted(set(source_ids))
    if not set(selected).issubset(active):
        raise ApiError(409, "SOURCE_NOT_ALLOWED", "یک یا چند منبع انتخاب‌شده مجاز نیست.")
    profile = settings.get_profile()
    seeds = {}
    if library is not None:
        with library.connect() as conn:
            for source_id in selected:
                config = library.source_config(conn, source_id)
                if config and library.configuration_is_current(conn, config, current):
                    seeds[source_id] = {"revision": config.revision, "urls": list(config.seed_urls)}
    return {
        "source_snapshot": snapshot.model_dump(mode="json"),
        "source_ids": selected, "allow_search": bool(allow_search), "allow_web": bool(allow_web),
        "allow_stale": bool(allow_stale), "max_age_hours": max_age_hours, "search_profile_revision": profile.revision,
        "seeds": seeds,
    }


class _IntersectedScope:
    """Require every requested URL, redirect and robots request to be allowed twice."""

    def __init__(self, frozen, settings):
        self.frozen, self.settings = frozen, settings

    def authorize(self, url, source_ids, **kwargs):
        canonical, source_id = self.frozen.authorize(url, source_ids, **kwargs)
        current = SourcePolicy(self.settings.get_sources())
        current.authorize(canonical, (source_id,), **kwargs)
        return canonical, source_id


class _FetchSession:
    def __init__(self, library, settings, scope, limits, deadline, cancelled, reserve_fetch, invocation_id):
        self.store = library.research_store
        self.policy, self.limits = scope, limits
        self.job_id = invocation_id
        self.deadline, self.cancelled, self.reserve_fetch = deadline, cancelled, reserve_fetch
        self.sanitize = settings.sanitize
        self.requests, self.bytes, self.document_attempts = 0, 0, 0
        self.last_status = None

    def timeout(self):
        if self.cancelled():
            raise ResearchError("RESEARCH_CANCELLED")
        left = self.deadline - monotonic()
        if left <= 0:
            raise ResearchError("RESEARCH_BUDGET_EXHAUSTED")
        return min(left, self.limits.request_timeout_seconds)

    def add_active(self, elapsed):
        # The agent invocation ledger measures the whole request including extraction.
        pass

    def get(self, transport, kind, key, url, max_bytes, conditional):
        timeout = self.timeout()
        if self.requests >= self.limits.max_http_requests:
            raise ResearchError("RESEARCH_BUDGET_EXHAUSTED")
        if kind == "fetch":
            max_bytes = min(max_bytes, self.limits.max_total_bytes - self.bytes)
            if max_bytes <= 0 or not self.reserve_fetch():
                raise ResearchError("RESEARCH_BUDGET_EXHAUSTED")
            self.document_attempts += 1
        self.requests += 1
        try:
            response = transport.get(url, timeout, max_bytes, conditional)
        except ResearchError as exc:
            if kind == "fetch" and exc.code == "RESEARCH_DATA_LIMIT":
                self.bytes += max_bytes
            raise
        if kind == "fetch":
            self.bytes += len(response.body)
            self.last_status = response.status
        return response


def _best_passage(document, text, query):
    query_words = keywords(query)
    headings = []
    for heading in _CLASS_HEADING.finditer(text):
        name = heading[1].rsplit(".", 1)[-1]
        words = keywords(name) | {value.lower() for value in _CAMEL_WORDS.findall(name)}
        if not words & query_words:
            continue
        score = (name.lower() in query_words, len(words & query_words), name.startswith("Original"))
        headings.append((score, heading[1], heading.start()))
    if headings:
        _, section, offset = max(headings, key=lambda item: (*item[0], -item[2]))
        target = next((row for row in target_sections(text, section) if row["start"] == offset), None)
        if target:
            return offset, min(target["end"], offset + 1500), section
    ranges = _passages(document, text, {"text": query, "purpose": "agent_search"}, {})
    if ranges:
        return *ranges[0][-2:], None
    return None


def _passage(document, text, query):
    selected = _best_passage(document, text, query)
    if selected is None:
        return None
    start, end, section = selected
    snippet = text[start:end]
    return {
        "source_kind": "library_document",
        "source_id": document["source_id"], "title": document.get("title") or document["final_url"],
        "url": document["final_url"] + ("#" + section if section else ""),
        "document_url": document["final_url"], "text": snippet, "start": start, "end": end,
        "document_id": document["document_id"], "observation_id": document.get("observation_id"),
        "version_id": document.get("version_id"), "document_version": document.get("document_version")
        or (document.get("discovery") or {}).get("document_version"),
        "document_sha256": document["text_sha256"], "passage_sha256": sha256(snippet.encode()).hexdigest(),
        "fetched_at": document.get("fetched_at"), "validated_at": document.get("validated_at"),
        "published_at": document.get("published_at"), "updated_at": document.get("updated_at"),
        "parser_version": document.get("parser_version"), "stale": bool(document.get("stale")),
        "document_truncated": bool(document.get("truncated")), "section": section,
    }


def _local(library, snapshot, source_ids, query, limit, max_age, stale_allowed, deadline, cancelled):
    retriever = LibraryRetriever(library)
    with retriever._read() as conn:
        # Bail out of a large FTS query if the active job deadline expires.
        conn.set_progress_handler(lambda: int(monotonic() >= deadline or cancelled()), 5000)
        retriever._ensure_index(conn)
        current = library.source_snapshot(conn)
        candidates = []
        for item in retriever._candidates(conn, snapshot, current, source_ids=source_ids,
                                          max_age_hours=max_age, stale_policy="allow_with_warning"):
            if cancelled():
                raise ResearchError("RESEARCH_CANCELLED")
            if monotonic() >= deadline:
                raise ResearchError("RESEARCH_BUDGET_EXHAUSTED")
            candidates.append(item)
        permitted = candidates if stale_allowed else [item for item in candidates if not item[0]["stale"]]
        queries = [{"text": query, "source_ids": source_ids, "purpose": "agent_search"}]
        ranked, missing = retriever._rank(conn, permitted, queries, {}, limit=max(20, limit))
        docs = list(_by_source(ranked[0]))
        incomplete = ["LIBRARY_ARTIFACT_MISSING"] if missing else []
        result = []
        for document, text, _ in docs:
            item = _passage(document, text, query)
            if item and library.sanitize(item) == item:
                result.append(item)
            if len(result) == limit:
                break
        if any(item["stale"] for item in result):
            incomplete.append("LIBRARY_EVIDENCE_STALE")
        if not result and not stale_allowed and len(permitted) < len(candidates):
            # Distinguish a matching older document from an irrelevant stale collection.
            conn.execute("DROP TABLE IF EXISTS temp.retrieval_scope")
            expired = [item for item in candidates if item[0]["stale"]]
            aged, _ = retriever._rank(conn, expired, queries, {}, limit=1)
            if aged[0] and _passage(*aged[0][0][:2], query):
                incomplete.append("LIBRARY_EVIDENCE_STALE")
        return result, incomplete


def _web(library, settings, policy, snapshot, source_ids, query, limit, deadline, cancelled,
         reserve_fetch, invocation_id):
    profile = settings.get_profile(policy["search_profile_revision"])
    limits = profile.limits
    deadline = min(deadline, monotonic() + limits.active_timeout_seconds)
    scope = _IntersectedScope(SourcePolicy(snapshot), settings)
    session = _FetchSession(library, settings, scope, limits, deadline, cancelled, reserve_fetch, invocation_id)
    hits, issues = {}, []

    def add(url, title, rank, published_at, ids):
        try:
            if settings.sanitize(url) != url or "[REDACTED]" in url:
                raise SourcePolicyError("Sensitive URL")
            canonical, source_id = scope.authorize(url, ids)
            hits.setdefault((canonical, source_id), SearchHit(
                query_id="agent", url=canonical, canonical_url=canonical, source_id=source_id,
                title=title, provider_rank=rank, published_at=published_at,
            ))
        except (SourcePolicyError, ValueError):
            issues.append("SOURCE_NOT_ALLOWED")

    # Seeds are exact URLs chosen by the user in library settings at admission.
    with library.connect() as conn:
        current = library.source_snapshot(conn)
        for source_id in source_ids:
            saved = policy.get("seeds", {}).get(source_id)
            configured = library.source_config(conn, source_id)
            if saved and configured and configured.revision == saved["revision"] and (
                library.configuration_is_current(conn, configured, current)
            ):
                for url in saved["urls"]:
                    add(url, "", len(hits) + 1, None, (source_id,))
    # Query Tavily only when direct sources alone are not configured. A valid,
    # literal query URL can also be read if already permitted by both policies.
    if query.startswith("https://") and " " not in query:
        add(query, "", len(hits) + 1, None, source_ids)
    if not hits and settings.is_ready(profile):
        credential = settings.credential(profile)
        allowed = {rule.hostname for rule in snapshot.active_sources if rule.source_id in source_ids}
        current_allowed = {rule.hostname for rule in settings.get_sources().active_sources
                           if rule.source_id in source_ids}
        domains = tuple(sorted(allowed & current_allowed))
        if not domains:
            return [], ["SOURCE_NOT_ALLOWED"], 0, 0
        try:
            if credential is None:
                raise ResearchError("SEARCH_CONFIGURATION_REQUIRED")
            for row in settings.gateway.search.search(
                query[:300], domains, min(limit, limits.max_results_per_query),
                session.timeout(), credential, settings.sanitize,
            ):
                add(row["url"], row["title"], row["provider_rank"], metadata_date(row.get("published_at")), source_ids)
        except ResearchError as error:
            issues.append(error.code)
    if not hits and not issues:
        issues.append("SEARCH_CONFIGURATION_REQUIRED")
    result = []
    for hit in list(hits.values())[:limits.max_documents]:
        if len(result) >= limit:
            break
        captured = {}

        def capture(response, parsed):
            captured.update(raw=response.body, parsed=parsed)

        session.last_status = None
        try:
            document, text = settings.gateway.fetch.fetch(session, hit, (hit.source_id,), None, capture=capture)
        except ResearchError as error:
            issues.append(error.code)
            if error.code == "RESEARCH_CANCELLED":
                break
            continue
        if text is None:
            issues.append(document.reason_code)
            if document.reason_code == "RESEARCH_BUDGET_EXHAUSTED":
                break
            continue
        # Reject a document if its source was revoked during the request.
        try:
            scope.authorize(document.final_url, (hit.source_id,))
        except SourcePolicyError:
            issues.append("SOURCE_NOT_ALLOWED")
            continue
        parsed = captured.get("parsed", {})
        title = parsed.get("title") or hit.title
        entry = LibraryEntry(document, text, captured.get("raw"), title=title, language=parsed.get("language"),
                             discovery={"kind": "agent_web", "invocation_id": invocation_id},
                             http_status=session.last_status)
        metadata = document.model_dump(mode="json") | {"title": title}
        try:
            observation, = library.publish_documents([entry], snapshot, origin="agent_web")
        except ResearchError as error:
            issues.append(error.code)
            # A failed publication has no durable, authorized observation to cite.
            continue
        else:
            metadata.update({k: observation[k] for k in ("document_id", "observation_id", "version_id")})
        if item := _passage(metadata, text, query):
            if settings.sanitize(item) == item:
                result.append(item)
        elif query == hit.canonical_url:
            # An explicitly selected document is relevant even without URL query terms.
            item = _passage(metadata, text, title)
            if item and settings.sanitize(item) == item:
                result.append(item)
    return result, issues, session.document_attempts, session.requests



_ISSUE_MESSAGES = {
    'RESEARCH_CANCELLED': 'جست‌وجوی منابع لغو شد.',
    'SEARCH_FORBIDDEN_BY_USER': 'جست‌وجو در سیاست این کار غیرفعال است.',
    'WEB_FORBIDDEN_BY_USER': 'دریافت از وب در سیاست این کار غیرفعال است.',
    'NO_SOURCES_ALLOWED': 'در صفحهٔ منابع یک منبع را برای این کار فعال کنید.',
    'SOURCE_PERMISSION_REVOKED': 'مجوز لازم برای استفاده از این منبع در دسترس نیست.',
    'SOURCE_NOT_ALLOWED': 'نشانی یا شناسهٔ منبع خارج از محدودهٔ مجاز این کار است.',
    'SOURCE_ROBOTS_DISALLOWED': 'سیاست robots منبع اجازهٔ دریافت این سند را نمی‌دهد.',
    'SEARCH_QUERY_SECRET': 'پرس‌وجو حاوی دادهٔ محرمانه است.',
    'SEARCH_CONFIGURATION_REQUIRED': 'نشانی مستقیم یا تنظیم آمادهٔ جست‌وجوی وب لازم است.',
    'LIBRARY_EVIDENCE_STALE': 'بخشی از شواهد محلی قدیمی‌اند. تازگی آنها را در سیاست این کار بررسی کنید.',
    'LIBRARY_ARTIFACT_MISSING': 'نسخهٔ ذخیره‌شدهٔ سند برای بررسی کامل در دسترس نیست.',
    'LIBRARY_EVIDENCE_INSUFFICIENT': 'در کتابخانهٔ مجاز بخش مرتبطی یافت نشد.',
    'RESEARCH_EVIDENCE_INSUFFICIENT': 'از منابع وب مجاز بخش مرتبطی به دست نیامد.',
    'RESEARCH_BUDGET_EXHAUSTED': 'ظرفیت یا مهلت دریافت منابع تمام شده است.',
    **SEARCH_ERROR_MESSAGES,
}


def issue(code):
    return {"code": code, "message_fa": _ISSUE_MESSAGES.get(code, "بخشی از جست‌وجوی منابع انجام نشد.")}


def search_sources(library, search_settings, policy, args, timeout, cancelled, reserve_fetch, *, invocation_id):
    deadline = monotonic() + timeout
    snapshot = SourceSnapshot.model_validate(policy["source_snapshot"])
    source_ids = tuple(args.get("source_ids") or policy["source_ids"])
    mode, query, limit = args.get("mode", "auto"), args["query"], args.get("limit", 5)

    def result(status, used_mode, found=(), issues=(), documents=0, requests=0):
        return {"status": status, "mode": used_mode, "passages": list(found),
                "issues": [issue(key) for key in dict.fromkeys(issues) if key],
                "fresh_document_attempts": documents, "document_http_requests": requests}

    if cancelled():
        return result("cancelled", mode, issues=["RESEARCH_CANCELLED"])
    if not policy["allow_search"]:
        return result("rejected", mode, issues=["SEARCH_FORBIDDEN_BY_USER"])
    if not source_ids:
        return result("failed", mode, issues=["NO_SOURCES_ALLOWED"])
    if not set(source_ids).issubset(policy["source_ids"]):
        return result("rejected", mode, issues=["SOURCE_NOT_ALLOWED"])
    current = search_settings.get_sources()
    rights = {key: effective_permissions(key, snapshot, current) for key in source_ids}
    source_ids = tuple(key for key in source_ids if rights[key]["store"] and rights[key]["send_to_model"])
    if not source_ids:
        return result("rejected", mode, issues=["SOURCE_NOT_ALLOWED"])
    if search_settings.sanitize(query) != query or "[REDACTED]" in query:
        return result("rejected", mode, issues=["SEARCH_QUERY_SECRET"])
    if timeout <= 0:
        return result("rejected", mode, issues=["RESEARCH_BUDGET_EXHAUSTED"])
    local_issues = []
    if mode in {"local", "auto"}:
        try:
            found, local_issues = _local(
                library, snapshot, source_ids, query, limit, policy["max_age_hours"],
                policy["allow_stale"] and args.get("freshness", "allow_cached") != "current",
                deadline, cancelled,
            )
        except (ApiError, ResearchError) as error:
            found, local_issues = [], [error.error_code if isinstance(error, ApiError) else error.code]
        except sqlite3.OperationalError as error:
            if "interrupt" not in str(error).lower():
                raise
            found, local_issues = [], ["RESEARCH_CANCELLED" if cancelled() else "RESEARCH_BUDGET_EXHAUSTED"]
        if cancelled():
            return result("cancelled", "local", found, [*local_issues, "RESEARCH_CANCELLED"])
        if found:
            return result("partial" if local_issues else "succeeded", "local", found, local_issues)
        if mode == "local":
            return result("failed", "local", issues=[*local_issues, "LIBRARY_EVIDENCE_INSUFFICIENT"])
    if not policy["allow_web"]:
        return result("rejected" if mode == "web" else "failed", mode,
                      issues=[*local_issues, "WEB_FORBIDDEN_BY_USER"])
    source_ids = tuple(key for key in source_ids if rights[key]["fetch"])
    if not source_ids:
        return result("rejected", mode, issues=["SOURCE_NOT_ALLOWED"])
    try:
        found, issues, documents, requests = _web(
            library, search_settings, policy, snapshot, source_ids, query, limit, deadline, cancelled,
            reserve_fetch, invocation_id,
        )
    except (ApiError, ResearchError) as error:
        return result("failed", "web", issues=[error.error_code if isinstance(error, ApiError) else error.code])
    if cancelled():
        return result("cancelled", "web", found, [*issues, "RESEARCH_CANCELLED"], documents, requests)
    if not found:
        issues.extend(local_issues)
        issues.append("RESEARCH_EVIDENCE_INSUFFICIENT")
    return result(("partial" if issues else "succeeded") if found else "failed", "web",
                  found, issues, documents, requests)


def official_presets():
    return [rule.model_dump(mode="json") for rule in initial_source_rules()]

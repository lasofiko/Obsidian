"""Rank event-backed companies in PostgreSQL and load evidence only on demand."""
import base64
import binascii
import json
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import os
import sqlite3
from zoneinfo import ZoneInfo

from sqlalchemy import text

from backend.models.recommendation import RecommendationFilters
from backend.recommendation_policy import load_recommendation_policy
from backend.repositories.registry import engine
from collectors import fns

BUSINESS_ZONE = ZoneInfo("Europe/Moscow")
SORTS = {"relevance": "score", "date": "CAST(event_date - DATE '1970-01-01' AS numeric)",
         "confidence": "confidence", "amount": "amount"}
FACTOR_BASIS = {
    "product": "Способ подтверждения применимости продукта по действующему правилу.",
    "significance": "Уровень значимости сработавших правил в каталоге.",
    "recency": "Доля оставшегося срока актуальности события.",
    "evidence": "Проверка точного фрагмента, структурированных полей и отдельных источников.",
    "preference": "Совпадение с явными настройками. При отсутствии настроек учитываются сохранённые действия.",
    "potential": "Динамика выручки по двум сопоставимым отчётным периодам из официальной выгрузки.",
    "independence": "Разные закупки и типы актуальных событий. Повторы публикаций вклад не увеличивают.",
}

RANKING = """
WITH policy AS (
    SELECT CAST(:today AS date) AS today, CAST(:featured AS jsonb) AS featured,
           CAST(:manager AS uuid) AS manager, CAST(:weights AS jsonb) AS weights,
           CAST(:feedback AS jsonb) AS feedback, CAST(:urgency AS integer) AS urgency,
           CAST(:feedback_at AS timestamptz) AS feedback_at
), profile AS (
    SELECT preferences, previous_login_at FROM recommendation_managers m, policy
    WHERE m.id=policy.manager
), interests AS (
    SELECT feature.key AS dimension, value.term, sum((policy.feedback->>a.action)::integer) AS points
    FROM recommendation_actions a CROSS JOIN policy
    CROSS JOIN LATERAL jsonb_each(a.features) AS feature(key, terms)
    CROSS JOIN LATERAL jsonb_array_elements_text(feature.terms) AS value(term)
    WHERE a.manager_id=policy.manager AND a.action NOT IN ('shown', 'hidden')
      AND a.created_at <= policy.feedback_at
    GROUP BY feature.key, value.term
), risks AS (
    SELECT e.payload->>'inn' AS inn, bool_or(t.payload->>'risk_hold'='true') AS hold
    FROM triggers t JOIN visible_events e USING(event_id) WHERE t.payload->>'type'='risk' GROUP BY 1
), candidates AS (
    SELECT p.event_id, p.inn, p.event_date, p.detected_at, p.formed_at, p.valid_until, p.deadline, p.amount,
        p.confidence, p.significance, p.product_score, p.potential, p.needs_review, p.summary,
        c.region, c.payload->>'category' AS category, c.payload->>'main_okved' AS okved,
        split_part(c.payload->>'main_okved', '.', 1) AS industry, c.inn IS NOT NULL AS in_registry,
        coalesce(c.payload->>'name', e.payload->>'company_name') AS company_name,
        coalesce(st.favorite, false) AS favorite, coalesce(st.working, false) AS working,
        risks.inn IS NOT NULL AS has_risk, (coalesce(risks.hold, false) OR moderation.action IS NOT DISTINCT FROM 'hold') AS hold,
        coalesce(p.summary->>'identification'='matched' AND c.inn IS NOT NULL, false) AS matched,
        EXISTS(SELECT FROM recommendation_actions a
            WHERE a.manager_id=policy.manager AND a.event_id=p.event_id AND a.inn=p.inn AND a.action='hidden') AS hidden,
        EXISTS(SELECT FROM recommendation_actions a
            WHERE a.manager_id=policy.manager AND a.event_id=p.event_id AND a.inn=p.inn AND a.action='relevant') AS relevant,
        EXISTS(SELECT FROM recommendation_actions a
            WHERE a.manager_id=policy.manager AND a.event_id=p.event_id AND a.inn=p.inn AND a.action='irrelevant') AS irrelevant,
        coalesce(p.detected_at > (SELECT previous_login_at FROM profile), false) AS is_new,
        coalesce(p.deadline BETWEEN policy.today AND policy.today + policy.urgency, false) AS urgent,
        GREATEST(0, 100::numeric * (1-(policy.today-p.event_date)::numeric / p.freshness_days)) AS recency,
        c.inn IS NOT NULL AND p.event_date <= policy.today AND p.valid_until >= policy.today
            AND p.summary->>'identification'='matched' AND NOT p.needs_review
            AND NOT coalesce(risks.hold, false) AND moderation.action IS DISTINCT FROM 'hold'
            AND p.summary->>'has_products'='true' AND proof.available
            AND cardinality(validity.products)>0 AS eligible,
        proof.available AS has_proof,
        validity.rules AS active_rules, validity.products AS active_products,
        boost.key AS featured_rule, coalesce((boost.data->>'boost')::integer, 0) AS featured_bonus,
        personalized.preference
    FROM recommendation_events p JOIN visible_events e USING(event_id)
    CROSS JOIN policy
    LEFT JOIN LATERAL (
        SELECT company.inn, company.region, company.payload FROM companies company WHERE company.inn=p.inn LIMIT 1
    ) c ON true
    LEFT JOIN risks ON risks.inn=p.inn
    LEFT JOIN LATERAL (
        SELECT a.action FROM event_state state JOIN admin_reviews a
          ON a.target='signal:' || state.event_id AND a.revision=state.revision
        WHERE state.event_id=p.event_id ORDER BY a.created_at DESC, a.id DESC LIMIT 1
    ) moderation ON true
    CROSS JOIN LATERAL (
        SELECT coalesce(p.summary->>'has_evidence'='true' AND jsonb_path_exists(p.evidence,
            'strict $[*] ? (@.company_id == $inn && @.event_id == $id).fragments[*].quote ? (@.type() == "string" && @ != "")',
            jsonb_build_object('inn',p.inn,'id',p.event_id), true), false) AS available
    ) proof
    LEFT JOIN recommendation_company_status st ON st.manager_id=policy.manager AND st.inn=p.inn
    CROSS JOIN LATERAL (
        SELECT coalesce(array_agg(DISTINCT item.rule_id) FILTER (WHERE products.name IS NOT NULL),
                        ARRAY[]::text[]) AS rules,
               coalesce(array_agg(DISTINCT products.name) FILTER (WHERE products.name IS NOT NULL),
                        ARRAY[]::text[]) AS products
        FROM jsonb_each_text(CASE WHEN jsonb_typeof(p.summary->'rule_windows')='object'
                            THEN p.summary->'rule_windows' ELSE '{}'::jsonb END) AS item(rule_id, expires)
        CROSS JOIN LATERAL jsonb_array_elements_text(
           CASE WHEN jsonb_typeof(p.summary->'rule_products'->item.rule_id)='array'
                THEN p.summary->'rule_products'->item.rule_id ELSE '[]'::jsonb END) AS products(name)
        WHERE item.expires ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' AND item.expires >= policy.today::text
          AND products.name ~ '[^[:space:]]'
    ) validity
    LEFT JOIN LATERAL (
        SELECT item.key, item.data FROM jsonb_each(policy.featured) AS item(key,data)
        WHERE item.key=ANY(validity.rules)
          AND validity.products && ARRAY(SELECT jsonb_array_elements_text(item.data->'products'))
        ORDER BY (item.data->>'boost')::integer DESC, (item.data->>'rank')::integer, item.key LIMIT 1
    ) boost ON true
    LEFT JOIN LATERAL (
        SELECT coalesce(
            avg(CASE WHEN jsonb_array_length(pref.values)>0 AND
                EXISTS (SELECT FROM unnest(dimension.terms) AS terms(term) WHERE terms.term IS NOT NULL) THEN
                CASE WHEN pref.values ?| dimension.terms THEN 100 ELSE 0 END END),
            avg(CASE WHEN observed.points IS NOT NULL THEN
                least(100, greatest(0, 50 + 4*observed.points)) END)
        ) AS preference
        FROM (VALUES
            ('regions', ARRAY[c.region]),
            ('industries', ARRAY[split_part(c.payload->>'main_okved', '.', 1)]),
            ('categories', ARRAY[c.payload->>'category']),
            ('event_types', ARRAY[p.summary->>'event_type']),
            ('products', validity.products)
        ) AS dimension(key, terms)
        LEFT JOIN LATERAL (
            SELECT preferences -> dimension.key AS values FROM profile
        ) pref ON true
        LEFT JOIN LATERAL (
            SELECT sum(i.points) AS points FROM interests i
            WHERE i.dimension=dimension.key AND i.term=ANY(dimension.terms)
        ) observed ON true
    ) personalized ON true
    WHERE (CAST(:scope_inn AS text) IS NULL OR p.inn=:scope_inn)
      AND p.inn=e.payload->>'inn' AND p.summary->>'event_type'=e.payload->>'event_type'
      AND NOT EXISTS (SELECT FROM recommendation_dirty d WHERE d.event_id=p.event_id)
), opportunities AS (
    SELECT inn, count(DISTINCT summary->>'opportunity_key') AS independent
    FROM candidates WHERE eligible AND NOT hidden GROUP BY inn
), ranked AS (
    SELECT c.*, coalesce(o.independent, 0) AS independent,
        CASE WHEN eligible THEN least(100, round(points.base + featured_bonus, 2)) END AS score,
        CASE WHEN eligible THEN round(points.base, 2) END AS base_score,
        CASE WHEN eligible THEN points.factors END AS factors
    FROM candidates c CROSS JOIN policy
    LEFT JOIN opportunities o USING(inn)
    LEFT JOIN LATERAL (
        SELECT sum(f.value*(policy.weights->>f.key)::integer)
                   / nullif(sum((policy.weights->>f.key)::integer) FILTER (WHERE f.value IS NOT NULL), 0) AS base,
               jsonb_object_agg(f.key, jsonb_build_object('value', round(f.value, 2),
                   'weight', (policy.weights->>f.key)::integer)) AS factors
        FROM (VALUES ('product', c.product_score::numeric), ('significance', c.significance),
                     ('recency', c.recency), ('evidence', c.confidence), ('preference', c.preference),
                     ('potential', c.potential),
                     ('independence', least(100, greatest(0, (o.independent-1)*50)))) AS f(key,value)
    ) points ON true
)
"""

VIEW = {
    "recommended": "eligible AND NOT working AND NOT hidden",
    "urgent": "eligible AND urgent AND NOT working AND NOT hidden",
    "new": "eligible AND is_new AND NOT working AND NOT hidden",
    "complex": "eligible AND independent > 1 AND NOT working AND NOT hidden",
    "favorite": "eligible AND favorite AND NOT hidden",
    "working": "eligible AND working AND NOT hidden",
    "review": "(needs_review OR NOT in_registry OR hold) AND NOT hidden",
    "risk": "matched AND has_proof AND summary->>'risk'='true' AND NOT hidden",
}

SUMMARY_COLUMNS = """
    event_id AS id, inn AS company_id, company_name, region, category, okved, matched,
    favorite, working, relevant, irrelevant, has_risk, hold, eligible, event_date, valid_until,
    detected_at, formed_at, deadline, amount, confidence, score, base_score, factors, independent,
    CASE WHEN eligible THEN featured_rule END AS featured_rule,
    CASE WHEN eligible THEN featured_bonus END AS featured_bonus,
    (summary - 'attributes' - 'sources' - 'rule_windows' - 'rule_products') ||
        jsonb_build_object('description', left(summary->>'description', 420)) AS summary,
    active_rules, active_products, sort_value
"""


def ranking_params(manager, now=None):
    today = (now or datetime.now(BUSINESS_ZONE)).date()
    policy, catalog, _ = load_recommendation_policy()
    featured = {
        row.trigger_id: {"rank": row.rank, "boost": min(policy.max_featured_bonus, row.priority_boost),
                         "products": row.product_ids or [catalog[row.trigger_id].product_id]}
        for row in policy.active(today)
    }
    return {
        "manager": manager["id"] if manager else None, "today": today, "featured": json.dumps(featured),
        "weights": json.dumps(policy.weights), "feedback": json.dumps(policy.feedback), "urgency": policy.urgency_days,
        "feedback_at": datetime.now(timezone.utc), "scope_inn": None,
    }, policy, catalog


class StaleCursor(Exception):
    """The ranking inputs changed between pages."""


def parse_cursor(cursor, sort):
    try:
        version, value, inn, snapshot, timestamp = json.loads(base64.urlsafe_b64decode(cursor))
        if version != sort or not isinstance(inn, str) or not inn.isascii() or not inn.isdigit() or len(inn) not in (10, 12):
            raise ValueError
        number = Decimal(value)
        if not number.is_finite() or abs(number) > 10**18 or not isinstance(snapshot, str) or len(snapshot) != 24:
            raise ValueError
        feedback_at = datetime.fromisoformat(timestamp)
        if feedback_at.tzinfo is None or feedback_at > datetime.now(timezone.utc):
            raise ValueError
        return number, inn, snapshot, feedback_at
    except (ValueError, ArithmeticError, binascii.Error, TypeError) as exc:
        raise ValueError("Недействительный курсор рекомендаций") from exc


def encode_cursor(sort, row, snapshot, feedback_at):
    return base64.urlsafe_b64encode(
        json.dumps([sort, str(row["sort_value"]), row["company_id"], snapshot, feedback_at.isoformat()]).encode()
    ).decode()


def ranking_snapshot(conn, filters, parameters):
    revisions = conn.execute(text("""
        SELECT (SELECT revision FROM recommendation_projection_state),
            (SELECT last_value FROM recommendation_change_id),
            (SELECT ranking_revision FROM recommendation_managers WHERE id=CAST(:manager AS uuid)),
            (SELECT concat_ws(':', report->>'version', report->>'sha256') FROM company_registry_snapshot),
            (SELECT id FROM admin_reviews ORDER BY created_at DESC, id DESC LIMIT 1)
    """), parameters).one()
    scope = filters.model_dump_json(exclude={"cursor"})
    context = (tuple(revisions), str(parameters["today"]), parameters["manager"],
               parameters["featured"], parameters["feedback_at"].isoformat(), scope)
    return sha256(repr(context).encode()).hexdigest()[:24]


def filters_for(filters, parameters):
    conditions = [VIEW[filters.view]]
    columns = {
        "region": "region", "category": "category", "industry": "industry",
        "event_type": "summary->>'event_type'", "has_risk": "has_risk",
    }
    for key, column in columns.items():
        value = getattr(filters, key)
        if value is not None:
            conditions.append(f"{column}=:{key}")
            parameters[key] = value
    for key, column in (("trigger_id", "rule_ids"), ("product", "product_ids"), ("source", "source_names")):
        if value := getattr(filters, key):
            if filters.view in ("recommended", "urgent", "new", "complex", "favorite", "working") and key in ("trigger_id", "product"):
                scope = "active_rules" if key == "trigger_id" else "active_products"
                conditions.append(f":{key}=ANY({scope})")
            else:
                conditions.append(f"(summary->'{column}') ? :{key}")
            parameters[key] = value
    if filters.trigger_id:
        conditions.append("""(NOT (CAST(:featured AS jsonb) ? :trigger_id) OR
            active_products && ARRAY(SELECT jsonb_array_elements_text(
                CAST(:featured AS jsonb) -> CAST(:trigger_id AS text) -> 'products')))""")
    for key, comparison in {
        "date_from": "event_date >= :date_from", "date_to": "event_date <= :date_to",
        "min_confidence": "confidence >= :min_confidence", "min_amount": "amount >= :min_amount",
        "max_amount": "amount <= :max_amount",
    }.items():
        value = getattr(filters, key)
        if value is not None:
            conditions.append(comparison)
            parameters[key] = value
    if filters.search and (search := filters.search.strip()):
        conditions.append("(strpos(lower(company_name),lower(:search))>0 OR strpos(inn,:search)>0)")
        parameters["search"] = search
    if filters.identification:
        conditions.append("matched" if filters.identification == "matched" else "NOT matched")
    if filters.work_status:
        conditions.append("working" if filters.work_status == "working" else "NOT working")
    if filters.featured_only:
        conditions.append("featured_rule IS NOT NULL AND eligible")
    minimum = filters.min_score or 0
    if filters.view in ("recommended", "urgent", "new", "complex"):
        conditions.append("""score >= GREATEST(:minimum, COALESCE(
            (SELECT preferences->>'min_score' FROM profile)::integer, 0))""")
        conditions.append("""(COALESCE((SELECT preferences->>'show_risk' FROM profile)::boolean, true) OR NOT has_risk)""")
        parameters["minimum"] = minimum
    elif minimum:
        conditions.append("score >= :minimum")
        parameters["minimum"] = minimum
    return " AND ".join(conditions)


def list_recommendations(filters, manager=None):
    parameters, _, _ = ranking_params(manager)
    where = filters_for(filters, parameters)
    sort = SORTS[filters.sort]
    keyset = ""
    prior_snapshot = None
    if filters.cursor:
        (parameters["after_score"], parameters["after_inn"], prior_snapshot,
         parameters["feedback_at"]) = parse_cursor(filters.cursor, filters.sort)
        keyset = "WHERE sort_value < :after_score OR (sort_value = :after_score AND inn > :after_inn)"
    parameters["limit"] = filters.limit + 1
    # SQL fragments are fixed expressions chosen from view/sort maps. Values are bound separately.
    query = RANKING + f"""
        , ordered AS (
            SELECT ranked.*, coalesce({sort}, -1) AS sort_value,
                row_number() OVER (PARTITION BY inn ORDER BY
                    coalesce({sort}, -1) DESC, score DESC NULLS LAST, event_date DESC NULLS LAST,
                    detected_at DESC, event_id) AS position
            FROM ranked WHERE {where}
        ), grouped AS (SELECT * FROM ordered WHERE position=1)
        SELECT (SELECT count(*) FROM grouped) AS total,
            ARRAY(SELECT to_jsonb(page) FROM (
                SELECT {SUMMARY_COLUMNS} FROM grouped {keyset}
                ORDER BY sort_value DESC, inn LIMIT :limit
            ) page ORDER BY page.sort_value DESC, page.company_id) AS items,
            EXISTS (SELECT FROM recommendation_dirty) AS updating,
            (SELECT previous_login_at FROM profile) AS previous_login_at
    """
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        with conn.begin():
            snapshot = ranking_snapshot(conn, filters, parameters)
            if prior_snapshot and snapshot != prior_snapshot:
                raise StaleCursor
            result = dict(conn.execute(text(query), parameters).mappings().one())
    rows = result["items"]
    next_cursor = encode_cursor(
        filters.sort, rows[filters.limit - 1], snapshot, parameters["feedback_at"]
    ) if len(rows) > filters.limit else None
    for row in rows:
        row.pop("sort_value")
        if factors := row.get("factors"):
            total = sum(factor["weight"] for factor in factors.values() if factor["value"] is not None)
            for name, factor in factors.items():
                factor["basis"] = FACTOR_BASIS[name]
                factor["effective_weight"] = (round(100 * factor["weight"] / total, 2)
                                              if total and factor["value"] is not None else None)
    result["items"] = rows[:filters.limit]
    return {**result, "next_cursor": next_cursor, "as_of": parameters["today"], "personalized": bool(manager)}


def featured_triggers(manager=None):
    parameters, policy, catalog = ranking_params(manager)
    where = filters_for(RecommendationFilters(), parameters)
    with engine.connect() as conn:
        counts = {row.trigger_id: row for row in conn.execute(text(RANKING + f"""
            SELECT item.key AS trigger_id, count(DISTINCT r.inn) AS companies,
                   count(DISTINCT r.event_id) AS events,
                   count(DISTINCT r.event_id) FILTER (WHERE r.is_new) AS new_events
            FROM (SELECT * FROM ranked WHERE {where}) r CROSS JOIN policy
            CROSS JOIN LATERAL jsonb_each(policy.featured) AS item(key,data)
            WHERE item.key=ANY(r.active_rules)
              AND r.active_products && ARRAY(SELECT jsonb_array_elements_text(item.data->'products'))
            GROUP BY item.key
        """), parameters)}
    result = []
    for item in policy.active(parameters["today"]):
        rule = catalog[item.trigger_id]
        count = counts.get(item.trigger_id)
        result.append({**item.model_dump(mode="json"), "name": rule.name, "product": rule.product,
                       "companies": count.companies if count else 0, "events": count.events if count else 0,
                       "new_events": (count.new_events if count else 0) if manager and manager["previous_login_at"] else None})
    return result


def opportunity_score(event_id, inn, manager=None):
    """Recalculate the requested opportunity in its company's scope using the feed formula."""
    parameters, _, _ = ranking_params(manager)
    parameters.update(scope_inn=inn, event_id=event_id)
    with engine.connect() as conn:
        return conn.execute(text(RANKING + """
            SELECT score, factors, featured_bonus FROM ranked WHERE event_id=:event_id AND eligible
        """), parameters).mappings().first()


def recommendation_detail(event_id, limit=20, offset=0):
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn, conn.begin():
        company = conn.execute(text("""
            SELECT p.inn, c.payload AS company FROM recommendation_events p
            JOIN visible_events e USING(event_id) JOIN companies c ON c.inn=p.inn
            WHERE p.event_id=:id AND p.summary->>'identification'='matched'
              AND p.summary->>'has_evidence'='true'
              AND NOT EXISTS (SELECT FROM recommendation_dirty d WHERE d.event_id=p.event_id)
        """), {"id": event_id}).mappings().first()
        if company is None:
            return None
        parameters, _, _ = ranking_params(None)
        parameters.update(scope_inn=company["inn"], id=event_id, limit=limit + 1, offset=offset)
        selection = conn.execute(text(RANKING + """
            SELECT chosen.hold AS selected_hold, chosen.has_risk AS selected_risk, page.*
            FROM candidates chosen LEFT JOIN LATERAL (
                SELECT r.event_id, r.event_date, r.detected_at, r.valid_until, r.deadline,
                       r.amount, r.needs_review, r.summary, p.evidence, r.eligible,
                       r.active_rules, r.active_products, (r.summary->>'risk'='true') AS risk
                FROM ranked r JOIN recommendation_events p USING(event_id)
                WHERE r.matched AND r.has_proof
                ORDER BY (r.event_id=:id) DESC, risk DESC, r.event_date DESC NULLS LAST, r.event_id
                LIMIT :limit OFFSET :offset
            ) page ON true
            WHERE chosen.event_id=:id AND chosen.matched AND chosen.has_proof
            ORDER BY (page.event_id=:id) DESC, page.risk DESC, page.event_date DESC NULLS LAST, page.event_id
        """), parameters).mappings().all()
        if not selection:
            return None
        hold, has_risk = selection[0]["selected_hold"], selection[0]["selected_risk"]
        rows = [source for source in selection if source["event_id"] is not None]
    profile = supplement_legal_name(company["company"], company["inn"])
    events = []
    for source in rows[:limit]:
        row = dict(source)
        row.pop("selected_hold")
        row.pop("selected_risk")
        if not row["eligible"]:
            row["active_rules"], row["active_products"] = [], []
        events.append(row)
    return {"company": profile, "inn": company["inn"], "id": event_id, "events": events,
            "hold": hold, "has_risk": has_risk,
            "next_offset": offset + limit if len(rows) > limit else None}


def supplement_legal_name(company, inn):
    if not company or company.get("full_name") or not company.get("as_of"):
        return company
    mounted = Path(os.getenv("SIGNAL_INPUT_DIR", "/app/signal-input")) / "msp.sqlite3"
    try:
        source = fns.lookup_company(inn, database=mounted if mounted.is_file() else fns.DEFAULT_DATABASE,
                                    snapshot_version=company["as_of"])
    except (OSError, sqlite3.Error, ValueError):
        return company
    if not source or not (source.ogrn and source.ogrn == (company.get("ogrn") or company.get("ogrnip"))):
        return company
    return {**company, "full_name": source.name, "short_name": source.short_name}


def filter_options():
    parameters, _, catalog = ranking_params(None)
    with engine.connect() as conn:
        data = conn.execute(text(RANKING + """
            , available AS (
                SELECT region, industry, category, summary FROM candidates
                WHERE eligible OR (matched AND has_proof AND summary->>'risk'='true')
            )
            SELECT ARRAY(SELECT DISTINCT region FROM available WHERE region IS NOT NULL ORDER BY 1) AS regions,
                   ARRAY(SELECT DISTINCT industry FROM available WHERE industry IS NOT NULL ORDER BY 1) AS industries,
                   ARRAY(SELECT DISTINCT category FROM available WHERE category IS NOT NULL ORDER BY 1) AS categories,
                   ARRAY(SELECT DISTINCT summary->>'event_type' FROM available ORDER BY 1) AS event_types,
                   ARRAY(SELECT DISTINCT jsonb_array_elements_text(
                       CASE WHEN jsonb_typeof(summary->'source_names')='array'
                       THEN summary->'source_names' ELSE '[]'::jsonb END
                   ) FROM available ORDER BY 1) AS sources
        """), parameters).mappings().one()
    return {**dict(data), "triggers": {rule.id: rule.name for rule in catalog.values()},
            "products": {rule.product_id: rule.product for rule in catalog.values() if rule.type == "product"}}

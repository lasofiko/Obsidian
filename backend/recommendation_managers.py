"""Manager identities provisioned by an operator and private interaction storage."""
import argparse
from hashlib import sha256
import re
from secrets import token_urlsafe
from uuid import uuid4

from psycopg.types.json import Jsonb
from sqlalchemy import text

from backend.repositories.registry import engine

TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def token_hash(token):
    return sha256(token.encode("ascii")).hexdigest()


def find_manager(token):
    if not TOKEN.fullmatch(token):
        return None
    with engine.connect() as conn:
        return conn.execute(text("""
            SELECT id,name,preferences,previous_login_at,can_moderate FROM recommendation_managers
            WHERE token_hash=:hash AND active
        """), {"hash": token_hash(token)}).mappings().first()


def mark_login(manager):
    with engine.begin() as conn:
        return conn.execute(text("""
            UPDATE recommendation_managers SET previous_login_at=last_login_at, last_login_at=now(),
                ranking_revision=ranking_revision+1
            WHERE id=:manager AND active RETURNING name, preferences, previous_login_at
        """), {"manager": manager["id"]}).mappings().first()


def save_preferences(manager, value):
    with engine.begin() as conn:
        conn.execute(text("""
            UPDATE recommendation_managers SET preferences=:value, ranking_revision=ranking_revision+1
            WHERE id=:manager AND active AND preferences IS DISTINCT FROM :value
        """),
                     {"value": Jsonb(value.model_dump(mode="json")), "manager": manager["id"]})


def record_impressions(manager, ids):
    if not ids:
        return
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO recommendation_actions (manager_id,event_id,inn,action,features)
            SELECT :manager, p.event_id, p.inn, 'shown', '{}'::jsonb
            FROM recommendation_events p JOIN events e USING(event_id)
            WHERE p.event_id=ANY(:ids) ON CONFLICT DO NOTHING
        """), {"manager": manager["id"], "ids": ids})


def set_interaction(manager, event_id, value):
    with engine.begin() as conn:
        # Serialize conflicting states such as "relevant" vs "irrelevant" for this manager only.
        if not conn.scalar(text("SELECT TRUE FROM recommendation_managers WHERE id=:id AND active FOR UPDATE"),
                           {"id": manager["id"]}):
            return False
        event = conn.execute(text("""
            SELECT p.inn, p.summary, c.region, c.payload->>'category' AS category,
                   split_part(c.payload->>'main_okved', '.', 1) AS industry
            FROM recommendation_events p JOIN events e USING(event_id)
            LEFT JOIN companies c ON c.inn=p.inn
            WHERE p.event_id=:id AND e.payload->>'inn'=p.inn
              AND NOT EXISTS (SELECT FROM recommendation_dirty d WHERE d.event_id=p.event_id)
        """), {"id": event_id}).mappings().first()
        if event is None:
            return False
        params = {"manager": manager["id"], "id": event_id, "inn": event["inn"],
                  "action": value.action, "active": value.active, "reason": value.reason}
        changed = False
        if value.action in ("favorite", "working"):
            column = value.action
            changed = bool(conn.execute(text(f"""
                INSERT INTO recommendation_company_status (manager_id,inn,{column}) VALUES (:manager,:inn,:active)
                ON CONFLICT (manager_id,inn) DO UPDATE SET {column}=EXCLUDED.{column}
                WHERE recommendation_company_status.{column} IS DISTINCT FROM EXCLUDED.{column}
            """), params).rowcount)
            if not changed:
                return True
            # One interest contribution per company in each of these states.
            conn.execute(text("""
                DELETE FROM recommendation_actions WHERE manager_id=:manager AND inn=:inn AND action=:action
            """), params)
        if not value.active:
            removed = conn.execute(text("""
                DELETE FROM recommendation_actions WHERE manager_id=:manager AND event_id=:id AND inn=:inn AND action=:action
            """), params).rowcount
            if changed or removed:
                bump_ranking(conn, manager["id"])
            return True
        if value.action in ("relevant", "irrelevant"):
            opposite = "irrelevant" if value.action == "relevant" else "relevant"
            changed |= bool(conn.execute(text("""
                DELETE FROM recommendation_actions WHERE manager_id=:manager AND event_id=:id AND inn=:inn AND action=:opposite
            """), {**params, "opposite": opposite}).rowcount)
        features = {
            "regions": [event["region"]], "industries": [event["industry"]], "categories": [event["category"]],
            "event_types": [event["summary"].get("event_type")], "products": event["summary"].get("product_ids", []),
        }
        params["features"] = Jsonb({k: [item for item in terms if item] for k, terms in features.items()})
        inserted = conn.execute(text("""
            INSERT INTO recommendation_actions (manager_id,event_id,inn,action,reason,features)
            VALUES (:manager,:id,:inn,:action,:reason,:features)
            ON CONFLICT (manager_id,event_id,inn,action) DO UPDATE SET reason=EXCLUDED.reason
            WHERE recommendation_actions.reason IS DISTINCT FROM EXCLUDED.reason
        """), params).rowcount
        if (changed or inserted) and value.action not in ("opened", "source"):
            bump_ranking(conn, manager["id"])
        return True


def bump_ranking(conn, manager_id):
    conn.execute(text("UPDATE recommendation_managers SET ranking_revision=ranking_revision+1 WHERE id=:manager"),
                 {"manager": manager_id})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    create = subcommands.add_parser("create", help="Create a manager and print their access token once")
    create.add_argument("name")
    create.add_argument("--admin", action="store_true", help="Grant access to event moderation")
    revoke = subcommands.add_parser("revoke", help="Disable the manager's access")
    revoke.add_argument("id")
    args = parser.parse_args()
    with engine.begin() as conn:
        if args.command == "create":
            name = args.name.strip()
            if not name or len(name) > 160:
                parser.error("Имя менеджера должно содержать от 1 до 160 символов")
            manager = uuid4()
            token = token_urlsafe(32)
            conn.execute(text("""
                INSERT INTO recommendation_managers (id,name,token_hash,can_moderate)
                VALUES (:id,:name,:hash,:admin)
            """), {"id": manager, "name": name, "hash": token_hash(token), "admin": args.admin})
        else:
            from uuid import UUID

            try:
                manager = UUID(args.id)
            except ValueError:
                parser.error("Укажите UUID менеджера")
            conn.execute(text("UPDATE recommendation_managers SET active=false WHERE id=:id"), {"id": manager})
    if args.command == "create":
        role = "Администратор" if args.admin else "Менеджер"
        print(f"{role}: {manager}\nКлюч доступа: {token}")


if __name__ == "__main__":
    main()

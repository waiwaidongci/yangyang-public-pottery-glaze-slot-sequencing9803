"""Persist and serve joint two-piece glaze/rack turnover recommendations.

The pure sequencing lives in :mod:`service.domain.pottery_turnover`.  This
module owns the ``pair_plans`` ledger (natural-key idempotency, mirroring
``business_plans``) and the pair recheck that invalidates only the pieces
whose upstream evidence changed.
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import feeds, operations
from . import pottery_turnover as rules


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS pair_plans (
            pair_id TEXT PRIMARY KEY, version INTEGER NOT NULL REFERENCES feed_publications(version),
            digest TEXT NOT NULL, request TEXT NOT NULL, result TEXT NOT NULL,
            known_at INTEGER NOT NULL, start_at INTEGER NOT NULL, end_at INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)


def approved_claims(db, start, end):
    """Approved/completed resource claims overlapping the window, with handoff id.

    Review-stage handoffs have no ``work_claims`` rows until approval, so
    unapproved candidates never occupy capacity here.
    """
    return [dict(row) for row in db.execute("""
        SELECT c.subject, c.start_at, c.end_at, h.id AS handoff, h.state
        FROM work_claims c JOIN work_handoffs h ON c.handoff = h.id
        WHERE h.state IN ('approved', 'completed')
          AND c.start_at < ? AND c.end_at > ?
        ORDER BY c.subject, c.start_at, c.end_at
    """, (end, start))]


def parse_request(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    pair_id = data.get("pair_id", data.get("plan_id"))
    if pair_id is None:
        raise ValueError("Missing fields ['pair_id']")
    identity = feeds.token(pair_id, "pair_id")
    known = feeds.timestamp(data["known_at"], "known_at")
    start, end = feeds.interval(data)
    if known > start:
        raise ValueError("Plan timestamp cannot follow the start of the proposed window")
    room = data.get("room")
    finish = data.get("finish")
    if room is not None:
        room = feeds.token(room, "room").lower()
    if finish is not None:
        finish = feeds.token(finish, "finish").lower()
    pieces = data.get("pieces", data.get("items", data.get("requests")))
    if not isinstance(pieces, list) or not 1 <= len(pieces) <= rules.PAIR_MAX_PIECES:
        raise ValueError("pieces must contain one or two clay pieces for the handoff pair")
    requests = []
    seen = set()
    for item in pieces:
        parsed = rules.parse_pair_piece(item, {"room": room or "", "finish": finish or ""})
        if parsed["piece"] in seen:
            raise ValueError("pieces must name distinct identifiers")
        seen.add(parsed["piece"])
        requests.append(parsed)
    policy = data.get("policy", "constrained_first")
    if policy not in rules.PAIR_POLICIES:
        raise ValueError(f"Unknown allocation policy {policy!r}")
    order = data.get("order")
    if order is not None:
        if not isinstance(order, list) or sorted(feeds.token(value, "order") for value in order) != sorted(seen):
            raise ValueError("order must list every pair piece exactly once")
        order = [feeds.token(value, "order") for value in order]
    allowed = {"pair_id", "plan_id", "known_at", "start_at", "end_at", "room", "finish",
               "pieces", "items", "requests", "policy", "order"}
    extra = sorted(set(data) - allowed)
    if extra:
        raise ValueError(f"Unsupported fields {extra}")
    return {"pair_id": identity, "known_at": known, "start_at": start, "end_at": end,
            "room": room, "finish": finish, "requests": requests, "policy": policy, "order": order}


def present(row, result):
    return dict(result) | {
        "pair_id": row["pair_id"], "plan_id": row["pair_id"],
        "version": row["version"], "known_at": row["known_at"],
        "start_at": row["start_at"], "end_at": row["end_at"],
    }


def get(db, pair_id):
    row = db.execute("SELECT * FROM pair_plans WHERE pair_id=?",
                     (feeds.token(pair_id, "pair_id"),)).fetchone()
    if not row:
        raise ServiceError(404, "pair_plan_unknown", "No saved pair recommendation with this identifier")
    return row


def recommend_pair(db, data):
    parsed = parse_request(data)
    checksum = payload_hash(data)
    previous = db.execute("SELECT digest, result FROM pair_plans WHERE pair_id=?",
                          (parsed["pair_id"],)).fetchone()
    if previous:
        if previous["digest"] != checksum:
            raise ServiceError(409, "pair_conflict",
                               "Use a different pair identifier for a changed request")
        # Same request retry: return the saved arrangement verbatim; never add or alter it.
        return json.loads(previous["result"])
    active = feeds.active(db)
    rows = feeds.rows(db, active["feed"])
    states = operations.snapshot(db, parsed["known_at"], parsed["start_at"])
    booked = approved_claims(db, parsed["start_at"], parsed["end_at"])
    result = rules.propose_pair(rows, parsed["requests"], states, parsed["start_at"],
                                parsed["end_at"], booked, policy=parsed["policy"],
                                order=parsed["order"])
    row = {"pair_id": parsed["pair_id"], "version": active["version"], "digest": checksum,
           "request": encode(data), "known_at": parsed["known_at"],
           "start_at": parsed["start_at"], "end_at": parsed["end_at"]}
    envelope = present(row, result)
    db.execute("""INSERT INTO pair_plans(pair_id, version, digest, request, result,
                                         known_at, start_at, end_at)
                  VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
               (row["pair_id"], row["version"], row["digest"], row["request"],
                encode(envelope), row["known_at"], row["start_at"], row["end_at"]))
    return envelope


# Short alias matching the action's verb family.
recommend = recommend_pair


def inspect_pair(db, data):
    feeds.fields(data, ("pair_id",))
    row = get(db, data["pair_id"])
    stored = json.loads(row["result"])
    live = feeds.active(db, required=False)
    return present(row, stored) | {"request": json.loads(row["request"]),
                                   "live_version": live["version"] if live else 0}


inspect = inspect_pair


def recheck_pair(db, data):
    feeds.fields(data, ("pair_id", "known_at"))
    row = get(db, data["pair_id"])
    at = feeds.timestamp(data["known_at"], "known_at")
    if at < row["known_at"]:
        raise ValueError("Review time cannot predate the recorded pair plan")
    saved = json.loads(row["result"])
    parsed = parse_request(json.loads(row["request"]))
    active = feeds.active(db, required=False)
    live_version = active["version"] if active else 0
    if at > row["start_at"]:
        return {"pair_id": row["pair_id"], "version": row["version"], "live_version": live_version,
                "validity": "window_started", "known_at": at, "changed": [],
                "pieces": [{"piece": piece["piece"], "validity": "window_started"}
                           for piece in saved.get("pieces", [])]}
    states = operations.snapshot(db, at, row["start_at"])
    rows = feeds.rows(db, active["feed"]) if active else []
    booked = approved_claims(db, row["start_at"], row["end_at"])
    checks = rules.revalidate_saved_pair(rows, parsed["requests"], states,
                                         row["start_at"], row["end_at"], booked, saved)
    changed = [check["piece"] for check in checks
               if check["validity"] not in ("current", "still_excluded")]
    if live_version != row["version"]:
        validity = "feed_changed"
        for check in checks:
            check["validity"] = "feed_changed"
            check["reason_code"] = "feed_changed"
            check["reason"] = "线上来源已发布新版本，原 pair 安排需要按新日历重算。"
        changed = [check["piece"] for check in checks]
    elif changed:
        validity = "partially_stale" if len(changed) < len(checks) else "stale"
    else:
        validity = "current"
    fresh = rules.propose_pair(rows, parsed["requests"], states, row["start_at"],
                               row["end_at"], booked, policy=parsed["policy"], order=parsed["order"])
    return {"pair_id": row["pair_id"], "version": row["version"], "live_version": live_version,
            "validity": validity, "known_at": at, "changed": changed,
            "pieces": checks, "fresh": fresh}


recheck = recheck_pair

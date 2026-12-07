"""Bind the online feed, facts, planning and review operations."""
from . import feeds, handoffs, operations, pairing, planning
from . import pottery_turnover as rules


def configure(db):
    feeds.configure(db)
    operations.configure(db)
    planning.configure(db)
    handoffs.configure(db)
    pairing.configure(db)


def stage(db, data):
    return feeds.stage(db, data, rules.normalize)


def submit(db, data):
    return operations.submit(db, data, rules.fact)


def recommend(db, data):
    # A payload carrying a joint piece list is the two-piece handoff request;
    # the original single-piece contract remains unchanged for flat payloads.
    if isinstance(data, dict) and {"pieces", "items", "requests"} & data.keys():
        return pairing.recommend_pair(db, data)
    return planning.make(db, data, rules, handoffs.occupied)


def recheck(db, data):
    return planning.compare(db, data, rules, handoffs.occupied)


def transition(db, data):
    return handoffs.transition(db, data, rules)


ACTIONS = {
    "stage-glaze-room-calendar": stage,
    "publish-glaze-room-calendar": feeds.publish,
    "record-clay-piece-progress": submit,
    "recommend-glaze-turnover": recommend,
    "recommend-glaze-turnover-pair": pairing.recommend_pair,
    "recommend-glaze-turnover-batch": pairing.recommend_pair,
    "recommend-paired-glaze-turnover": pairing.recommend_pair,
    "inspect-pair-proposal": pairing.inspect_pair,
    "recheck-pair-proposal": pairing.recheck_pair,
    "open-glaze-turnover": handoffs.open_review,
    "review-glaze-turnover": transition,
    "inspect-proposal": planning.inspect,
    "recheck-proposal": recheck,
    "list-proposals": planning.review_queue,
    "inspect-handoff": handoffs.detail,
    "list-pending-handoffs": handoffs.inbox,
    "inspect-claimed-slots": handoffs.conflicts,
    "feed-publications": feeds.history,
    "fact-history": operations.timeline,
    "facts-at": operations.by_subject,
    "feed-fact-changes": operations.changes,
    "compare-live-facts": operations.reconcile,
    **rules.ACTIONS,
}

REPLAY_ACTIONS = {
    # Joint recommendations are natural-key idempotent on pair_id+digest and
    # also honour an explicit Idempotency-Key so a retried request never adds
    # or changes the saved arrangement.
    "recommend-glaze-turnover-pair",
    "recommend-glaze-turnover-batch",
    "recommend-paired-glaze-turnover",
}

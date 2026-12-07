"""Sequence a glazing bench slot and a verified rack collection handoff."""
from collections import defaultdict
import itertools

from . import feeds, operations, planning


REQUIRED = ("piece", "room", "finish", "ware_cm", "bench_seconds", "dry_minimum", "dry_maximum")
OPTIONAL = ("limit",)
FIELDS = ("id", "kind", "room", "finishes", "max_dimension", "start_at", "end_at", "buffer", "priority")


def normalize(row):
    feeds.fields(row, FIELDS)
    start, end = feeds.interval(row)
    kind = row["kind"]
    if kind not in ("bench", "rack"):
        raise ValueError("Room calendar entry must be a bench or a rack")
    buffer = feeds.number(row["buffer"], "buffer", 0, 3600)
    if buffer >= end - start:
        raise ValueError("Transition buffer must be shorter than the slot")
    return {"id": feeds.token(row["id"], "id"), "kind": kind,
            "room": feeds.token(row["room"], "room").lower(), "finishes": feeds.tags(row["finishes"], "finishes", 6),
            "max_dimension": feeds.number(row["max_dimension"], "max_dimension", 5, 150), "start_at": start, "end_at": end,
            "buffer": buffer, "priority": feeds.number(row["priority"], "priority", 0, 9)}


def fact(subject, state):
    if not isinstance(state, dict):
        raise ValueError("A studio update must be keyed by piece or slot state")
    kind = state.get("kind")
    if kind == "slot":
        feeds.fields(state, ("kind", "open"))
        return {"kind": "slot", "open": feeds.boolean(state["open"], "open")}
    if kind == "piece":
        feeds.fields(state, ("kind", "status", "ready_at"))
        status = state["status"]
        if status not in ("ready", "wet", "hold"):
            raise ValueError("Piece status must be ready, wet or hold")
        return {"kind": "piece", "status": status, "ready_at": feeds.timestamp(state["ready_at"], "ready_at")}
    raise ValueError("Unsupported studio update kind")


def query(data):
    dry_min = feeds.number(data["dry_minimum"], "dry_minimum", 60, 86400 * 3)
    dry_max = feeds.number(data["dry_maximum"], "dry_maximum", dry_min, 86400 * 5)
    return {"piece": feeds.token(data["piece"], "piece"), "room": feeds.token(data["room"], "room").lower(),
            "finish": feeds.token(data["finish"], "finish").lower(),
            "ware_cm": feeds.number(data["ware_cm"], "ware_cm", 5, 120),
            "bench_seconds": feeds.number(data["bench_seconds"], "bench_seconds", 60, 7200),
            "dry_minimum": dry_min, "dry_maximum": dry_max,
            "limit": feeds.number(data.get("limit", 3), "limit", 1, 10)}


def eligible(row, request, state, start, end):
    if state and (state.state["kind"] != "slot" or not state.state["open"]):
        return "slot_closed_or_mislabeled"
    if request["room"] != row["room"] or request["finish"] not in row["finishes"]:
        return "room_or_finish_unsupported"
    if row["max_dimension"] < request["ware_cm"]:
        return "ware_too_large"
    if max(start, row["start_at"]) >= min(end, row["end_at"]):
        return "slot_outside_turnover_window"
    return None


def timeline(bench, rack, request, ready_at, start, end):
    return schedule_after(bench, rack, request, ready_at, start, end)


def schedule_after(bench, rack, request, ready_at, start, end, after_bench_end=None):
    first = max(bench["start_at"], start, ready_at)
    travel = bench["buffer"] + rack["buffer"]
    # Delay the bench if needed so the dried piece can move directly into the reserved rack time.
    first = max(first, rack["start_at"] - request["bench_seconds"] - travel)
    if after_bench_end is not None:
        # Sequence behind an earlier claim on the same shared bench (half-open intervals).
        first = max(first, after_bench_end)
    bench_done = first + request["bench_seconds"]
    rack_start = bench_done + travel
    collection = rack_start + request["dry_minimum"]
    if bench_done + bench["buffer"] > min(bench["end_at"], end):
        return None
    if not rack["start_at"] <= rack_start < collection <= min(rack["end_at"], end):
        return None
    latest = min(rack_start + request["dry_maximum"], rack["end_at"], end)
    return {"bench_start": first, "bench_done": bench_done, "transfer_seconds": travel,
            "rack_start": rack_start, "earliest_collect": collection, "latest_collect": latest}


def propose(rows, request, states, start, end, booked):
    piece = states.get(request["piece"])
    if not piece or piece.state["kind"] != "piece" or piece.state["status"] != "ready":
        return [], {request["piece"]: "ready_completion_unconfirmed"}
    if piece.state["ready_at"] > piece.recorded_at:
        return [], {request["piece"]: "completion_timestamp_in_future"}
    available = defaultdict(list)
    omitted = {}
    for row in rows:
        rejected = eligible(row, request, states.get(row["id"]), start, end)
        if row["id"] == request["piece"]:
            rejected = "piece_identifier_collision"
        if rejected:
            omitted[row["id"]] = rejected
        else:
            available[row["kind"]].append(row)
    outcomes = []
    for bench in available["bench"]:
        for rack in available["rack"]:
            assay = timeline(bench, rack, request, piece.state["ready_at"], start, end)
            if not assay:
                continue
            claims = [planning.claim(bench["id"], assay["bench_start"], assay["bench_done"] + bench["buffer"]),
                      planning.claim(rack["id"], assay["rack_start"], assay["latest_collect"]),
                      planning.claim(request["piece"], assay["bench_start"], assay["latest_collect"])]
            if planning.conflicts(claims, booked):
                continue
            wait = assay["latest_collect"] - assay["earliest_collect"]
            score = 4 * (bench["priority"] + rack["priority"]) + min(wait // 60, 30)
            identity = f'{bench["id"]}+{rack["id"]}'
            evidence = assay | {"piece": request["piece"], "finish": request["finish"], "collection_buffer_seconds": wait}
            current = planning.option(identity, score, claims, evidence, operations.referenced(states, [c["subject"] for c in claims]))
            outcomes.append((assay["earliest_collect"], current))
    outcomes.sort(key=lambda item: (item[0], -item[1]["score"], item[1]["id"]))
    if not outcomes:
        omitted[request["piece"]] = "bench_rack_or_collection_buffer_unavailable"
    return [item for _, item in outcomes[:request["limit"]]], omitted


# ---------------------------------------------------------------------------
# Joint sequencing for the evening handoff pair (one room, one bench, racks).
#
# The single-piece planner ranks each piece independently and its tie-break can
# hand the flexible piece the only wide rack.  The pair solver enumerates whole
# two-piece arrangements, sequences the shared bench, and returns every piece
# with either a concrete option or a specific exclusion reason.  Approved
# occupations are passed in as ``booked``; review-stage candidates never reach
# that list (see handoffs.occupied).
# ---------------------------------------------------------------------------

PAIR_PIECE_REQUIRED = ("piece", "ware_cm", "bench_seconds", "dry_minimum", "dry_maximum")
PAIR_PIECE_OPTIONAL = ("room", "finish", "priority")
PAIR_POLICIES = ("constrained_first", "earliest_pickup", "request_order")
PAIR_MAX_PIECES = 2

PAIR_REASONS = {
    "ready_completion_unconfirmed": "未收到 {piece} 的实际前道完工回报，无法签发其上釉与入架安排（明确退化状态）。",
    "completion_timestamp_in_future": "{piece} 的完工时间晚于录入时间，来自未来的完工回报不可签发。",
    "approved_occupation_conflict": "{piece} 所需资源在交接窗内已被已审批安排占用（{resources}）；守住已审批占用，未审批候选不占资源，本坯落空。",
    "pair_resource_contention": "晚班窗口内一张台面与两架无法同时连贯容纳两只坯（{resources}）；按分配策略保住 {kept}，{piece} 只能等下一窑或改窗重排。",
    "ware_too_large": "{piece} 尺寸 {ware_cm}cm 超过架位上限，大坯只能进宽架，尺寸超限必须排除。",
    "room_or_finish_unsupported": "{piece} 的房间或釉面不在已发布来源支持范围内。",
    "slot_closed_or_mislabeled": "{piece} 关联的台面或架位状态为关闭或标注错误。",
    "slot_outside_turnover_window": "资源时段与本次交接窗口没有交集。",
    "timeline_buffer_infeasible": "{piece} 的上釉、搬运与干燥最短时间无法在台面清理缓冲和架位窗口内连贯排下。",
    "bench_rack_or_collection_buffer_unavailable": "{piece} 的上釉、缓冲、入架与干燥领取窗口无法同时满足。",
    "pair_unresolved": "{piece} 未能排入本次交接。",
}


def parse_pair_piece(item, shared):
    """Validate one piece spec; room/finish may be shared at pair level or per piece."""
    if not isinstance(item, dict):
        raise ValueError("Each pair piece must be an object")
    feeds.fields(item, PAIR_PIECE_REQUIRED, PAIR_PIECE_OPTIONAL)
    room = item.get("room") or shared.get("room")
    finish = item.get("finish") or shared.get("finish")
    if not isinstance(room, str) or not room or not isinstance(finish, str) or not finish:
        raise ValueError("room and finish must be supplied for every pair piece")
    parsed = query({"piece": item["piece"], "room": room, "finish": finish,
                    "ware_cm": item["ware_cm"], "bench_seconds": item["bench_seconds"],
                    "dry_minimum": item["dry_minimum"], "dry_maximum": item["dry_maximum"]})
    parsed["priority"] = feeds.number(item.get("priority", 0), "priority", 0, 9)
    return parsed


def _interval_hit(claim, intervals, subject_scoped=True):
    for taken in intervals or ():
        if subject_scoped and taken.get("subject") != claim["subject"]:
            continue
        if claim["start_at"] < taken["end_at"] and taken["start_at"] < claim["end_at"]:
            return taken
    return None


def _seed_busy(booked):
    busy = defaultdict(list)
    for claim in booked or ():
        busy[claim["subject"]].append({key: claim.get(key) for key in
                                       ("subject", "start_at", "end_at", "handoff", "state")})
    return busy


def _fact_gate(request, states):
    piece = states.get(request["piece"])
    if not piece or piece.state.get("kind") != "piece" or piece.state.get("status") != "ready":
        return None, "ready_completion_unconfirmed"
    if piece.state["ready_at"] > piece.recorded_at:
        return piece, "completion_timestamp_in_future"
    return piece, None


def _row_sets(rows, request, states, start, end):
    benches, racks, omitted = [], [], {}
    for row in rows:
        rejected = eligible(row, request, states.get(row["id"]), start, end)
        if row["id"] == request["piece"]:
            rejected = "piece_identifier_collision"
        if rejected:
            omitted[row["id"]] = rejected
        elif row["kind"] == "bench":
            benches.append(row)
        elif row["kind"] == "rack":
            racks.append(row)
    return benches, racks, omitted


def _build_placement(request, fact, bench, rack, states, start, end, busy):
    after = None
    if busy.get(bench["id"]):
        after = max(interval["end_at"] for interval in busy[bench["id"]])
    assay = schedule_after(bench, rack, request, fact.state["ready_at"], start, end, after)
    if assay is None:
        return None, "timeline_buffer_infeasible", []
    claims = [planning.claim(bench["id"], assay["bench_start"], assay["bench_done"] + bench["buffer"]),
              planning.claim(rack["id"], assay["rack_start"], assay["latest_collect"]),
              planning.claim(request["piece"], assay["bench_start"], assay["latest_collect"])]
    blocked = []
    for claim in claims:
        hit = _interval_hit(claim, busy.get(claim["subject"]))
        if hit is not None:
            blocked.append({"subject": claim["subject"],
                            "candidate_start": claim["start_at"], "candidate_end": claim["end_at"],
                            "held_start": hit["start_at"], "held_end": hit["end_at"],
                            "handoff": hit.get("handoff"), "state": hit.get("state")})
    if blocked:
        return None, "approved_occupation_conflict", blocked
    wait = assay["latest_collect"] - assay["earliest_collect"]
    score = 4 * (bench["priority"] + rack["priority"]) + min(wait // 60, 30)
    identity = f'{bench["id"]}+{rack["id"]}'
    evidence = assay | {"piece": request["piece"], "finish": request["finish"],
                        "collection_buffer_seconds": wait}
    option = planning.option(identity, score, claims, evidence,
                             operations.referenced(states, [c["subject"] for c in claims]))
    return {"piece": request["piece"], "bench": bench, "rack": rack, "assay": assay,
            "claims": claims, "option": option}, None, []


def _enumerate_order(order, index, busy, chosen, plans, contexts):
    if index == len(order):
        plans.append({"order": list(order), "items": list(chosen)})
        return
    pid = order[index]
    ctx = contexts[pid]
    if ctx["fact"] is None:
        return
    for bench in ctx["benches"]:
        for rack in ctx["racks"]:
            placement, _, _ = _build_placement(ctx["request"], ctx["fact"], bench, rack,
                                                ctx["states"], ctx["start"], ctx["end"], busy)
            if placement is None:
                continue
            next_busy = defaultdict(list, {subject: list(intervals) for subject, intervals in busy.items()})
            for claim in placement["claims"]:
                next_busy[claim["subject"]].append(claim)
            chosen.append(placement)
            _enumerate_order(order, index + 1, next_busy, chosen, plans, contexts)
            chosen.pop()


def _joint_plans(pids, contexts, booked):
    plans = [{"order": [], "items": [], "subset": []}]
    count = len(pids)
    for mask in range(1, 1 << count):
        subset = [pids[i] for i in range(count) if mask & (1 << i)]
        for perm in itertools.permutations(subset):
            _enumerate_order(list(perm), 0, _seed_busy(booked), [], plans, contexts)
    for plan in plans:
        plan["subset"] = [item["piece"] for item in plan["items"]]
    return plans


def _priority_order(requests, contexts, solo, policy, explicit_order):
    pids = [request["piece"] for request in requests]
    if explicit_order:
        return [pid for pid in explicit_order if pid in pids]
    if policy == "earliest_pickup":
        def collect_key(pid):
            collects = [item["assay"]["earliest_collect"] for item in solo.get(pid, [])]
            return (min(collects) if collects else 10**30, pid)
        return sorted(pids, key=collect_key)
    if policy == "request_order":
        return pids
    def constrained_key(pid):
        rack_choices = len(contexts[pid]["racks"])
        collects = [item["assay"]["earliest_collect"] for item in solo.get(pid, [])]
        return (rack_choices, min(collects) if collects else 10**30, pid)
    return sorted(pids, key=constrained_key)


def _plan_rank(plan, priority_order):
    placed = {item["piece"] for item in plan["items"]}
    protection = tuple(0 if pid in placed else 1 for pid in priority_order)
    total_collect = sum(item["assay"]["earliest_collect"] for item in plan["items"])
    total_score = sum(item["option"]["score"] for item in plan["items"])
    signature = "|".join(f'{item["piece"]}={item["option"]["id"]}'
                         for item in sorted(plan["items"], key=lambda entry: entry["piece"]))
    return (-len(placed), protection, total_collect, -total_score, signature)


def _blocker_resources(blocked):
    resources = []
    seen = set()
    for hit in blocked:
        label = hit["subject"]
        if hit.get("handoff"):
            label += f'（已审批交接 {hit["handoff"]}）'
        key = (hit["subject"], hit.get("handoff"), hit["held_start"], hit["held_end"])
        if key not in seen:
            seen.add(key)
            resources.append(label)
    return "、".join(resources) or "共享台架"


def _exclusion(pid, ctx, solo_items, best_plan, priority_order, policy):
    request = ctx["request"]
    if ctx["gate_code"]:
        return ctx["gate_code"], PAIR_REASONS[ctx["gate_code"]].format(piece=pid), {"blocked_by": [], "contested": []}
    booked = ctx["booked"]
    # Attribute approved occupation by testing the piece's own earliest
    # schedule (without partner sequencing) against current approved claims.
    external_blocked = []
    for bench in ctx["benches"]:
        for rack in ctx["racks"]:
            assay = timeline(bench, rack, request, ctx["fact"].state["ready_at"],
                             ctx["start"], ctx["end"])
            if assay is None:
                continue
            claims = [planning.claim(bench["id"], assay["bench_start"], assay["bench_done"] + bench["buffer"]),
                      planning.claim(rack["id"], assay["rack_start"], assay["latest_collect"]),
                      planning.claim(pid, assay["bench_start"], assay["latest_collect"])]
            for claim in claims:
                hit = _interval_hit(claim, booked)
                if hit is not None:
                    external_blocked.append({"subject": claim["subject"],
                                             "candidate_start": claim["start_at"], "candidate_end": claim["end_at"],
                                             "held_start": hit["start_at"], "held_end": hit["end_at"],
                                             "handoff": hit.get("handoff"), "state": hit.get("state")})
    if solo_items:
        kept_claims = [(claim, item["piece"]) for item in best_plan["items"] if item["piece"] != pid
                       for claim in item["claims"]]
        best_solo = min(solo_items, key=lambda item: (item["assay"]["earliest_collect"],
                                                       -item["option"]["score"], item["option"]["id"]))
        contested = []
        for claim in best_solo["claims"]:
            same_subject = [entry for entry in kept_claims if entry[0]["subject"] == claim["subject"]]
            for held, owner in same_subject:
                if claim["start_at"] < held["end_at"] and held["start_at"] < claim["end_at"]:
                    contested.append({"subject": claim["subject"],
                                      "candidate_start": claim["start_at"], "candidate_end": claim["end_at"],
                                      "held_start": held["start_at"], "held_end": held["end_at"],
                                      "held_piece": owner})
        kept = [item["piece"] for item in best_plan["items"]]
        kept_text = "、".join(kept) if kept else "另一坯"
        resources = "、".join(sorted({entry["subject"] for entry in contested})) or "台面与架位"
        reason = PAIR_REASONS["pair_resource_contention"].format(
            piece=pid, resources=resources, kept=kept_text, policy=policy)
        return "pair_resource_contention", reason, {"blocked_by": [], "contested": contested}
    if external_blocked:
        blockers = []
        seen = set()
        for hit in external_blocked:
            key = (hit["subject"], hit.get("handoff"), hit["held_start"], hit["held_end"])
            if key in seen:
                continue
            seen.add(key)
            blockers.append(hit)
        reason = PAIR_REASONS["approved_occupation_conflict"].format(
            piece=pid, resources=_blocker_resources(blockers))
        return "approved_occupation_conflict", reason, {"blocked_by": blockers, "contested": []}
    if not ctx["racks"]:
        codes = list(ctx["row_omitted"].values())
        code = "ware_too_large" if "ware_too_large" in codes else (codes[0] if codes else "room_or_finish_unsupported")
        if code == "ware_too_large":
            reason = PAIR_REASONS["ware_too_large"].format(piece=pid, ware_cm=request["ware_cm"])
        else:
            reason = PAIR_REASONS.get(code, PAIR_REASONS["pair_unresolved"]).format(piece=pid)
        return code, reason, {"blocked_by": [], "contested": []}
    reason = PAIR_REASONS["bench_rack_or_collection_buffer_unavailable"].format(piece=pid)
    return "bench_rack_or_collection_buffer_unavailable", reason, {"blocked_by": [], "contested": []}


def pair_summary(result):
    status = result["pair_status"]
    if status == "both_scheduled":
        lines = ["两只干陶坯均可排入南间晚班交接，已按约束换序："]
        for row in result["sequence"]:
            lines.append(
                f'{row["position"]}. {row["piece"]} 用台面 {row["bench"]} 上釉'
                f'（{row["bench_start"]}–{row["bench_done"]}），入架 {row["rack"]}'
                f'（{row["rack_start"]} 起，最早领取 {row["earliest_collect"]}）。')
        lines.append("只能进宽架的大坯优先锁定宽架，两架都可放的小坯改排另一架并在台面后序周转，两只均有结果。")
        return "".join(lines)
    if status == "partial":
        kept = "、".join(result["kept"])
        lines = [f"窗口资源只够保住一只：保住 {kept}。"]
        for piece in result["pieces"]:
            if piece["status"] == "scheduled":
                opt = piece["option"]
                lines.append(f'{piece["piece"]} 排入 {opt["id"]}；')
            else:
                lines.append(f'{piece["piece"]} 落空：{piece["reason"]}')
        lines.append("已审批占用照常保留，仅处于审查/候选状态的安排不占资源。")
        return "".join(lines)
    lines = ["两只陶坯本次均未能排入："]
    for piece in result["pieces"]:
        lines.append(f'{piece["piece"]}：{piece["reason"]}')
    return "".join(lines)


def propose_pair(rows, requests, states, start, end, booked,
                 policy="constrained_first", order=None):
    """Solve a one- or two-piece joint turnover and return per-piece outcomes.

    ``requests`` are normalized query dicts (see :func:`parse_pair_piece`).
    ``booked`` is the current approved/completed claim set.  The result never
    raises for a merely infeasible piece: every requested piece appears with a
    scheduled option or a stable exclusion code and Chinese explanation.
    """
    if not isinstance(requests, list) or not 1 <= len(requests) <= PAIR_MAX_PIECES:
        raise ValueError("A pair recommendation needs one or two piece requests")
    if policy not in PAIR_POLICIES:
        raise ValueError(f"Unknown allocation policy {policy!r}")
    pids = [request["piece"] for request in requests]
    if len(set(pids)) != len(pids):
        raise ValueError("Pair pieces must use distinct identifiers")
    if order is not None and (not isinstance(order, list) or sorted(order) != sorted(pids)):
        raise ValueError("order must list every pair piece exactly once")
    booked = list(booked or ())

    contexts, solo = {}, {}
    resource_rejections = {}
    for request in requests:
        pid = request["piece"]
        fact, gate_code = _fact_gate(request, states)
        if gate_code is not None:
            # A missing/unconfirmed or future-dated completion is a hard
            # preclusion: the piece never enters joint enumeration, but its
            # stable code is carried into the per-piece explanation.
            fact = None
        benches, racks, row_omitted = _row_sets(rows, request, states, start, end)
        contexts[pid] = {"request": request, "fact": fact, "gate_code": gate_code,
                         "benches": benches, "racks": racks, "row_omitted": row_omitted,
                         "states": states, "start": start, "end": end, "booked": booked}
        resource_rejections[pid] = row_omitted
        if fact is None:
            solo[pid] = []
            continue
        solo_plans = []
        _enumerate_order([pid], 0, _seed_busy(booked), [], solo_plans, contexts)
        solo[pid] = [plan["items"][0] for plan in solo_plans if plan["items"]]

    priority_order = _priority_order(requests, contexts, solo, policy, order)
    plans = _joint_plans(pids, contexts, booked)
    best = min(plans, key=lambda plan: _plan_rank(plan, priority_order))
    best_items = {item["piece"]: item for item in best["items"]}

    sequence_rows = sorted(best["items"], key=lambda item: (item["assay"]["bench_start"], item["piece"]))
    sequence = []
    for position, item in enumerate(sequence_rows, 1):
        assay = item["assay"]
        sequence.append({"position": position, "piece": item["piece"],
                         "bench": item["bench"]["id"], "rack": item["rack"]["id"],
                         **{key: assay[key] for key in ("bench_start", "bench_done", "transfer_seconds",
                                                        "rack_start", "earliest_collect", "latest_collect")}})
    positions = {row["piece"]: row["position"] for row in sequence}

    pieces = []
    for request in requests:
        pid = request["piece"]
        if pid in best_items:
            item = best_items[pid]
            pieces.append({"piece": pid, "id": pid, "status": "scheduled", "ok": True,
                            "sequence_position": positions[pid], "option": item["option"],
                            "recommendation": item["option"],
                            "reason_code": None, "reason": None,
                            "blocked_by": [], "contested": []})
        else:
            code, reason, detail = _exclusion(pid, contexts[pid], solo.get(pid, []),
                                              best, priority_order, policy)
            pieces.append({"piece": pid, "id": pid, "status": "excluded", "ok": False,
                            "sequence_position": None, "option": None, "recommendation": None,
                            "reason_code": code, "reason": reason,
                            "blocked_by": detail["blocked_by"], "contested": detail["contested"]})

    scheduled = [piece["piece"] for piece in pieces if piece["status"] == "scheduled"]
    excluded = [{"piece": piece["piece"], "reason_code": piece["reason_code"],
                 "reason": piece["reason"], "blocked_by": piece["blocked_by"],
                 "contested": piece["contested"]}
                for piece in pieces if piece["status"] == "excluded"]
    pair_status = "both_scheduled" if len(scheduled) == len(pieces) else (
        "partial" if scheduled else "no_match")
    result = {"pair_status": pair_status,
              "status": "recommendations" if scheduled else "no_match",
              "both_scheduled": pair_status == "both_scheduled",
              "all_scheduled": pair_status == "both_scheduled",
              "policy": policy, "priority_order": priority_order,
              "sequence": sequence, "pieces": pieces, "results": pieces,
              "options": [piece["option"] for piece in pieces if piece["option"] is not None],
              "scheduled": scheduled, "kept": scheduled, "excluded": excluded,
              "resource_rejections": resource_rejections,
              "omissions": {item["piece"]: item["reason_code"] for item in excluded}}
    result["summary"] = pair_summary(result)
    return result


# Aliases for callers that prefer the sequencing vocabulary.
solve_pair = propose_pair
sequence_pair = propose_pair


def revalidate_saved_pair(rows, requests, states, start, end, booked, saved):
    """Re-check a saved joint arrangement in its saved sequence context.

    Unlike a fresh global solve, each saved piece is re-timetabled behind the
    same predecessor bench claim it was originally sequenced against.  A new
    fact for one piece therefore changes only that piece's verdict.
    """
    by_pid = {request["piece"]: request for request in requests}
    row_by_id = {row["id"]: row for row in rows}
    saved_pieces = {piece["piece"]: piece for piece in saved.get("pieces", [])}
    checks = []
    # Chain bench sequencing from (a) current approved occupations and
    # (b) the SAVED arrangement intervals, so a stale predecessor never
    # rewrites the context of an unaffected successor.
    bench_cursor = {}
    for claim in booked:
        bench_cursor[claim["subject"]] = max(bench_cursor.get(claim["subject"], 0), claim["end_at"])
    for row in saved.get("sequence", []):
        pid = row["piece"]
        saved_piece = saved_pieces.get(pid)
        request = by_pid.get(pid)
        bench = row_by_id.get(row["bench"])
        rack = row_by_id.get(row["rack"])
        saved_option = (saved_piece or {}).get("option") or {}
        after = bench_cursor.get(bench["id"]) if bench is not None else None
        if bench is not None:
            for claim in saved_option.get("claims", []):
                if claim.get("subject") == bench["id"]:
                    bench_cursor[bench["id"]] = max(bench_cursor.get(bench["id"], 0), claim["end_at"])
        if saved_piece is None or request is None or bench is None or rack is None:
            checks.append({"piece": pid, "validity": "feed_changed",
                           "reason_code": "feed_changed", "reason": "保存的台架资源在当前来源中不存在"})
            continue
        fact, gate_code = _fact_gate(request, states)
        if fact is None:
            checks.append({"piece": pid, "validity": "fact_changed", "reason_code": gate_code,
                           "reason": PAIR_REASONS[gate_code].format(piece=pid), "option": None})
            continue
        assay = schedule_after(bench, rack, request, fact.state["ready_at"], start, end, after)
        if assay is None:
            checks.append({"piece": pid, "validity": "no_longer_recommended",
                           "reason_code": "bench_rack_or_collection_buffer_unavailable",
                           "reason": PAIR_REASONS["bench_rack_or_collection_buffer_unavailable"].format(piece=pid),
                           "option": None})
            continue
        claims = [planning.claim(bench["id"], assay["bench_start"], assay["bench_done"] + bench["buffer"]),
                  planning.claim(rack["id"], assay["rack_start"], assay["latest_collect"]),
                  planning.claim(pid, assay["bench_start"], assay["latest_collect"])]
        taken = []
        for claim in claims:
            hit = _interval_hit(claim, booked)
            if hit is not None:
                taken.append({"subject": claim["subject"], "handoff": hit.get("handoff")})
        wait = assay["latest_collect"] - assay["earliest_collect"]
        score = 4 * (bench["priority"] + rack["priority"]) + min(wait // 60, 30)
        identity = f'{bench["id"]}+{rack["id"]}'
        evidence = assay | {"piece": pid, "finish": request["finish"],
                            "collection_buffer_seconds": wait}
        refreshed = planning.option(identity, score, claims, evidence,
                                     operations.referenced(states, [c["subject"] for c in claims]))
        if taken:
            checks.append({"piece": pid, "validity": "capacity_taken",
                           "reason_code": "approved_occupation_conflict",
                           "reason": PAIR_REASONS["approved_occupation_conflict"].format(
                               piece=pid, resources=_blocker_resources(taken)),
                           "option": refreshed})
        elif refreshed != saved_option:
            own_event = (refreshed.get("facts") or {}).get(pid)
            saved_event = (saved_option.get("facts") or {}).get(pid)
            if own_event != saved_event or saved_piece.get("status") != "scheduled":
                validity, code = "fact_changed", "upstream_fact_updated"
                reason = f"{pid} 的上游完工事实已更新（事件 {saved_event} → {own_event}），该安排需要重新签发。"
            else:
                validity, code = "evidence_changed", "evidence_changed"
                reason = f"{pid} 的资源证据或时间窗已变化，原安排不再可直接复核。"
            checks.append({"piece": pid, "validity": validity, "reason_code": code,
                           "reason": reason, "option": refreshed})
        else:
            checks.append({"piece": pid, "validity": "current", "reason_code": None,
                           "reason": None, "option": refreshed})
    for piece in saved.get("pieces", []):
        pid = piece["piece"]
        if pid in {check["piece"] for check in checks}:
            continue
        checks.append({"piece": pid, "validity": "still_excluded" if piece["status"] == "excluded" else "current",
                       "reason_code": piece.get("reason_code"), "reason": piece.get("reason"),
                       "option": piece.get("option")})
    return checks


def readiness(db, data):
    feeds.fields(data, ("piece", "known_at"))
    piece = feeds.token(data["piece"], "piece")
    known = feeds.timestamp(data["known_at"], "known_at")
    latest = operations.snapshot(db, known, known).get(piece)
    if not latest or latest.state["kind"] != "piece":
        return {"piece": piece, "status": "unconfirmed"}
    return {"piece": piece, "status": latest.state["status"], "ready_at": latest.state["ready_at"], "event": latest.number}


ACTIONS = {"inspect-piece-drying": readiness}


def room_windows(db, data):
    feeds.fields(data, ("room", "start_at", "end_at", "known_at"))
    room = feeds.token(data["room"], "room").lower()
    start, end = feeds.interval(data)
    known = feeds.timestamp(data["known_at"], "known_at")
    active = feeds.active(db)
    facts = operations.snapshot(db, known, start)
    candidate = {"bench": [], "rack": []}
    for row in feeds.rows(db, active["feed"]):
        fact = facts.get(row["id"])
        blocked = fact and (fact.state["kind"] != "slot" or not fact.state["open"])
        if row["room"] == room and not blocked and row["start_at"] < end and row["end_at"] > start:
            candidate[row["kind"]].append(row["id"])
    return active | {"room": room, "schedule": candidate}


ACTIONS["inspect-glaze-room-capacity"] = room_windows

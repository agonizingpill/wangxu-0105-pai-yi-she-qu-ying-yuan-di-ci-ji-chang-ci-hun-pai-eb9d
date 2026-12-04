"""Waitlist commands that turn refunded low-stimulation seats into expiring holds."""
from runtime.errors import BusinessError

from domain import audience, curation, programming, sensory_review
from domain.input import code, integer, require_row, rows, transition
from domain.waitlist_matching import DEFAULT_HOLD_TTL, RANK_LIMIT, match

def entry(conn, key):
    return require_row(conn.execute("SELECT * FROM waitlist_entries WHERE code=?", (key,)).fetchone(),
                       "Waitlist entry not found")


def seat(conn, key):
    return require_row(conn.execute("SELECT * FROM refunded_seats WHERE code=?", (key,)).fetchone(),
                       "Refunded seat not found")


def screenable(conn, showing_key, moment):
    """True when the showing's current revision can still be screened at ``moment``."""
    record = programming.show(conn, showing_key)
    if record["state"] != "open" or record["active"] is None:
        return False
    config = programming.revision(conn, showing_key, record["active"])
    if config["starts"] < moment:
        return False
    try:
        programming.authorize(conn, config["permit"], record, config)
        sensory_review.proof_for(conn, config, moment)
    except BusinessError:
        return False
    return True


def live_ranks(conn, audience_key, moment):
    """Current recommendation snapshot for one audience as {showing: rank}."""
    profile = audience.active(conn, audience_key)
    snapshot = curation.snapshot(conn, audience_key, moment, RANK_LIMIT)
    return {option["showing"]: option["rank"] for option in snapshot["options"]}


def join(conn, data):
    key = code(data, "entry")
    audience_key = code(data, "audience")
    showing_key = code(data, "showing")
    moment = integer(data, "as_of")
    if not screenable(conn, showing_key, moment):
        raise BusinessError("That showing is not currently available for low-stimulation booking")
    ranks = live_ranks(conn, audience_key, moment)
    if showing_key not in ranks:
        raise BusinessError("Showings must come from the audience's current visible recommendations")
    duplicate = conn.execute(
        "SELECT code FROM waitlist_entries WHERE audience=? AND showing=? AND state IN ('waiting','holding')",
        (audience_key, showing_key),
    ).fetchone()
    if duplicate:
        raise BusinessError("The audience already waits on this showing")
    conn.execute(
        """
        INSERT INTO waitlist_entries(code,audience,showing,preferred_rank,joined_at,state,updated_at)
        VALUES(?,?,?,?,?,'waiting',?)
        """, (key, audience_key, showing_key, ranks[showing_key], moment, moment),
    )
    transition(conn, key, "waitlist-joined", showing_key)
    return entry(conn, key)


def refund(conn, data):
    """Register a refunded ticket; retries with the same receipt never add a seat."""
    seat_key = code(data, "seat")
    receipt = code(data, "receipt")
    showing_key = code(data, "showing")
    moment = integer(data, "as_of")
    ttl = integer(data, "hold_ttl", minimum=60, maximum=86400) if "hold_ttl" in data else DEFAULT_HOLD_TTL
    existing = conn.execute("SELECT * FROM refunded_seats WHERE receipt=?", (receipt,)).fetchone()
    if existing:
        return seat(conn, existing["code"])
    if not screenable(conn, showing_key, moment):
        raise BusinessError("Only seats from still-screenable low-stimulation showings can be refunded in")
    config = programming.revision(conn, showing_key, programming.show(conn, showing_key)["active"])
    if config["arrangement"] != "gentle":
        raise BusinessError("The waitlist only covers gentle low-stimulation showings")
    conn.execute(
        "INSERT INTO refunded_seats(code,receipt,showing,refunded_at,hold_ttl,status) VALUES(?,?,?,?,?,'available')",
        (seat_key, receipt, showing_key, moment, ttl),
    )
    transition(conn, seat_key, "seat-refunded", showing_key)
    return allocate(conn, moment)


def sweep_expired(conn, moment):
    """Release every hold whose deadline has passed; freed seats return to the pool."""
    expired = conn.execute(
        "SELECT * FROM waitlist_entries WHERE state='holding' AND held_until<=?", (moment,),
    ).fetchall()
    for record in expired:
        conn.execute("UPDATE refunded_seats SET status='available' WHERE code=?", (record["seat_code"],))
        conn.execute(
            "UPDATE waitlist_entries SET state='waiting',seat_code=NULL,held_until=NULL,updated_at=? WHERE code=?",
            (moment, record["code"]),
        )
        transition(conn, record["code"], "hold-expired", record["seat_code"])
    return len(expired)


def available_pool(conn):
    pool = {}
    for record in conn.execute(
        "SELECT code,showing FROM refunded_seats WHERE status='available' ORDER BY refunded_at,code"
    ):
        pool.setdefault(record["showing"], []).append(record["code"])
    return pool


def allocate(conn, moment):
    """Match still-waiting audiences to currently available, still-screenable seats."""
    sweep_expired(conn, moment)
    waiting_rows = conn.execute(
        "SELECT * FROM waitlist_entries WHERE state='waiting' ORDER BY joined_at,code"
    ).fetchall()
    pool = available_pool(conn)
    if not waiting_rows or not pool:
        return board(conn, moment)
    waiting = []
    for record in waiting_rows:
        ranks = live_ranks(conn, record["audience"], moment)
        ranks = {showing: rank for showing, rank in ranks.items() if showing in pool}
        waiting.append({"row": record, "ranks": ranks})
    for chosen, seat_key, rank in match(waiting, pool):
        record = chosen["row"]
        ttl = seat(conn, seat_key)["hold_ttl"]
        deadline = moment + ttl
        conn.execute(
            "UPDATE refunded_seats SET status='held' WHERE code=? AND status='available'", (seat_key,),
        )
        conn.execute(
            """
            UPDATE waitlist_entries SET state='holding',seat_code=?,held_until=?,updated_at=?
            WHERE code=? AND state='waiting'
            """, (seat_key, deadline, moment, record["code"]),
        )
        transition(conn, record["code"], "hold-offered", f"{seat_key}@{deadline}")
    return board(conn, moment)


def resolve(conn, data):
    """Process confirmations and releases together, then re-offer every freed seat."""
    moment = integer(data, "as_of")
    expired_codes = {record["code"] for record in conn.execute(
        "SELECT code FROM waitlist_entries WHERE state='holding' AND held_until<=?", (moment,),
    ).fetchall()}
    sweep_expired(conn, moment)
    instructions = rows(data, "instructions", 20)
    outcomes = []
    for item in instructions:
        if not isinstance(item, dict):
            raise BusinessError("Each hold instruction must be an object", 400)
        key = code(item, "entry")
        action = item.get("action")
        if action not in ("confirm", "release"):
            raise BusinessError("action must be confirm or release", 400)
        record = entry(conn, key)
        if action == "confirm":
            if key in expired_codes:
                reason = "hold_expired"
            elif record["state"] != "holding":
                reason = "not_on_hold"
            else:
                reason = None
            if reason:
                outcomes.append({"entry": key, "accepted": False, "reason": reason})
                continue
            conn.execute("UPDATE refunded_seats SET status='confirmed' WHERE code=?", (record["seat_code"],))
            conn.execute(
                "UPDATE waitlist_entries SET state='confirmed',updated_at=? WHERE code=?", (moment, key),
            )
            transition(conn, key, "hold-confirmed", record["seat_code"])
            outcomes.append({"entry": key, "accepted": True, "seat": record["seat_code"]})
        else:
            if record["state"] != "holding":
                outcomes.append({"entry": key, "accepted": False, "reason": "not_on_hold"})
                continue
            freed = record["seat_code"]
            conn.execute("UPDATE refunded_seats SET status='available' WHERE code=?", (freed,))
            conn.execute(
                "UPDATE waitlist_entries SET state='released',seat_code=NULL,held_until=NULL,updated_at=? WHERE code=?",
                (moment, key),
            )
            transition(conn, key, "hold-released", freed)
            outcomes.append({"entry": key, "accepted": True, "seat": freed})
    return allocate(conn, moment) | {"outcomes": outcomes}


def reclaim_for_permit(conn, permit_key, moment):
    """Withdraw unconfirmed holds on every showing that lost its screening permission."""
    affected = conn.execute(
        """
        SELECT DISTINCT v.showing AS code FROM showing_revisions v
        JOIN event_showings s ON s.code=v.showing AND s.active=v.version WHERE v.permit=?
        """, (permit_key,),
    ).fetchall()
    reclaimed = 0
    for row in affected:
        for record in conn.execute(
            "SELECT * FROM waitlist_entries WHERE showing=? AND state='holding'", (row["code"],),
        ):
            conn.execute("UPDATE refunded_seats SET status='quarantined' WHERE code=?", (record["seat_code"],))
            # The audience returns to the waitlist; only still-screenable seats can reach them again.
            conn.execute(
                """
                UPDATE waitlist_entries SET state='waiting',seat_code=NULL,held_until=NULL,updated_at=?
                WHERE code=?
                """, (moment, record["code"]),
            )
            transition(conn, record["code"], "hold-reclaimed", permit_key)
            reclaimed += 1
    if reclaimed:
        allocate(conn, moment)
    return reclaimed


def board(conn, data_or_moment):
    moment = integer(data_or_moment, "as_of") if isinstance(data_or_moment, dict) else data_or_moment
    sweep_expired(conn, moment)
    result = []
    for record in conn.execute("SELECT * FROM waitlist_entries ORDER BY joined_at,code"):
        result.append({
            "entry": record["code"], "audience": record["audience"], "showing": record["showing"],
            "preferred_rank": record["preferred_rank"], "state": record["state"],
            "seat": record["seat_code"], "held_until": record["held_until"],
        })
    return {"as_of": moment, "entries": result}


def seat_inventory(conn, data):
    moment = integer(data, "as_of")
    items = []
    for record in conn.execute("SELECT * FROM refunded_seats ORDER BY refunded_at,code"):
        items.append({
            "seat": record["code"], "showing": record["showing"], "status": record["status"],
            "screenable": screenable(conn, record["showing"], moment),
        })
    summary = {}
    for item in items:
        summary[item["status"]] = summary.get(item["status"], 0) + 1
    return {"as_of": moment, "seats": items, "summary": summary}

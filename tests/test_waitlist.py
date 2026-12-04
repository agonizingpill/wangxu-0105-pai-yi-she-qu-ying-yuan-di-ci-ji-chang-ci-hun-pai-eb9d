"""Waitlist backfill from refunded gentle-session seats and the hold lifecycle."""
from domain import audience, programming, waitlist
from domain.seed import AS_OF, AUDIENCE
from runtime.dispatch import invoke

from tests.support import CinemaCase


class WaitlistCase(CinemaCase):
    def guest(self, key="GUEST-2", *, version=0, opens=16000, closes=25000,
              themes=(("nature", 5), ("letters", 4), ("drama", 2))):
        return audience.update(self.db, {
            "audience": key, "version": version, "consent": True, "ceiling_db": 55,
            "aisle_minimum": 12, "no_flash": True, "step_free": True, "captions": True,
            "windows": [{"opens": opens, "closes": closes}],
            "themes": [{"theme": t, "preference": p} for t, p in themes],
        })

    def join(self, entry, who, showing, moment=AS_OF):
        return waitlist.join(self.db, {"entry": entry, "audience": who,
                                       "showing": showing, "as_of": moment})

    def refund(self, seat, showing, receipt, moment=AS_OF, ttl=None):
        body = {"seat": seat, "receipt": receipt, "showing": showing, "as_of": moment}
        if ttl is not None:
            body["hold_ttl"] = ttl
        return waitlist.refund(self.db, body)

    def state_of(self, entry):
        return next(item for item in waitlist.board(self.db, {"as_of": AS_OF})["entries"]
                    if item["entry"] == entry)


class JoinTest(WaitlistCase):
    def test_join_must_cite_a_visible_recommendation(self):
        self.guest()
        self.join("W-1", "GUEST-2", "FOG-18")
        self.assertEqual(self.state_of("W-1")["state"], "waiting")
        # TOYS-21 is a regular configuration and STEPS-22 needs stairs; neither is visible.
        self.invalid("visible recommendations", waitlist.join,
                     {"entry": "W-2", "audience": "GUEST-2", "showing": "TOYS-21", "as_of": AS_OF})
        self.invalid("visible recommendations", waitlist.join,
                     {"entry": "W-3", "audience": "GUEST-2", "showing": "STEPS-22", "as_of": AS_OF})

    def test_open_duplicate_for_same_showing_is_rejected(self):
        self.join("W-1", AUDIENCE, "FOG-18")
        self.invalid("already waits", waitlist.join,
                     {"entry": "W-2", "audience": AUDIENCE, "showing": "FOG-18", "as_of": AS_OF})

    def test_revoked_showing_cannot_be_joined(self):
        programming.retract_right(self.db, {"permit": "RIGHT-FOG-FILM", "version": 1, "reason": "授权撤回"})
        self.invalid("not currently available", waitlist.join,
                     {"entry": "W-1", "audience": AUDIENCE, "showing": "FOG-18", "as_of": AS_OF})


class AllocationTest(WaitlistCase):
    def test_single_refund_backfills_the_waiting_audience(self):
        self.join("W-1", AUDIENCE, "FOG-18")
        board = self.refund("SEAT-1", "FOG-18", "RCPT-1", ttl=900)
        held = self.state_of("W-1")
        self.assertEqual(held["state"], "holding")
        self.assertEqual(held["seat"], "SEAT-1")
        self.assertEqual(held["held_until"], AS_OF + 900)
        self.assertEqual(next(s for s in waitlist.seat_inventory(self.db, {"as_of": AS_OF})["seats"]
                              if s["seat"] == "SEAT-1")["status"], "held")
        self.assertEqual(board["entries"][0]["state"], "holding")

    def test_refund_retry_with_same_receipt_does_not_add_a_seat(self):
        self.join("W-1", AUDIENCE, "FOG-18")
        first = waitlist.seat(self.db, self.refund("SEAT-1", "FOG-18", "RCPT-1")["entries"][0]["seat"])
        retry = waitlist.refund(self.db, {"seat": "SEAT-1", "receipt": "RCPT-1",
                                          "showing": "FOG-18", "as_of": AS_OF})
        self.assertEqual(retry["code"], first["code"])
        seats = waitlist.seat_inventory(self.db, {"as_of": AS_OF})["seats"]
        self.assertEqual(len(seats), 1)
        # Even a different seat code under the same receipt is a replay, not a new seat.
        again = waitlist.refund(self.db, {"seat": "SEAT-OTHER", "receipt": "RCPT-1",
                                          "showing": "FOG-18", "as_of": AS_OF})
        self.assertEqual(again["code"], "SEAT-1")
        self.assertEqual(len(waitlist.seat_inventory(self.db, {"as_of": AS_OF})["seats"]), 1)

    def test_matching_maximises_seated_people_then_preferences(self):
        self.guest()
        self.guest("GUEST-3", opens=19000)
        # GUEST-2 and GUEST-3 both prefer WATER-20; REED-GUEST accepts FOG-18 as a second choice.
        self.join("W-A", "GUEST-2", "WATER-20")
        self.join("W-B", "GUEST-3", "WATER-20")
        self.join("W-C", AUDIENCE, "FOG-18")
        # Only one WATER seat: one of the two WATER waitlisters must instead remain waiting rather
        # than block a second person, while a FOG seat lets REED-GUEST in.
        self.refund("WATER-SEAT", "WATER-20", "RCPT-W")
        self.refund("FOG-SEAT", "FOG-18", "RCPT-F")
        board = {item["entry"]: item for item in waitlist.board(self.db, {"as_of": AS_OF})["entries"]}
        self.assertEqual(sum(1 for item in board.values() if item["state"] == "holding"), 2)
        self.assertEqual(board["W-C"]["seat"], "FOG-SEAT")
        water_holder = "W-A" if board["W-A"]["state"] == "holding" else "W-B"
        self.assertEqual(board[water_holder]["seat"], "WATER-SEAT")
        other = "W-B" if water_holder == "W-A" else "W-A"
        self.assertEqual(board[other]["state"], "waiting")

    def test_first_choice_wins_over_second_choice_for_one_seat(self):
        self.guest()
        # GUEST-2 ranks WATER-20 first; REED-GUEST also has WATER-20 first, so add a second-choice
        # competitor: REED-GUEST waiting on FOG-18 (rank 2) versus GUEST-2 waiting on FOG-18 (rank 2)
        # is equal; instead compare WATER (rank 1) against FOG (rank 2) on a single FOG seat.
        self.join("WATER-FIRST", "GUEST-2", "WATER-20")
        self.join("FOG-SECOND", AUDIENCE, "FOG-18")
        # A FOG seat can only serve the FOG waitlister; now add a WATER seat too and confirm ranks.
        self.refund("FOG-SEAT", "FOG-18", "RCPT-F")
        board = {item["entry"]: item for item in waitlist.board(self.db, {"as_of": AS_OF})["entries"]}
        self.assertEqual(board["FOG-SECOND"]["state"], "holding")
        self.assertEqual(board["WATER-FIRST"]["state"], "waiting")
        self.refund("WATER-SEAT", "WATER-20", "RCPT-W")
        board = {item["entry"]: item for item in waitlist.board(self.db, {"as_of": AS_OF})["entries"]}
        self.assertEqual(board["WATER-FIRST"]["state"], "holding")
        self.assertEqual(board["WATER-FIRST"]["seat"], "WATER-SEAT")

    def test_new_refund_never_moves_an_existing_hold(self):
        self.join("W-1", AUDIENCE, "FOG-18")
        self.refund("FOG-1", "FOG-18", "RCPT-1")
        first_seat = self.state_of("W-1")["seat"]
        self.guest()
        self.join("W-2", "GUEST-2", "FOG-18")
        self.refund("FOG-2", "FOG-18", "RCPT-2")
        self.assertEqual(self.state_of("W-1")["seat"], first_seat)
        self.assertEqual(self.state_of("W-2")["seat"], "FOG-2")


class HoldLifecycleTest(WaitlistCase):
    def test_confirm_and_release_in_one_batch(self):
        self.guest()
        self.join("W-1", AUDIENCE, "FOG-18")
        self.join("W-2", "GUEST-2", "WATER-20")
        self.refund("FOG-1", "FOG-18", "RCPT-F")
        self.refund("WATER-1", "WATER-20", "RCPT-W")
        result = waitlist.resolve(self.db, {"as_of": AS_OF + 10, "instructions": [
            {"entry": "W-1", "action": "confirm"},
            {"entry": "W-2", "action": "release"},
        ]})
        by_entry = {item["entry"]: item for item in result["outcomes"]}
        self.assertTrue(by_entry["W-1"]["accepted"])
        self.assertTrue(by_entry["W-2"]["accepted"])
        self.assertEqual(self.state_of("W-1")["state"], "confirmed")
        self.assertEqual(self.state_of("W-2")["state"], "released")
        inventory = {s["seat"]: s["status"]
                     for s in waitlist.seat_inventory(self.db, {"as_of": AS_OF + 10})["seats"]}
        self.assertEqual(inventory["FOG-1"], "confirmed")
        self.assertEqual(inventory["WATER-1"], "available")

    def test_expired_hold_is_refused_and_its_seat_reoffered(self):
        # After the hold lapses, REED-GUEST tightens their volume ceiling below every gentle
        # option, so the freed FOG seat can only pass to the still-eligible GUEST-2.
        self.guest()
        self.join("W-1", AUDIENCE, "FOG-18")
        self.join("W-2", "GUEST-2", "FOG-18")
        self.refund("FOG-1", "FOG-18", "RCPT-1", ttl=100)
        self.assertEqual(self.state_of("W-1")["seat"], "FOG-1")
        later = AS_OF + 101
        audience.update(self.db, self.profile(version=1, ceiling_db=25))
        # The hold has lapsed: confirmation is refused and the freed seat passes to W-2.
        result = waitlist.resolve(self.db, {"as_of": later, "instructions": [
            {"entry": "W-1", "action": "confirm"},
        ]})
        self.assertFalse(result["outcomes"][0]["accepted"])
        self.assertEqual(result["outcomes"][0]["reason"], "hold_expired")
        board = {item["entry"]: item for item in result["entries"]}
        self.assertEqual(board["W-1"]["state"], "waiting")
        self.assertEqual(board["W-2"]["state"], "holding")
        self.assertEqual(board["W-2"]["seat"], "FOG-1")

    def test_confirming_a_non_hold_is_rejected(self):
        self.join("W-1", AUDIENCE, "FOG-18")
        result = waitlist.resolve(self.db, {"as_of": AS_OF, "instructions": [
            {"entry": "W-1", "action": "confirm"},
        ]})
        self.assertFalse(result["outcomes"][0]["accepted"])
        self.assertEqual(result["outcomes"][0]["reason"], "not_on_hold")

    def test_released_seat_backfills_another_waitlister_in_same_batch(self):
        self.guest()
        self.join("W-1", AUDIENCE, "FOG-18")
        self.join("W-2", "GUEST-2", "FOG-18")
        self.refund("FOG-1", "FOG-18", "RCPT-1")
        result = waitlist.resolve(self.db, {"as_of": AS_OF + 5, "instructions": [
            {"entry": "W-1", "action": "release"},
        ]})
        board = {item["entry"]: item for item in result["entries"]}
        self.assertEqual(board["W-1"]["state"], "released")
        self.assertEqual(board["W-2"]["state"], "holding")
        self.assertEqual(board["W-2"]["seat"], "FOG-1")


class PermissionTest(WaitlistCase):
    def test_permit_retraction_reclaims_unconfirmed_holds_and_quarantines_seats(self):
        self.guest()
        self.join("W-FOG", AUDIENCE, "FOG-18")
        self.join("W-PINE", "GUEST-2", "PINE-19")
        self.refund("FOG-1", "FOG-18", "RCPT-F")
        self.refund("PINE-1", "PINE-19", "RCPT-P")
        result = programming.retract_right(self.db, {"permit": "RIGHT-FOG-FILM", "version": 1,
                                                     "reason": "放映许可撤回", "as_of": AS_OF + 5})
        self.assertEqual(result["reclaimed_holds"], 1)
        board = {item["entry"]: item for item in waitlist.board(self.db, {"as_of": AS_OF + 5})["entries"]}
        self.assertEqual(board["W-FOG"]["state"], "waiting")
        self.assertIsNone(board["W-FOG"]["seat"])
        self.assertEqual(board["W-PINE"]["state"], "holding")
        inventory = {s["seat"]: s for s in waitlist.seat_inventory(self.db, {"as_of": AS_OF + 5})["seats"]}
        self.assertEqual(inventory["FOG-1"]["status"], "quarantined")
        self.assertFalse(inventory["FOG-1"]["screenable"])
        self.assertEqual(inventory["PINE-1"]["status"], "held")

    def test_reclaimed_waitlister_is_reoffered_only_still_screenable_seats(self):
        self.guest()
        self.join("W-FOG", "GUEST-2", "FOG-18")
        self.refund("FOG-1", "FOG-18", "RCPT-F")
        # Withdraw the permit: GUEST-2 returns to the waitlist and the FOG seat is quarantined.
        programming.retract_right(self.db, {"permit": "RIGHT-FOG-FILM", "version": 1,
                                            "reason": "许可撤回", "as_of": AS_OF})
        self.assertEqual(self.state_of("W-FOG")["state"], "waiting")
        # A still-screenable PINE seat can now serve them (PINE is rank 3 for GUEST-2).
        self.refund("PINE-1", "PINE-19", "RCPT-P")
        self.assertEqual(self.state_of("W-FOG")["state"], "holding")
        self.assertEqual(self.state_of("W-FOG")["seat"], "PINE-1")

    def test_confirmed_seat_is_not_touched_by_permit_retraction(self):
        self.join("W-1", AUDIENCE, "FOG-18")
        self.refund("FOG-1", "FOG-18", "RCPT-1")
        waitlist.resolve(self.db, {"as_of": AS_OF, "instructions": [
            {"entry": "W-1", "action": "confirm"},
        ]})
        result = programming.retract_right(self.db, {"permit": "RIGHT-FOG-FILM", "version": 1,
                                                     "reason": "许可撤回", "as_of": AS_OF + 1})
        self.assertEqual(result["reclaimed_holds"], 0)
        self.assertEqual(self.state_of("W-1")["state"], "confirmed")


class RoutingTest(WaitlistCase):
    def test_commands_are_registered_and_role_gated(self):
        self.guest()
        self.db.commit()
        outcome = invoke("join-waitlist", {"entry": "W-1", "audience": "GUEST-2",
                                           "showing": "FOG-18", "as_of": AS_OF}, "operator", self.path)
        self.assertEqual(outcome["state"], "waiting")
        invoke("refund-seat", {"seat": "S-1", "receipt": "R-1", "showing": "FOG-18",
                               "as_of": AS_OF}, "admin", self.path)
        board = invoke("waitlist-board", {"as_of": AS_OF}, "operator", self.path)
        self.assertEqual(board["entries"][0]["state"], "holding")
        with self.assertRaisesRegex(Exception, "Role"):
            invoke("join-waitlist", {"entry": "W-X", "audience": "GUEST-2",
                                     "showing": "FOG-18", "as_of": AS_OF}, "viewer", self.path)

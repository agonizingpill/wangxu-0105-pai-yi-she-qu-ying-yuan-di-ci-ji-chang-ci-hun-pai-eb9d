"""Pure lexicographic matching checks independent of the SQLite store."""
from unittest import TestCase

from domain.waitlist_matching import match


class MatchingTest(TestCase):
    def seat_map(self, result):
        return {entry["row"]["code"]: (seat, rank) for entry, seat, rank in result}

    def test_every_waitlister_gets_at_most_one_seat(self):
        waiting = [
            {"row": {"code": "A"}, "ranks": {"X": 1, "Y": 2}},
            {"row": {"code": "B"}, "ranks": {"X": 1}},
        ]
        pool = {"X": ["X1"], "Y": ["Y1"]}
        result = match(waiting, pool)
        audiences = [entry["row"]["code"] for entry, _, _ in result]
        self.assertEqual(len(audiences), len(set(audiences)))
        seats = [seat for _, seat, _ in result]
        self.assertEqual(len(seats), len(set(seats)))

    def test_seats_as_many_people_as_possible_even_when_first_choices_clash(self):
        waiting = [
            {"row": {"code": "A"}, "ranks": {"X": 1, "Y": 2}},
            {"row": {"code": "B"}, "ranks": {"X": 1}},
        ]
        # One X seat contested by both; A can fall back to Y so two people get seated.
        result = match(waiting, {"X": ["X1"], "Y": ["Y1"]})
        placed = self.seat_map(result)
        self.assertEqual(len(placed), 2)
        self.assertEqual(placed["B"], ("X1", 1))
        self.assertEqual(placed["A"], ("Y1", 2))

    def test_first_choice_count_beats_a_solution_with_more_second_choices(self):
        waiting = [
            {"row": {"code": "A"}, "ranks": {"X": 1, "Y": 2}},
            {"row": {"code": "B"}, "ranks": {"X": 1, "Y": 1}},
        ]
        result = match(waiting, {"X": ["X1"], "Y": ["Y1"]})
        placed = self.seat_map(result)
        first_choices = sum(1 for _, rank in placed.values() if rank == 1)
        self.assertEqual(first_choices, 2)

    def test_ties_resolve_by_join_order_then_seat_order(self):
        waiting = [
            {"row": {"code": "EARLY"}, "ranks": {"X": 1}},
            {"row": {"code": "LATE"}, "ranks": {"X": 1}},
        ]
        result = match(waiting, {"X": ["X1"]})
        self.assertEqual(result[0][0]["row"]["code"], "EARLY")
        self.assertEqual(result[0][1], "X1")

    def test_no_visible_option_means_no_assignment(self):
        waiting = [{"row": {"code": "A"}, "ranks": {}}]
        self.assertEqual(match(waiting, {"X": ["X1"]}), [])

"""Fill refunded low-stimulation seats from a waitlist without disturbing issued holds.

Each waitlisted audience member can receive at most one seat, chosen only from the
showings they can currently see in their own recommendation snapshot. Matching first
maximises the number of seated people, then the number of first (then second, ...)
preferences. Retried refunds never create extra seats, new refunds never move holds
already granted, expired holds are refused at confirmation and seats freed by refusal,
expiry or recovery re-enter the pool for other waitlisters.
"""
from collections import deque

from runtime.errors import BusinessError

from domain import curation, programming
from domain.input import code, integer, rows, transition

DEFAULT_HOLD_TTL = 900
RANK_LIMIT = 15
# A rank level outweighs every deterministic tie-break below it so the lexicographic
# objective (counts of first, second, ... preferences) is always honoured first.
TIE_WEIGHT = 1000000


class MinCostFlow:
    """Small integer min-cost max-flow over a source -> audience -> seat -> sink graph."""

    def __init__(self, node_count):
        self.graph = [[] for _ in range(node_count)]

    def add_edge(self, source, target, capacity, cost):
        forward = [target, capacity, cost, len(self.graph[target])]
        backward = [source, 0, -cost, len(self.graph[source])]
        self.graph[source].append(forward)
        self.graph[target].append(backward)

    def push(self, source, sink):
        total_flow = 0
        total_cost = 0
        size = len(self.graph)
        while True:
            distance = [None] * size
            previous = [None] * size
            distance[source] = 0
            queue = deque([source])
            in_queue = {source}
            while queue:  # shortest augmenting path (SPFA handles residual negatives)
                node = queue.popleft()
                in_queue.discard(node)
                for edge_index, edge in enumerate(self.graph[node]):
                    target, capacity, edge_cost, _ = edge
                    if capacity > 0 and (distance[target] is None
                                         or distance[node] + edge_cost < distance[target]):
                        distance[target] = distance[node] + edge_cost
                        previous[target] = (node, edge_index)
                        if target not in in_queue:
                            queue.append(target)
                            in_queue.add(target)
            if previous[sink] is None:
                return total_flow, total_cost
            node = sink
            while node != source:
                parent, edge_index = previous[node]
                edge = self.graph[parent][edge_index]
                edge[1] -= 1
                self.graph[node][edge[3]][1] += 1
                total_cost += edge[2]
                node = parent
            total_flow += 1

    def assignments(self, audience_nodes, seat_nodes):
        """Return {audience_index: seat_index} for every saturated audience edge."""
        result = {}
        for audience_index, node in enumerate(audience_nodes):
            for edge in self.graph[node]:
                target, capacity, _, _ = edge
                if target in seat_nodes and capacity == 0:
                    result[audience_index] = seat_nodes.index(target)
        return result


def match(waiting, pool):
    """Lexicographically match waiting entries to available seats.

    ``waiting`` is an ordered list (join order) of dicts with ``ranks`` mapping a
    showing to its current preference rank. ``pool`` maps a showing to the ordered
    seat codes still available. Returns a list of ``(entry, seat_code, rank)``.
    """
    entries = [entry for entry in waiting if entry["ranks"]]
    seats = [(showing, seat) for showing in pool for seat in pool[showing]]
    if not entries or not seats:
        return []
    audience_nodes = list(range(1, len(entries) + 1))
    seat_nodes = [len(entries) + 1 + index for index in range(len(seats))]
    source, sink = 0, len(entries) + len(seats) + 1
    network = MinCostFlow(sink + 1)
    for node in audience_nodes:
        network.add_edge(source, node, 1, 0)
    for index, node in enumerate(seat_nodes):
        network.add_edge(node, sink, 1, 0)
    for audience_index, entry in enumerate(entries):
        for seat_index, (showing, _) in enumerate(seats):
            rank = entry["ranks"].get(showing)
            if rank is None:
                continue
            # Higher rank first, then earliest waitlister, then the earliest seat.
            cost = rank * TIE_WEIGHT + audience_index * len(seats) + seat_index
            network.add_edge(audience_nodes[audience_index], seat_nodes[seat_index], 1, cost)
    network.push(source, sink)
    chosen = network.assignments(audience_nodes, seat_nodes)
    return [(entries[index], seats[seat_index][1], entries[index]["ranks"][seats[seat_index][0]])
            for index, seat_index in sorted(chosen.items())]

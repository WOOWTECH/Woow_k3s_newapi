"""Exercise the real HTTP handler, SQLite admission, provider transport and meter offline."""

import json
import sys
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_token_plan_admission as fixture
import test_token_plan_gateway as edge
import test_token_plan_http as upstream
import test_token_plan_meter as counter
import token_plan_http as transport
from token_plan_admission import Admission
from token_plan_meter import KeyScope, OpenRouterMeter, PostedDebit


def encoded(data):
    # JSON numbers in these fixtures have fewer than 10 significant digits.
    return upstream.response(upstream.wire(json.dumps(data, default=float).encode()))


class PrivateBridgeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket", side_effect=AssertionError("offline")))
        self.enterContext(
            patch("socket.getaddrinfo", side_effect=AssertionError("offline"))
        )
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Admission(Path(folder) / "test.db", clock=lambda: fixture.NOW)
        self.limit = counter.LIMIT_NANO
        self.binding = self.db.register(
            edge.BINDING, daily_nano=self.limit, lifetime_nano=self.limit
        )
        self.conn = self.enterContext(
            patch.object(transport, "_Connection")
        ).return_value
        self.client = transport.OpenRouter("offline-provider-simulation")
        self.enterContext(
            patch.object(self.client, "matches_key_label", return_value=True)
        )
        self.authority = Mock(spec=["scope", "debit"])
        self.authority.scope.return_value = KeyScope(
            self.binding, counter.WINDOW, self.limit, True, True, True
        )
        self.handler = edge.make_handler(
            ledger=self.db,
            client=self.client,
            binding=edge.BINDING,
            channel_token=edge.TOKEN,
            endpoint_ids={**edge.ENDPOINTS, edge.MODEL: fixture.ENDPOINT},
            trusted_peer=lambda addr: addr == edge.TRUSTED_PEER,
            meter_factory=lambda: OpenRouterMeter(
                self.client,
                self.authority,
                binding_sha256=self.binding,
                key_label=counter.LABEL,
                hard_limit_nano=self.limit,
                sleep=lambda _: None,
            ),
        )
        self.edge = edge.GatewayTests()
        self.edge.setUp()

    def dispatch(self, *, streamed=False, missing=False, difference=0):
        sample = fixture.provider(streamed=streamed)
        gen = sample.generation.return_value
        key_snapshot = counter.snapshot(fixture.COST + difference)
        self.conn.getresponse.side_effect = [
            encoded({"data": counter.snapshot()}),
            encoded({"data": sample.endpoint_data.return_value}),
            encoded(sample.chat.return_value),
            encoded({"data": gen}),
            *(encoded({"data": key_snapshot}) for _ in range(4)),
        ]
        self.authority.debit.return_value = (
            None
            if missing
            else PostedDebit(
                self.binding,
                counter.WINDOW,
                sha256(gen["id"].encode()).hexdigest(),
                counter.DEBIT,
                fixture.COST,
                False,
            )
        )
        status, body = self.edge.exchange(handler=self.handler, body=fixture.BODY)
        row = self.db.lookup(edge.REQUEST_ID)
        self.assertIsNotNone(row)
        paths = [c.args for c in self.conn.request.call_args_list]
        self.assertEqual(
            [p for p in paths if p[0] == "POST"], [("POST", "/api/v1/chat/completions")]
        )
        self.assertNotIn(fixture.PROMPT, repr(row))
        self.assertNotIn(fixture.ANSWER, repr(row))
        if streamed or missing or difference:
            self.assertEqual(status, 400)
            self.assertNotIn(fixture.ANSWER, repr(body))
            self.assertIsNone(row["charged_nano"])
            self.assertEqual(row["held_nano"], fixture.HOLD)
            self.assertEqual(row["state"], "review_held" if streamed else "unknown")
        else:
            self.assertEqual(row["state"], "settled")
            self.assertEqual(row["charged_nano"], fixture.COST)
            self.assertEqual(status, 200)
            self.assertEqual(body["choices"][0]["message"]["content"], fixture.ANSWER)
            self.assertNotIn("cost", body["usage"])
        self.assertEqual(
            self.edge.exchange(handler=self.handler, body=fixture.BODY)[0], 400
        )
        self.assertEqual(paths, [c.args for c in self.conn.request.call_args_list])
        self.assertEqual(row, self.db.lookup(edge.REQUEST_ID))

    def test_matching_key_and_independent_debit(self):
        self.dispatch()

    def test_missing_debit_never_replays(self):
        self.dispatch(missing=True)

    def test_key_and_bill_disagree_by_one_nanodollar(self):
        self.dispatch(difference=1)

    def test_unexplained_stream_flag_prevents_delivery(self):
        self.dispatch(streamed=True)
        self.authority.debit.assert_not_called()

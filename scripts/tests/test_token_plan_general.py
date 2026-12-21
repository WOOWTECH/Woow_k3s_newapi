"""Offline tests for the general Token Plan profile on the settled Pro/Max ledger."""

import fcntl
import io
import json
import random
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import token_plan_direct_budget as ledger
import token_plan_direct_client as client
import token_plan_direct_deploy as deploy
import token_plan_direct_service as service
from token_plan_direct_audit import DirectAuditError, ResponseEvidence, SpendEntry
from token_plan_direct_contract import AdapterError, prepare_request
from token_plan_direct_price import OPUS, SONNET

IP = "10.43.0.18"
KEY = "sk-synthetic-general-members-1219"
NOW = datetime.now(timezone.utc)
CLOSE = int(NOW.timestamp()) + 60 * 86400
TIERS, GENERAL = 50_000_000_000, 100_000_000_000
CONFIG = dict(
    ip=IP,
    sources="10.42.0.0/16",
    ingress_policy="c" * 64,
    close=CLOSE,
    profile="tier-general",
)
ROLLBACK = dict(
    CONFIG, profile="tier-general-rollback", close=int(NOW.timestamp()) + 86400
)
GENERAL_INFO = dict(
    key_alias=client.PILOT_ALIAS,
    models=[OPUS, SONNET],
    rpm_limit=120,
    tpm_limit=983040,
    blocked=False,
    max_budget=100,
    spend="0.000168",
    expires=(NOW + timedelta(days=92)).isoformat(),
)
TIER_INFO = dict(
    GENERAL_INFO,
    rpm_limit=6,
    tpm_limit=16384,
    max_budget=50,
    expires=(NOW + timedelta(days=34)).isoformat(),
)


def _costs(seed=1219, count=300):
    rng = random.Random(seed)
    return [
        rng.randint(1, 7000) * 4000 + rng.randint(0, 1024) * 20000
        for _ in range(count)
    ]


def _batched(costs, sizes):
    """LiteLLM 1.104: sum a batch of increments, then add the batch to the key."""
    total, index, posted = 0.0, 0, []
    for size in sizes:
        batch = 0.0
        for amount in costs[index : index + size]:
            batch += amount / 1_000_000_000
        total += batch
        index += size
        posted.append((index, total))
    return posted


def _evidence(n, cost=168000, model=OPUS):
    return ResponseEvidence(
        request_id_sha256=f"{n:064x}",
        model=model,
        provider="anthropic",
        deployment_id_sha256="d" * 64,
        input_tokens=27,
        output_tokens=3,
        cost_nano=cost,
        non_billed=cost == 0,
        full_json=True,
        stream=False,
        retries=0,
        fallbacks=0,
        cache_hit=False,
    )


def _spend(evidence):
    return SpendEntry(
        request_id_sha256=evidence.request_id_sha256,
        model=evidence.model,
        provider=evidence.provider,
        deployment_id_sha256=evidence.deployment_id_sha256,
        input_tokens=evidence.input_tokens,
        output_tokens=evidence.output_tokens,
        cost_nano=evidence.cost_nano,
    )


class BatchedCounter(unittest.TestCase):
    def setUp(self):
        self.costs = _costs()
        rng = random.Random(7)
        sizes, left = [], len(self.costs)
        while left:
            sizes.append(min(left, rng.randint(1, 5)))
            left -= sizes[-1]
        self.posted = _batched(self.costs, sizes)
        self.total = sum(self.costs)
        self.full = repr(self.posted[-1][1])

    def strict(self, value, costs=None):
        costs = self.costs if costs is None else costs
        return client.aggregate_nano(
            value, lambda: list(costs), limit=GENERAL, tolerant=False
        )

    def tolerant(self, value, costs=None):
        costs = self.costs if costs is None else costs
        return client.aggregate_nano(
            value, lambda: list(costs), limit=GENERAL, tolerant=True
        )

    def test_vector_reproduces_the_batched_order_freeze(self):
        frozen = []
        for index, value in self.posted:
            try:
                self.strict(repr(value), self.costs[:index])
            except AdapterError as exc:
                self.assertEqual(str(exc), "live_amount")
                frozen.append(index)
        # Before this profile, a strict key froze on a large share of batches.
        self.assertGreater(len(frozen), len(self.posted) // 5)
        for index in frozen:
            value = dict(self.posted)[index]
            self.assertEqual(
                self.tolerant(repr(value), self.costs[:index]),
                sum(self.costs[:index]),
            )

    def test_every_batched_posting_matches_its_exact_prefix(self):
        for index, value in self.posted:
            with self.subTest(index=index):
                self.assertEqual(
                    self.tolerant(repr(value)), sum(self.costs[:index])
                )
        self.assertEqual(self.tolerant(self.full), self.total)

    def test_one_extra_cached_token_or_a_missing_cost_is_refused(self):
        smallest = 200
        for value in (
            Decimal(self.full) + Decimal(smallest) / 10**9,
            Decimal(self.full) - Decimal(smallest) / 10**9,
            Decimal(self.full) + Decimal(self.costs[0]) / 10**9,
        ):
            with self.subTest(value=value), self.assertRaises(AdapterError):
                self.tolerant(str(value))

    def test_observed_litellm_counter_freezes_the_pilot_and_matches_here(self):
        # LiteLLM 1.104 on 2026-12-19, two Opus calls posted in one batch:
        # 22+1 tokens billed 0.000108, 90+1 tokens billed 0.00037999999999999997.
        costs = [22 * 4000 + 20000, 90 * 4000 + 20000]
        counter = "0.0004879999999999999"
        with self.assertRaisesRegex(AdapterError, "^live_amount$"):
            self.strict(counter, costs)
        self.assertEqual(self.tolerant(counter, costs), 488000)

    def test_exact_strings_and_sequential_replay_are_unchanged(self):
        self.assertEqual(self.tolerant("0.000168", [168000]), 168000)
        self.assertEqual(self.strict("0.000168", [168000]), 168000)
        sequential = 0.0
        for amount in self.costs[:50]:
            sequential += amount / 1_000_000_000
        self.assertEqual(
            self.strict(repr(sequential), self.costs[:50]), sum(self.costs[:50])
        )

    def test_bound_is_capped_and_the_cap_is_below_half_the_smallest_cost(self):
        self.assertLess(client._MAX_FLOAT_BOUND_NANO * 2, 200)
        self.assertLessEqual(client._float_bound(1_000_000, GENERAL), 30)
        with (
            patch.object(client, "_MAX_FLOAT_BOUND_NANO", 1),
            self.assertRaisesRegex(AdapterError, "^live_amount$"),
        ):
            self.tolerant(self.full)

    def test_spend_above_the_cap_is_refused(self):
        with self.assertRaises(AdapterError):
            client.aggregate_nano(
                "100.0000002", lambda: [GENERAL], limit=GENERAL, tolerant=True
            )
        with self.assertRaises(AdapterError):
            client.aggregate_nano(
                "0.50000000000000001",
                lambda: [GENERAL + 1],
                limit=GENERAL,
                tolerant=True,
            )


class GeneralKey(unittest.TestCase):
    def setUp(self):
        digest = sha256(IP.encode()).hexdigest()
        self.enterContext(patch.object(client, "_SERVICE_IP_DIGEST", digest))
        self.digest = sha256(KEY.encode()).hexdigest()

    def check(self, config, **info):
        c = service.runtime(config, KEY)[0]
        data = {"key": self.digest, "info": dict(GENERAL_INFO, **info)}
        with patch.object(c, "_call", return_value=(data, None)):
            return c.check_key(lambda: [168000])

    def test_profiles_map_to_fixed_caps(self):
        c, day, total = service.runtime(CONFIG, KEY)
        self.assertIs(type(c), client.GeneralClient)
        self.assertEqual((day, total), (GENERAL, GENERAL))
        r, day, total = service.runtime(ROLLBACK, KEY)
        self.assertIs(type(r), client.GeneralRollbackClient)
        self.assertEqual((day, total), (TIERS, TIERS))
        for bad in (
            dict(CONFIG, profile="tier-general-200"),
            dict(CONFIG, cap=GENERAL),
            dict(CONFIG, close=True),
        ):
            with self.subTest(bad=bad), self.assertRaises(AdapterError):
                service.runtime(bad, KEY)

    def test_general_key_needs_headroom_budget_and_coverage(self):
        self.assertEqual(self.check(CONFIG), 168000)
        for change in (
            dict(rpm_limit=6),
            dict(tpm_limit=16384),
            dict(max_budget=50),
            dict(max_budget=150),
            dict(expires=(NOW + timedelta(days=89)).isoformat()),
            dict(expires=(NOW + timedelta(days=121)).isoformat()),
            dict(budget_duration="30d"),
            dict(fallbacks=["other"]),
        ):
            with self.subTest(change=change), self.assertRaises(AdapterError):
                self.check(CONFIG, **change)

    def test_general_key_accepts_a_batched_counter_the_pilot_key_refuses(self):
        costs = _costs()
        frozen = None
        for index, value in _batched(costs, [3] * 100):
            try:
                client.aggregate_nano(repr(value), lambda: costs[:index], limit=GENERAL)
            except AdapterError:
                frozen = index, repr(value)
                break
        self.assertIsNotNone(frozen)
        index, value = frozen
        c = service.runtime(CONFIG, KEY)[0]
        data = {"key": self.digest, "info": dict(GENERAL_INFO, spend=value)}
        with patch.object(c, "_call", return_value=(data, None)):
            self.assertEqual(c.check_key(lambda: costs[:index]), sum(costs[:index]))

    def test_rollback_key_is_the_strict_pilot_key_again(self):
        self.assertEqual(self.check(ROLLBACK, **TIER_INFO), 168000)
        with self.assertRaises(AdapterError):
            self.check(ROLLBACK)
        rollback = service.runtime(ROLLBACK, KEY)[0]
        self.assertFalse(rollback._tolerant)
        self.assertEqual((rollback._rpm, rollback._tpm), (6, 16384))


class LedgerCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(service, "DIRECTORY", self.dir))
        digest = sha256(IP.encode()).hexdigest()
        self.enterContext(patch.object(client, "_SERVICE_IP_DIGEST", digest))
        self.enterContext(patch.object(deploy, "_SERVICE_IP_DIGEST", digest))
        self.path = self.dir / "budget.db"
        self.digest = sha256(KEY.encode()).hexdigest()
        self.clock = [1_800_000_000]
        self.enterContext(patch.object(ledger, "_now", lambda: self.clock[0]))
        self.tier = ledger.Budget.create(self.path, self.digest, TIERS, TIERS)
        self.n = 0

    def settle_tier(self):
        evidence = self.request(self.tier)
        self.tier.reconcile([_spend(evidence)], "0.000168")
        return evidence

    def request(self, budget, cost=168000, model=OPUS):
        self.n += 1
        budget.reserve(f"request-{self.n}", model, 300000)
        evidence = _evidence(self.n, cost, model)
        budget.record(f"request-{self.n}", evidence)
        return evidence

    def change(self, config=CONFIG, **info):
        c = service.runtime(config, KEY)[0]
        base = GENERAL_INFO if config is CONFIG else TIER_INFO
        data = {"key": self.digest, "info": dict(base, **info)}
        with patch.object(c, "_call", return_value=(data, None)):
            return service.rebind_pilot(c)

    def general(self):
        return ledger.GeneralBudget(self.path, self.digest, GENERAL, GENERAL)


class GeneralRebind(LedgerCase):
    def test_settled_pro_max_ledger_moves_to_general_and_back(self):
        self.settle_tier()
        with self.assertRaises(ledger.BudgetError):
            ledger.GeneralBudget(self.path, self.digest, TIERS, TIERS)
        report = self.change()
        self.assertEqual((report["daily_nano"], report["lifetime_nano"]), (GENERAL,) * 2)
        self.assertEqual((report["cost_nano"], report["reconciled"]), (168000, 1))
        budget = self.general()
        with self.assertRaisesRegex(ledger.BudgetError, "duplicate"):
            budget.reserve("request-1", OPUS, 1)
        report = self.change(ROLLBACK)
        self.assertEqual((report["daily_nano"], report["lifetime_nano"]), (TIERS,) * 2)
        self.assertEqual(ledger.Budget(self.path, self.digest, TIERS, TIERS).report(), report)

    def test_unsettled_lite_or_repeated_rebind_is_refused(self):
        with self.assertRaises(ValueError):
            self.change()
        self.request(self.tier)
        with self.assertRaises(ValueError):
            self.change()
        self.assertEqual(self.tier.report()["lifetime_nano"], TIERS)
        self.path.unlink()
        ledger.Budget.create(self.path, self.digest, 15_000_000_000, 15_000_000_000)
        with self.assertRaisesRegex(ledger.BudgetError, "binding"):
            self.change()

    def test_pilot_transitions_cannot_skip_or_add_general_tables(self):
        self.settle_tier()
        with self.assertRaisesRegex(ledger.BudgetError, "transition"):
            self.tier.rebind_settled_pilot(15_000_000_000, 168000, general=True)
        with self.assertRaisesRegex(ledger.BudgetError, "transition"):
            self.tier.rebind_settled_pilot(80_000_000_000, 168000)
        with self.assertRaisesRegex(ledger.BudgetError, "transition"):
            self.tier.rebind_settled_pilot(GENERAL, TIERS + 1)
        self.assertEqual(self.tier.report()["lifetime_nano"], TIERS)

    def test_general_profiles_never_initialize_and_hold_the_writer_lock(self):
        for config in (CONFIG, ROLLBACK):
            with (
                self.subTest(config=config["profile"]),
                patch.object(
                    service.Path, "read_bytes", return_value=json.dumps(config).encode()
                ),
                patch.object(service.Path, "read_text", return_value=KEY),
                self.assertRaisesRegex(AdapterError, "live_profile"),
            ):
                service.run("--initialize")
        self.settle_tier()
        with (self.dir / "writer.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.change()
        self.assertEqual(self.tier.report()["lifetime_nano"], TIERS)

    def test_renderer_reuses_identity_and_only_changes_the_profile(self):
        hashes = deploy._hash
        pins = {
            "mock-ws": "292be2f4ccb98e4d7de2a6cce867e17abe1e61bfde2a1f4db29d099e7270bb40",
            "mock-app": "2dab13f9117b0f23c7bfcc53a11b4673a28d4c036760cc35608d80560f7c5d3f",
        }
        with patch.object(deploy, "_hash", side_effect=lambda s: pins.get(s, hashes(s))):
            args = (IP, "mock-ws", "mock-app")
            tier = deploy.render_tier_pilot(*args, close=CLOSE)
            new = deploy.render_general(*args, close=CLOSE)
            back = deploy.render_general(*args, close=CLOSE, reverse=True)
            for bad in (0, True, "later", None):
                with self.assertRaises(ValueError):
                    deploy.render_general(*args, close=bad)
            with self.assertRaises(ValueError):
                deploy.render_general(*args, close=CLOSE, reverse=1)
        self.assertEqual(new[:4], tier[:4])
        self.assertEqual(new[7], tier[7])
        self.assertEqual(
            json.loads(new[4]["data"]["config.json"]),
            dict(CONFIG, ingress_policy=deploy.ingress_policy_digest(new[0])),
        )
        self.assertEqual(
            json.loads(back[4]["data"]["config.json"]),
            dict(
                CONFIG,
                profile="tier-general-rollback",
                ingress_policy=deploy.ingress_policy_digest(back[0]),
            ),
        )
        self.assertNotEqual(new[4]["metadata"]["name"], tier[4]["metadata"]["name"])
        self.assertEqual(new[5]["metadata"]["name"], "token-plan-direct-pilot-rebind")
        self.assertEqual(new[5]["spec"]["containers"][0]["command"][-1], "--rebind-pilot")
        self.assertEqual(new[6]["spec"]["replicas"], 0)
        self.assertNotIn(KEY, json.dumps(new))


class GeneralLedger(LedgerCase):
    def setUp(self):
        super().setUp()
        self.settle_tier()
        self.change()
        self.budget = self.general()

    def test_failed_hold_is_released_only_after_settling_without_a_debit(self):
        self.budget.reserve("lost", OPUS, 300000)
        self.assertEqual(self.budget.report()["pending"], 1)
        self.assertEqual(self.budget.verified_costs(), [168000])
        with self.assertRaisesRegex(ledger.BudgetError, "pending"):
            self.budget.reserve("next", OPUS, 300000)
        with self.assertRaisesRegex(ledger.BudgetError, "settling"):
            self.budget.void_settled_hold(120, 168000)
        self.clock[0] += 120
        with self.assertRaisesRegex(ledger.BudgetError, "void_posted"):
            self.budget.void_settled_hold(120, 168000 + 200)
        with self.assertRaisesRegex(ledger.BudgetError, "void_posted"):
            self.budget.void_settled_hold(120, 0)
        report = self.budget.void_settled_hold(120, 168000)
        self.assertEqual(
            (report["voided"], report["pending"], report["held_nano"]), (1, 0, 0)
        )
        with self.assertRaisesRegex(ledger.BudgetError, "no_pending"):
            self.budget.void_settled_hold(120, 168000)
        with self.assertRaisesRegex(ledger.BudgetError, "duplicate"):
            self.budget.reserve("request-1", OPUS, 1)
        self.request(self.budget)
        self.assertEqual(self.budget.report()["verified"], 2)
        conn = ledger._connect(self.path)
        try:
            voids = conn.execute("SELECT * FROM general_voids").fetchall()
            holds = conn.execute("SELECT count(*) FROM general_holds").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(len(voids), 1)
        self.assertEqual(voids[0]["request_digest"], sha256(b"lost").hexdigest())
        self.assertEqual(voids[0]["voided_at"] - voids[0]["reserved_at"], 120)
        self.assertEqual(holds, 0)

    def test_tail_reconcile_matches_only_new_rows_against_the_full_counter(self):
        first = [self.request(self.budget) for _ in range(3)]
        tail = self.budget.tail()
        self.assertEqual(
            [row["response_digest"] for row in tail["rows"]],
            [e.request_id_sha256 for e in first],
        )
        through = tail["rows"][-1]["sequence"]
        total = 168000 * 4
        entries = [_spend(e) for e in first]
        with self.assertRaisesRegex(ledger.BudgetError, "counter_lagging"):
            self.budget.reconcile_tail(entries, total - 168000, through, total)
        with self.assertRaisesRegex(ledger.BudgetError, "posted"):
            self.budget.reconcile_tail(entries, total + 200, through, total)
        with self.assertRaisesRegex(ledger.BudgetError, "snapshot"):
            self.budget.reconcile_tail(entries, total, through, total - 1)
        with self.assertRaises(DirectAuditError):
            self.budget.reconcile_tail(entries[:2], total, through, total)
        result = self.budget.reconcile_tail(entries, total, through, total)
        self.assertEqual(
            (result["tail"], result["reconciled"], result["held_nano"]), (3, 4, 0)
        )
        second = self.request(self.budget, cost=0, model=SONNET)
        through = self.budget.tail()["rows"][-1]["sequence"]
        with self.assertRaises(DirectAuditError):
            self.budget.reconcile_tail(
                [_spend(first[0]), _spend(second)], total, through, total
            )
        result = self.budget.reconcile_tail([_spend(second)], total, through, total)
        self.assertEqual((result["tail"], result["reconciled"]), (1, 5))
        empty = self.budget.reconcile_tail([], total, through, total)
        self.assertEqual(empty["tail"], 0)
        with self.assertRaisesRegex(ledger.BudgetError, "snapshot"):
            self.budget.reconcile_tail([_spend(second)], total, through, total)

    def test_traffic_after_the_snapshot_never_blocks_its_reconcile(self):
        first = [self.request(self.budget) for _ in range(2)]
        snap = self.budget.tail()
        through = snap["rows"][-1]["sequence"]
        prefix = snap["report"]["cost_nano"]
        later = self.request(self.budget, cost=200000)
        self.budget.reserve("in-flight", OPUS, 300000)
        entries = [_spend(e) for e in first]
        for posted in (prefix, prefix + 200000):
            with self.subTest(posted=posted):
                result = self.budget.reconcile_tail(entries, posted, through, prefix)
                self.assertEqual(result["pending"], 1)
                self.budget = self.general()
                conn = ledger._connect(self.path)
                try:
                    conn.execute(
                        "UPDATE requests SET reconciled = 0 WHERE sequence > 1"
                    )
                    conn.commit()
                finally:
                    conn.close()
        with self.assertRaisesRegex(ledger.BudgetError, "posted"):
            self.budget.reconcile_tail(entries, prefix + 100000, through, prefix)
        with self.assertRaisesRegex(ledger.BudgetError, "posted"):
            self.budget.reconcile_tail(entries, prefix + 200000 + 1, through, prefix)
        result = self.budget.reconcile_tail(entries, prefix, through, prefix)
        self.assertEqual((result["tail"], result["reconciled"]), (2, 3))
        self.assertEqual(self.budget.tail()["rows"][0]["response_digest"],
                         later.request_id_sha256)
        with self.assertRaisesRegex(ledger.BudgetError, "pending"):
            self.budget.reconcile_tail(
                [_spend(later)], prefix + 200000, through + 2, prefix + 200000
            )

    def test_only_an_old_single_hold_is_ready_to_void(self):
        with self.assertRaisesRegex(ledger.BudgetError, "no_pending"):
            self.budget.settled_hold(120)
        self.budget.reserve("lost", OPUS, 300000)
        with self.assertRaisesRegex(ledger.BudgetError, "settling"):
            self.budget.settled_hold(120)
        self.clock[0] += 120
        self.assertIsNone(self.budget.settled_hold(120))


class GeneralDispatch(LedgerCase):
    def setUp(self):
        super().setUp()
        self.settle_tier()
        self.change()
        self.budget = self.general()
        self.prepared = prepare_request(
            {"model": OPUS, "messages": [{"role": "user", "content": "fixture"}]}
        )
        self.live = Mock(spec=client.GeneralClient)
        self.live.key_digest = self.digest
        self.live.check_key.side_effect = lambda recorded: sum(recorded())
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        self.send = service.general_dispatcher(self.live, self.budget)

    def test_a_failed_call_freezes_until_settled_then_recovers(self):
        # LiteLLM 1.104 posts key increments every 10 s; settle far past that.
        self.assertEqual(service.SETTLE_SECONDS, 120)
        self.live.complete.side_effect = AdapterError("live_transport")
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("lost", self.prepared)
        self.assertEqual(self.budget.report()["pending"], 1)
        self.live.complete.side_effect = None
        self.live.complete.return_value = ({"id": "ok"}, _evidence(90))
        self.clock[0] += service.SETTLE_SECONDS - 1
        checks = self.live.check_key.call_count
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("early", self.prepared)
        self.assertEqual(self.live.complete.call_count, 1)
        self.assertEqual(self.live.check_key.call_count, checks)
        self.clock[0] += 1
        self.assertEqual(self.send("later", self.prepared), {"id": "ok"})
        report = self.budget.report()
        self.assertEqual((report["pending"], report["verified"]), (0, 2))
        self.assertIn("unavailable", self.stderr.getvalue())

    def test_an_unexplained_debit_keeps_the_hold_and_refuses(self):
        self.live.complete.side_effect = AdapterError("live_transport")
        with self.assertRaises(AdapterError):
            self.send("lost", self.prepared)
        self.clock[0] += service.SETTLE_SECONDS
        self.live.check_key.side_effect = lambda recorded: sum(recorded()) + 200
        self.live.complete.side_effect = None
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("later", self.prepared)
        self.assertEqual(self.budget.report()["pending"], 1)
        self.assertEqual(self.live.complete.call_count, 1)

    # The 2026-12-19 07:33 call: 27 prompt and 48 output tokens, all thinking.
    BILLED = {"": "0.001068", "-original": "0.001068", "-input": "0.000108", "-output": "0.00096"}

    def litellm(
        self, content=None, finish="length", reasoning=48, headers=None, model=OPUS,
        response_id=None, **message,
    ):
        """Client.complete over a stub LiteLLM whose key counter it debits."""
        headers = headers or self.BILLED
        raw = {
            "id": "chatcmpl-billed",
            "object": "chat.completion",
            "created": 1,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": finish,
                    "message": {
                        "role": "assistant",
                        "content": content,
                        "reasoning_content": "private-marker",
                        **message,
                    },
                }
            ],
            "usage": {
                "prompt_tokens": 27,
                "completion_tokens": 48,
                "total_tokens": 75,
                "completion_tokens_details": {
                    "reasoning_tokens": reasoning,
                    "text_tokens": 48 - reasoning,
                },
            },
        }

        def call(body, model):
            # LiteLLM debits the key for every successful call, before any check.
            self.counter += int(Decimal(headers[""]) * 1_000_000_000)
            self.calls = getattr(self, "calls", 0) + 1
            reply_id = response_id or f"chatcmpl-billed-{self.calls}"
            return dict(deepcopy(raw), id=reply_id), ("d" * 64, headers)

        return lambda prepared: client.Client.complete(SimpleNamespace(_call=call), prepared)

    def served(self, n):
        def complete(prepared):
            self.counter += 168000
            return {"id": f"ok-{n}"}, _evidence(n)

        return complete

    def counted(self):
        # The key counter is LiteLLM's own total, independent of the ledger.
        self.counter = sum(self.budget.ordered_costs())
        self.live.check_key.side_effect = lambda recorded: self.counter
        return prepare_request(
            {
                "model": OPUS,
                "max_tokens": 48,
                "messages": [{"role": "user", "content": "fixture " * 8}],
            }
        )

    def test_a_cut_off_all_thinking_reply_is_recorded_and_serving_continues(self):
        prepared = self.counted()
        self.live.complete.side_effect = self.litellm()
        before = self.budget.report()
        reply = self.send("cut", prepared)
        self.assertEqual(
            reply["choices"],
            [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": ""},
                    "finish_reason": "length",
                }
            ],
        )
        self.assertNotIn("private-marker", json.dumps(reply))
        report = self.budget.report()
        self.assertEqual(report["pending"], 0)
        self.assertEqual(report["verified"], before["verified"] + 1)
        self.assertEqual(report["cost_nano"], before["cost_nano"] + 1_068_000)
        self.assertEqual(report["cost_nano"], self.counter)
        # The next member is served at once: no settle wait, no frozen hold.
        self.live.complete.side_effect = self.served(93)
        self.assertEqual(self.send("next", self.prepared), {"id": "ok-93"})
        self.assertEqual(self.budget.report()["pending"], 0)
        self.assertEqual(self.stderr.getvalue(), "")

    def test_a_billed_reply_refused_for_its_text_is_recorded_and_serving_continues(self):
        prepared = self.counted()
        cases = (
            ("response_text", dict(content="", finish="stop", reasoning=47)),
            ("response_text", dict(content=None, finish="content_filter", reasoning=0)),
            # LiteLLM caps an estimated reasoning count at the output count.
            ("usage", dict(content="答覆", finish="stop", reasoning=48)),
            ("response_message", dict(content="答覆", reasoning=47, tool_calls=[{"id": "x"}])),
        )
        for n, (code, shape) in enumerate(cases, 100):
            with self.subTest(code=code, shape=shape):
                before = self.budget.report()
                self.live.complete.side_effect = self.litellm(**shape)
                self.stderr.truncate(0)
                self.stderr.seek(0)
                with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
                    self.send(f"refused-{n}", prepared)
                self.assertEqual(self.stderr.getvalue(), code + "\n")
                report = self.budget.report()
                self.assertEqual(report["pending"], 0)
                self.assertEqual(report["verified"], before["verified"] + 1)
                self.assertEqual(report["cost_nano"], before["cost_nano"] + 1_068_000)
                self.assertEqual(report["cost_nano"], self.counter)
                self.live.complete.side_effect = self.served(n)
                self.assertEqual(self.send(f"next-{n}", self.prepared), {"id": f"ok-{n}"})

    def test_a_debit_the_bridge_cannot_verify_still_freezes_serving(self):
        # Known limit: when billing itself does not verify (here LiteLLM's total
        # disagrees with its own parts), the hold stays until a person looks.
        prepared = self.counted()
        self.live.complete.side_effect = self.litellm(
            content="", finish="stop", headers=dict(self.BILLED, **{"": "0.002"})
        )
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("unverified", prepared)
        self.assertIn("direct_charge", self.stderr.getvalue())
        self.assertEqual(self.budget.report()["pending"], 1)
        self.clock[0] += service.SETTLE_SECONDS
        self.live.complete.side_effect = self.served(94)
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("later", self.prepared)
        # The settle gate passed; the counter check is what refused.
        self.live.check_key.assert_called_with(self.budget.verified_costs)
        self.assertEqual(self.budget.report()["pending"], 1)
        self.assertEqual(self.live.complete.call_count, 1)

    def test_a_refused_reply_whose_billing_cannot_be_verified_keeps_its_hold(self):
        # The body names another model, so the debit cannot be tied to this
        # request: the reply is refused, nothing is recorded, and serving
        # freezes until a person looks, even after the settle time.
        prepared = self.counted()
        self.live.complete.side_effect = self.litellm(
            content="答覆", finish="stop", reasoning=0, model=SONNET
        )
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("other-model", prepared)
        self.assertEqual(self.stderr.getvalue(), "response_identity\n")
        report = self.budget.report()
        self.assertEqual(report["pending"], 1)
        self.assertEqual(self.counter, report["cost_nano"] + 1_068_000)
        self.clock[0] += service.SETTLE_SECONDS
        self.live.complete.side_effect = self.served(95)
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("later", self.prepared)
        self.live.check_key.assert_called_with(self.budget.verified_costs)
        self.assertEqual(self.budget.report()["pending"], 1)
        self.assertEqual(self.live.complete.call_count, 1)

    def test_a_replayed_response_id_is_never_recorded_twice(self):
        # A second reply under an id the ledger already holds is not recorded;
        # its debit stays unexplained, so serving freezes.
        prepared = self.counted()
        self.live.complete.side_effect = self.litellm(
            content="答覆", finish="stop", reasoning=0, response_id="chatcmpl-replayed"
        )
        self.assertEqual(self.send("first", prepared)["choices"][0]["message"]["content"], "答覆")
        self.assertEqual(self.budget.report()["cost_nano"], self.counter)
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("second", prepared)
        self.assertEqual(self.stderr.getvalue(), "unavailable\n")
        report = self.budget.report()
        self.assertEqual(report["pending"], 1)
        self.assertEqual(self.counter, report["cost_nano"] + 1_068_000)
        self.clock[0] += service.SETTLE_SECONDS
        self.live.complete.side_effect = self.served(96)
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("later", self.prepared)
        self.assertEqual(self.budget.report()["pending"], 1)
        self.assertEqual(self.live.complete.call_count, 2)

    def test_a_billed_refusal_under_a_replayed_id_keeps_its_hold(self):
        # The refused reply's billing verifies, but its id is already in the
        # ledger: recording it fails inside the refusal handler, so the hold
        # stays and serving freezes.
        prepared = self.counted()
        self.live.complete.side_effect = self.litellm(
            content="答覆", finish="stop", reasoning=0, response_id="chatcmpl-replayed"
        )
        self.send("first", prepared)
        self.live.complete.side_effect = self.litellm(
            content="", finish="stop", reasoning=47, response_id="chatcmpl-replayed"
        )
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("second", prepared)
        self.assertEqual(self.stderr.getvalue(), "unavailable\n")
        report = self.budget.report()
        self.assertEqual(report["pending"], 1)
        self.assertEqual(self.counter, report["cost_nano"] + 1_068_000)

    def test_settled_dispatch_matches_the_pilot_contract(self):
        self.live.complete.return_value = ({"id": "ok"}, _evidence(91))
        self.assertEqual(self.send("one", self.prepared), {"id": "ok"})
        self.live.check_key.side_effect = lambda recorded: sum(recorded()) + 200
        with self.assertRaises(AdapterError):
            self.send("two", self.prepared)
        self.assertEqual(self.live.complete.call_count, 1)


class PilotDispatch(LedgerCase):
    """The pilot dispatcher, also behind tier-general-rollback, has no void
    path, so a refused reply must not leave a hold when billing verifies."""

    BILLED = GeneralDispatch.BILLED
    litellm = GeneralDispatch.litellm

    def setUp(self):
        super().setUp()
        self.counter = 0
        self.live = Mock(spec=client.Client)
        self.live.check_key.side_effect = lambda recorded: self.counter
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        self.send = service.dispatcher(self.live, self.tier)
        self.prepared = prepare_request(
            {
                "model": OPUS,
                "max_tokens": 48,
                "messages": [{"role": "user", "content": "fixture " * 8}],
            }
        )

    def test_a_billed_reply_refused_for_its_text_is_recorded_not_held(self):
        self.live.complete.side_effect = self.litellm(content="", finish="stop", reasoning=47)
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("refused", self.prepared)
        self.assertEqual(self.stderr.getvalue(), "response_text\n")
        report = self.tier.report()
        self.assertEqual((report["pending"], report["verified"]), (0, 1))
        self.assertEqual(report["cost_nano"], self.counter)
        self.live.complete.side_effect = self.litellm(content="答覆", finish="stop", reasoning=0)
        reply = self.send("next", self.prepared)
        self.assertEqual(reply["choices"][0]["message"]["content"], "答覆")
        self.assertEqual(self.tier.report()["pending"], 0)

    def test_an_unverifiable_refusal_still_holds_the_pilot_ledger(self):
        self.live.complete.side_effect = self.litellm(
            content="答覆", finish="stop", reasoning=0, model=SONNET
        )
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("other-model", self.prepared)
        self.assertEqual(self.tier.report()["pending"], 1)
        with self.assertRaisesRegex(AdapterError, "^live_rejected$"):
            self.send("next", self.prepared)
        self.assertEqual(self.live.complete.call_count, 1)


class GeneralModes(LedgerCase):
    def setUp(self):
        super().setUp()
        self.settle_tier()
        self.change()
        self.budget = self.general()
        self.enterContext(
            patch.object(
                service.Path, "read_bytes", return_value=json.dumps(CONFIG).encode()
            )
        )
        self.enterContext(patch.object(service.Path, "read_text", return_value=KEY))
        self.check = self.enterContext(
            patch.object(
                client.GeneralClient,
                "check_key",
                autospec=True,
                side_effect=lambda self_, recorded: sum(recorded()),
            )
        )

    def snapshot(self, rows, after, through=None):
        body = {"rows": rows, "after_nano": after}
        if through is not None:
            body["through_sequence"] = through
        payload = json.dumps(body).encode()
        return patch.object(
            service.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(payload))
        )

    def test_tail_void_and_reconcile_modes_use_the_general_ledger(self):
        evidence = self.request(self.budget)
        tail = service.run("--tail")
        self.assertEqual(len(tail["rows"]), 1)
        row = {
            k: getattr(_spend(evidence), k)
            for k in SpendEntry.__dataclass_fields__
            if k not in ("stream", "cache_hit")
        }
        through = tail["rows"][0]["sequence"]
        with self.snapshot([row], 336000), self.assertRaises(ValueError):
            service.run("--reconcile")
        self.check.side_effect = lambda self_, recorded: sum(recorded()) - 168000
        with (
            self.snapshot([row], 336000, through),
            self.assertRaisesRegex(AdapterError, "^live_lagging$"),
        ):
            service.run("--reconcile")
        self.check.side_effect = lambda self_, recorded: sum(recorded()) + 200
        with (
            self.snapshot([row], 336000, through),
            self.assertRaisesRegex(ledger.BudgetError, "posted"),
        ):
            service.run("--reconcile")
        self.check.side_effect = lambda self_, recorded: sum(recorded())
        with self.snapshot([row], 336000, through):
            result = service.run("--reconcile")
        self.assertEqual((result["tail"], result["held_nano"]), (1, 0))
        with self.assertRaisesRegex(AdapterError, "^live_no_pending$"):
            service.run("--void-pending")
        self.budget.reserve("lost", OPUS, 300000)
        calls = self.check.call_count
        with self.assertRaisesRegex(AdapterError, "^live_settling$"):
            service.run("--void-pending")
        self.assertEqual(self.check.call_count, calls)
        self.clock[0] += service.SETTLE_SECONDS
        real = ledger.GeneralBudget.void_settled_hold

        def swapped(budget, settle, posted):
            # The dispatcher released the hold and reserved a fresh one.
            budget.void_settled_hold = real.__get__(budget)
            real(budget, settle, posted)
            budget.reserve("fresh", OPUS, 300000)
            return real(budget, settle, posted)

        with (
            patch.object(ledger.GeneralBudget, "void_settled_hold", swapped),
            self.assertRaisesRegex(AdapterError, "^live_settling$"),
        ):
            service.run("--void-pending")
        self.clock[0] += service.SETTLE_SECONDS
        self.assertEqual(service.run("--void-pending")["pending"], 0)

    def test_serving_uses_the_recovering_dispatcher(self):
        # A real k3s pod default gateway: 10.42.3.1, stored little-endian.
        routes = SimpleNamespace(
            read_text=lambda _: (
                "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                "eth0\t00000000\t01032A0A\t0003\t0\t0\t0\t00000000\n"
            )
        )
        with (
            patch.object(service, "_private_ledger"),
            patch.object(service, "ROUTES", routes),
            patch.object(service, "make_server") as server,
        ):
            service.run("--serve")
        handler = server.call_args.args[2]
        self.assertTrue(handler.__qualname__.startswith("general_dispatcher"))

    def test_pilot_profiles_keep_their_modes(self):
        with patch.object(service, "Budget"), patch.object(
            service.Path,
            "read_bytes",
            return_value=json.dumps(dict(CONFIG, profile="tier-pilot")).encode(),
        ):
            for mode in ("--tail", "--void-pending"):
                with self.subTest(mode=mode), self.assertRaises(ValueError):
                    service.run(mode)


if __name__ == "__main__":
    unittest.main()

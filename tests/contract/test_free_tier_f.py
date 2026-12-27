"""F01-F12 — the AI free trial is gone (owner decision 2026-12-25; PROD-ALIGN D7, PR-1).

Until 2026-12 these ids pinned the free tier (〔FREE〕§7): a ``group: free``
trial key on the self-hosted Qwen, 10 requests per minute, ratio 0. The trial
was removed from the PaaS (f19, ``woow_paas_platform`` 18.0.2.0.66), from
new-api's options (GroupRatio, UserUsableGroups, ModelRequestRateLimitGroup and
group_special_usable_group lose ``free``; deploy/settings*.json follow in PR-0)
and from newapi-proxy (27363b67: 403 ``denied`` ``free_group_removed``). The
ids now pin the reverse, i.e. what the PaaS relies on now that nothing is free:

  F01  live options carry no free group, and neither do deploy/settings*.json
  F02  proxy: POST /api/token/ with group free -> 403 denied free_group_removed, nothing created
  F03  proxy: PUT /api/token/ with group free -> 403 denied free_group_removed, the key unchanged
  F04  proxy: group=free on the four log routes -> 403 denied free_group_removed
  F05  a paid key cannot reach the retired free model; the wallet does not move
  F06  a leftover free key can still be disabled through the proxy (status_only)
  F07  paid: the per-minute cap is the declared one
  F08  new-api itself refuses to relay for a leftover free key (403); wallet unchanged
  F09  /api/pricing and /api/user/self/groups show no free group or free model
  F10  TrustQuotaUSD=0 overdraft measurement (paid; unchanged by the removal)
  F11  Valkey restart: the paid rate limit comes back (no lasting 500)
  F12  Redis keys: no ``:free`` bucket; a paid request uses the declared bucket

``denied`` and not ``policy`` matters (F02-F04): PaaS releases before the
removal open their platform-wide circuit on one 403 ``policy`` but take
``denied`` as an expected business answer, and the proxy may switch before
every PaaS site runs the removal release.

F08 is why the proxy switch (D7) may come last: once GroupRatio has no
``free``, new-api's TokenAuth (``middleware/auth.go``) refuses a ``free`` key at
relay time, although AddToken still stores one (neither rc.44 nor rc.53 checks
the group there). The leftover keys F06/F08 use are made directly at new-api,
never through the proxy, and are deleted with their user.

Nothing here flips a setting any more. F01/F07/F12 only read the options
(settings PAT, ``GET /api/option/``). F10 (real upstream spend) and F11 (Valkey
restart) stay ``disruptive``.
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import threading
import time

import pytest

from . import relay
from .proxy_reasons import FREE_GROUP_REMOVED
from .redact import assert_secret_shape

pytestmark = pytest.mark.usefixtures("lab")

POINT = 15625  # quota per point (D5)
FREE = "free"
SPECIAL_USABLE = "group_ratio_setting.group_special_usable_group"
#: The options that used to carry the free group (DESIGN §1.3.3, 〔FREE〕§2).
FREE_GROUP_OPTIONS = ("GroupRatio", "UserUsableGroups", "ModelRequestRateLimitGroup", SPECIAL_USABLE)
RATE_LIMIT_OPTIONS = ("ModelRequestRateLimitCount", "ModelRequestRateLimitSuccessCount",
                      "ModelRequestRateLimitGroup")
#: The PaaS group every paid key and user is in (proxy policy.PAAS_USER_GROUPS).
PAID_GROUP = "default"


@pytest.fixture
def fc(f_consumer):
    assert_secret_shape(f_consumer.free_key, length=48, what="legacy free key")
    assert_secret_shape(f_consumer.paid_key, length=48, what="paid key")
    return f_consumer


# --------------------------------------------------------------------------- #
#  helpers                                                                    #
# --------------------------------------------------------------------------- #
def _obj(value):
    """An object option as a dict: live values are JSON text, declared ones parsed."""
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return {}
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def _free_members(key, obj):
    """Where ``free`` still shows up in one of FREE_GROUP_OPTIONS (names only)."""
    if key == SPECIAL_USABLE:
        # the trial fallback was free_blocked -> {"-:free": ""}
        bad = sorted(g for g in obj if FREE in str(g))
        bad += sorted(f"{g}/{m}" for g, members in obj.items() if isinstance(members, dict)
                      for m in members if str(m).split(":")[-1] == FREE)
        return bad
    return sorted(g for g in obj if str(g) in (FREE, "free_blocked"))


def _paid_limits(declared):
    """(total, success, own_bucket) for group default from the declared settings.

    rc.53 (middleware/model-rate-limit.go): a group with its own
    ModelRequestRateLimitGroup entry is counted on its own keys with its own
    [total, success]; any other group shares the global Count / SuccessCount."""
    group = _obj(declared.get("ModelRequestRateLimitGroup")) or {}
    if PAID_GROUP in group:
        total, success = group[PAID_GROUP]
        return int(total), int(success), True
    return (int(declared.get("ModelRequestRateLimitCount") or 0),
            int(declared.get("ModelRequestRateLimitSuccessCount") or 0), False)


def _paid_wallet(calls):
    """A wallet (quota) big enough for ``calls`` paid relays with max_tokens=1
    (~2.2 calls per point, 20 points at least)."""
    return max(20, math.ceil(calls * 60 / 136) + 5) * POINT


def _live_matches_declared(settings_reader, keys):
    from .settings import NA

    live = settings_reader.live()
    declared = settings_reader.declared
    drift = [k for k in keys if k not in declared or k not in live or not NA.same(declared[k], live[k])]
    assert not drift, (f"new-api-stg differs from deploy/settings*.json on {drift}: "
                       "restore stg (or merge the settings PR) before a gate run")
    return declared


def _assert_removed(r, what):
    assert (r.status == 403 and r.proxy_error == "denied" and r.reason == FREE_GROUP_REMOVED), \
        f"{what}: expected 403 denied {FREE_GROUP_REMOVED}, got {r}"


def _user_send(client, t, method, path, **kw):
    """A ``user`` request for the suite's proxy tenant with its UP (CRON or WEB key)."""
    return client.send(method, path, identity="user", client_ip=t.ip, authorization="Bearer " + t.up, **kw)


def _tenant_tokens(t):
    return (t.user.up_client(t.up).get("/api/token/?p=1&page_size=100").data or {}).get("items") or []


def _legacy_free_trial_body(t, name):
    """The exact key PaaS releases with the free trial asked for
    (newapi_client.free_trial_token_body: Qwen only, remain_quota 1)."""
    return t.token_body(name, group=FREE, remain_quota=1, unlimited_quota=False,
                        expired_time=int(time.time()) + 90 * 86400, model_limits_enabled=True,
                        model_limits="qwen3-4b-aicoder,qwen3-4b-cluster1")


# --------------------------------------------------------------------------- #
#  F01 the options carry no free group (live and declared)                    #
# --------------------------------------------------------------------------- #
@pytest.mark.contract_id("F01")
def test_f01_no_free_group_in_the_options(settings_reader):
    live = settings_reader.live()
    declared = settings_reader.declared
    problems = []
    for key in FREE_GROUP_OPTIONS:
        if key not in live:
            problems.append(f"{key} is not returned by GET /api/option/")
            continue
        obj = _obj(live[key])
        if obj is None:
            problems.append(f"live {key} is not a JSON object")
            continue
        bad = _free_members(key, obj)
        if bad:
            problems.append(f"live {key} still has {bad}")
        dobj = _obj(declared.get(key, {}))
        bad = _free_members(key, dobj or {})
        if bad:
            problems.append(f"deploy/settings*.json {key} still declares {bad} (PR-0)")
    # not vacuous: the paid group is still there and sellable
    ratios = _obj(live.get("GroupRatio")) or {}
    if PAID_GROUP not in ratios:
        problems.append(f"live GroupRatio has no {PAID_GROUP!r} (got {sorted(ratios)})")
    if PAID_GROUP not in (_obj(live.get("UserUsableGroups")) or {}):
        problems.append(f"live UserUsableGroups has no {PAID_GROUP!r}")
    assert not problems, "; ".join(problems)


# --------------------------------------------------------------------------- #
#  F02 proxy: a free key cannot be created (CRON and WEB key)                 #
# --------------------------------------------------------------------------- #
@pytest.mark.contract_id("F02")
def test_f02_proxy_refuses_free_key_creation(proxy_user, proxy_web, fixture_sink):
    t = proxy_user
    names = []
    for label, client in (("cron", t.p), ("web", proxy_web)):
        for shape in ("trial", "plain"):
            name = t.wp_name()
            names.append(name)
            body = _legacy_free_trial_body(t, name) if shape == "trial" else t.token_body(name, group=FREE)
            r = _user_send(client, t, "POST", "/api/token/", body=body)
            _assert_removed(r, f"POST /api/token/ group free ({shape} body, {label} key)")
            if label == "cron" and shape == "trial":
                fixture_sink.capture("proxy_denied_free_group_removed", r, route="token.create")
    leaked = [it.get("id") for it in _tenant_tokens(t) if it.get("name") in names]
    t.user.relay_tokens.update(i for i in leaked if i)  # the user's cleanup deletes them
    assert not leaked, f"a refused free key was created anyway (ids {leaked})"


# --------------------------------------------------------------------------- #
#  F03 proxy: no key can be moved into group free                             #
# --------------------------------------------------------------------------- #
@pytest.mark.contract_id("F03")
def test_f03_proxy_refuses_moving_a_key_to_free(proxy_user, proxy_web):
    t = proxy_user
    name = t.wp_name()
    created = _user_send(proxy_web, t, "POST", "/api/token/", body=t.token_body(name))
    assert created.status == 200 and created.success is True, f"paid key via the proxy: {created}"
    item = next((it for it in _tenant_tokens(t) if it.get("name") == name), None)
    assert item and item.get("id"), "the paid key is not in the list"
    tid = item["id"]
    t.user.relay_tokens.add(tid)
    try:
        assert item.get("group") == PAID_GROUP, f"paid key created in group {item.get('group')!r}"
        for label, client in (("cron", t.p), ("web", proxy_web)):
            body = json.loads(t.token_body(name, group=FREE))
            body["id"] = tid
            r = _user_send(client, t, "PUT", "/api/token/", body=body)
            _assert_removed(r, f"PUT /api/token/ group free ({label} key)")
        after = next((it for it in _tenant_tokens(t) if it.get("id") == tid), None)
        assert after and after.get("group") == PAID_GROUP, \
            f"the key moved out of {PAID_GROUP!r}: {after.get('group') if after else 'gone'}"
    finally:
        r = t.user.up_client(t.up).delete(f"/api/token/{tid}")
        if r.success is True:
            t.user.relay_tokens.discard(tid)


# --------------------------------------------------------------------------- #
#  F04 proxy: group=free on the log routes                                    #
# --------------------------------------------------------------------------- #
@pytest.mark.contract_id("F04")
def test_f04_proxy_refuses_free_log_filters(proxy_cron, proxy_user, proxy_web):
    t = proxy_user
    since = str(int(time.time()) - 3600)
    for path in ("/api/log/", "/api/log/stat"):  # the free-tier meter cron (ap)
        r = proxy_cron.send("GET", path, identity="ap",
                            query_pairs=[("type", "2"), ("group", FREE), ("start_timestamp", since)])
        _assert_removed(r, f"ap GET {path}?group=free")
    for path in ("/api/log/self", "/api/log/self/stat"):  # the member page's "recent free calls"
        for label, client in (("cron", t.p), ("web", proxy_web)):
            r = _user_send(client, t, "GET", path, query_pairs=[("group", FREE)])
            _assert_removed(r, f"user GET {path}?group=free ({label} key)")
    # control: the paid group's filter still goes through
    ok = proxy_cron.send("GET", "/api/log/", identity="ap", query_pairs=[("type", "2"), ("group", PAID_GROUP)])
    assert ok.status == 200 and not ok.proxy_error, f"ap GET /api/log/?group=default: {ok}"
    ok = _user_send(proxy_web, t, "GET", "/api/log/self", query_pairs=[("group", PAID_GROUP)])
    assert ok.status == 200 and not ok.proxy_error, f"user GET /api/log/self?group=default: {ok}"


# --------------------------------------------------------------------------- #
#  F05 a paid key cannot reach the retired free model                         #
# --------------------------------------------------------------------------- #
@pytest.mark.contract_id("F05")
def test_f05_paid_key_cannot_reach_the_retired_free_model(cfg, admin, relay_base, fc):
    fc.set_wallet(admin, 20 * POINT)
    before = fc.quota()
    r = relay.chat(relay_base, fc.paid_key, cfg.free_model, max_tokens=1)
    fc.touched()
    assert r.status in (400, 403, 404, 503), \
        f"paid key -> retired free model {cfg.free_model}: expected a refusal, got {r.error_summary()}"
    time.sleep(2)
    assert fc.quota() == before, "the wallet moved for a refused request"


# --------------------------------------------------------------------------- #
#  F06 a leftover free key can still be disabled through the proxy            #
# --------------------------------------------------------------------------- #
@pytest.mark.contract_id("F06")
def test_f06_leftover_free_key_can_still_be_disabled(proxy_user, proxy_web):
    """PaaS releases before the removal disable trial keys with status_only
    (the meter cron); that path must keep working for keys made back then."""
    t = proxy_user
    tid = t.user.make_legacy_free_key(t.up)
    try:
        for label, client in (("cron", t.p), ("web", proxy_web)):
            for status in (2, 1):
                r = _user_send(client, t, "PUT", "/api/token/", query_pairs=[("status_only", "true")],
                               body={"id": tid, "status": status})
                assert r.status == 200 and r.success is True and not r.proxy_error, \
                    f"status_only {status} of a leftover free key ({label} key): {r}"
                item = next((it for it in _tenant_tokens(t) if it.get("id") == tid), None)
                assert item and item.get("status") == status, \
                    f"status_only {status} ({label} key) did not stick: {item.get('status') if item else 'gone'}"
        # leave it disabled, as the PaaS would
        r = _user_send(t.p, t, "PUT", "/api/token/", query_pairs=[("status_only", "true")],
                       body={"id": tid, "status": 2})
        assert r.status == 200 and r.success is True, f"final disable: {r}"
    finally:
        r = t.user.up_client(t.up).delete(f"/api/token/{tid}")
        if r.success is True:
            t.user.relay_tokens.discard(tid)


# --------------------------------------------------------------------------- #
#  F07 paid: the per-minute cap is the declared one                           #
# --------------------------------------------------------------------------- #
@pytest.mark.slow
@pytest.mark.contract_id("F07")
def test_f07_paid_cap_is_the_declared_one(cfg, admin, relay_base, fc, settings_reader, slow, contract_metric):
    if not cfg.have_paid_model:
        pytest.skip("NEWAPI_CONTRACT_PAID_MODEL unset")
    declared = _live_matches_declared(settings_reader, RATE_LIMIT_OPTIONS)
    total, success, own = _paid_limits(declared)
    caps = [c for c in (total, success) if c > 0]
    assert caps, "the declared settings put no per-minute cap on group default"
    cap = min(caps)
    calls = cap + 16
    fc.set_wallet(admin, _paid_wallet(calls))
    time.sleep(61)  # the per-user window must be empty
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        statuses = list(ex.map(lambda _: relay.chat(relay_base, fc.paid_key, cfg.paid_model, max_tokens=1).status,
                               range(calls)))
    elapsed = time.time() - t0
    fc.touched()
    ok, limited = statuses.count(200), statuses.count(429)
    other = sorted(set(statuses) - {200, 429})
    # the token bucket (total) refills total per minute; the success list does not
    refill = int(elapsed * total / 60) if total > 0 else 0
    ceiling = min(success if success > 0 else math.inf, total + refill if total > 0 else math.inf)
    contract_metric("F07", {"declared_total": total, "declared_success": success, "own_bucket": own,
                            "calls": calls, "ok": ok, "429": limited, "other": other,
                            "elapsed_s": round(elapsed, 1)})
    assert elapsed < 60, f"{calls} calls took {elapsed:.0f}s: the window was not exercised"
    assert not other, f"non-429 failures {other} (wallet / upstream?)"
    # up to 12 in flight: the success list is not a hard cap under concurrency
    assert cap <= ok <= ceiling + 12 and limited >= 1, \
        f"paid cap not the declared {cap} (total {total}, success {success}): ok={ok}, 429={limited}"


# --------------------------------------------------------------------------- #
#  F08 new-api refuses to relay for a leftover free key                       #
# --------------------------------------------------------------------------- #
@pytest.mark.contract_id("F08")
def test_f08_newapi_refuses_a_leftover_free_key(cfg, admin, relay_base, fc):
    item = fc.token(fc.free_id)
    assert item and item.get("group") == FREE, "the leftover key is not stored in group free"
    fc.set_wallet(admin, 20 * POINT)
    before = fc.quota()
    models = [cfg.free_model] + ([cfg.paid_model] if cfg.have_paid_model else [])
    for model in models:
        r = relay.chat(relay_base, fc.free_key, model, max_tokens=1)
        assert r.status == 403, f"leftover free key -> {model}: expected 403, got {r.error_summary()}"
    fc.touched()
    time.sleep(2)
    assert fc.quota() == before, "the wallet moved for a refused free key"


# --------------------------------------------------------------------------- #
#  F09 the user-facing views show no free group                               #
# --------------------------------------------------------------------------- #
@pytest.mark.contract_id("F09")
def test_f09_pricing_and_groups_show_no_free(cfg, fc, proxy_user):
    r = fc.upc.get("/api/pricing")
    assert r.success is True and isinstance(r.data, list), f"/api/pricing: {r}"
    body = r.body
    usable = body.get("usable_group") or {}
    ratios = body.get("group_ratio") or {}
    assert FREE not in usable and FREE not in ratios, \
        f"/api/pricing still offers free (usable {sorted(usable)}, ratios {sorted(ratios)})"
    assert PAID_GROUP in usable and PAID_GROUP in ratios, "/api/pricing lost the paid group"
    free_sold = sorted(it.get("model_name") for it in r.data if FREE in (it.get("enable_groups") or []))
    assert not free_sold, f"models still sold in group free: {free_sold[:10]}"
    retired = [it for it in r.data if it.get("model_name") == cfg.free_model]
    assert not retired, f"the retired free model {cfg.free_model} is still listed for {retired[0].get('enable_groups')}"
    assert any(PAID_GROUP in (it.get("enable_groups") or []) for it in r.data), "no paid model listed at all"
    # the member page reads the user's selectable groups through the proxy
    t = proxy_user
    g = _user_send(t.p, t, "GET", "/api/user/self/groups")
    assert g.status == 200 and g.success is True, f"/api/user/self/groups via the proxy: {g}"
    groups = g.data if isinstance(g.data, dict) else {}
    assert FREE not in groups, f"/api/user/self/groups still offers free: {sorted(groups)}"


# --------------------------------------------------------------------------- #
#  F10 TrustQuotaUSD=0 overdraft measurement (LLM-12b / NA-08)                #
# --------------------------------------------------------------------------- #
def _out_price_per_token(item):
    """USD per output token at LiteLLM cost (ratio 1 = US$2 per 1M tokens)."""
    if item.get("quota_type") == 1:
        return None
    return float(item.get("model_ratio") or 0) * float(item.get("completion_ratio") or 1) * 2e-6


@pytest.mark.disruptive
@pytest.mark.slow
@pytest.mark.contract_id("F10")
def test_f10_overdraft_measurement(cfg, lab, relay_base, slow, disruptive, contract_metric):
    """200+ concurrent requests to the model with the highest output price
    from a user with a 10-point wallet; how far below 0 does it end up
    (TrustQuotaUSD=0 pre-consumes input only, 〔FREE〕§5.2)? Shared LiteLLM
    svc203 load and real spend: disruptive window, own opt-in, spend cap.
    Paid only: the free-trial removal did not change it."""
    from .users import create_test_user

    if not (cfg.f10_confirm and cfg.f10_model):
        pytest.skip("F10 spends real upstream money: NEWAPI_CONTRACT_F10_CONFIRM=1 + NEWAPI_CONTRACT_F10_MODEL")
    user = create_test_user(lab)
    try:
        user.login()
        up, _ = user.create_up()
        pricing = user.up_client(up).get("/api/pricing")
        items = [it for it in (pricing.data or []) if "default" in (it.get("enable_groups") or [])]
        priced = {it["model_name"]: _out_price_per_token(it) for it in items if _out_price_per_token(it)}
        best = max(priced.values()) if priced else None
        tops = sorted(m for m, p in priced.items() if p >= best * (1 - 1e-9))  # a tie: any of them
        assert cfg.f10_model in tops, f"F10 must use the highest output price in group default: one of {tops}"
        top = cfg.f10_model
        n, max_tokens = cfg.f10_concurrency, cfg.f10_max_tokens
        worst_usd = n * max_tokens * priced[top]
        assert worst_usd <= cfg.f10_max_usd, (
            f"worst-case upstream spend US${worst_usd:.2f} > cap US${cfg.f10_max_usd:.2f}: lower "
            "NEWAPI_CONTRACT_F10_MAX_TOKENS / _CONCURRENCY or raise NEWAPI_CONTRACT_F10_MAX_USD")
        tid = user.make_paid_key(up)
        key = user.reveal(up, tid)
        seed = 10 * POINT
        r = lab.admin.post("/api/user/manage", {"id": user.id, "action": "add_quota", "mode": "add", "value": seed})
        assert r.success is True, "seed balance"
        prompt = [{"role": "user", "content": "Write a long essay about the history of tea. Do not stop early."}]

        def call(_):
            try:
                return relay.chat(relay_base, key, top, max_tokens=max_tokens, messages=prompt, timeout=180).status
            except relay.RelayTransportError:
                return -1

        t0 = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
            statuses = list(ex.map(call, range(n)))
        elapsed = time.time() - t0
        time.sleep(5)
        after = lab.admin.get(f"/api/user/{user.id}").data or {}
        quota = after.get("quota")
        assert isinstance(quota, int), "no quota after the burst"
        counts = {"ok": statuses.count(200), "403": statuses.count(403), "429": statuses.count(429),
                  "5xx": sum(1 for s in statuses if s >= 500), "transport": statuses.count(-1)}
        counts["other"] = n - sum(counts.values())
        metrics = {
            "model": top, "concurrency": n, "max_tokens": max_tokens, "elapsed_s": round(elapsed, 1),
            "seed_points": seed // POINT, "final_quota": quota, "overdraft_quota": min(0, quota),
            "overdraft_points": round(min(0, quota) / POINT, 2), "statuses": counts,
            "upstream_error_rate": round((counts["5xx"] + counts["transport"]) / n, 3),
            "denied_rate": round((counts["403"] + counts["429"]) / n, 3),
            "worst_case_usd": round(worst_usd, 4), "used_quota": after.get("used_quota"),
        }
        contract_metric("F10", metrics)
        assert counts["ok"] >= 1, f"no request succeeded: {counts}"
    finally:
        user.cleanup()


# --------------------------------------------------------------------------- #
#  F11 Valkey restart: the paid rate limit comes back (disruptive)            #
# --------------------------------------------------------------------------- #
@pytest.mark.disruptive
@pytest.mark.contract_id("F11")
def test_f11_valkey_restart(cfg, admin, kube, relay_base, fc, settings_reader, disruptive, contract_metric,
                            fixture_sink):
    """new-api loads the token-bucket script once per process and then only
    EVALSHAs it; the chart makes Valkey load the same script on every start
    (templates/valkey.yaml). Without that, every request of a group with a
    total cap 500s ``rate_limit_check_failed`` after a Valkey restart until
    new-api restarts. Since the free trial is gone the paid group is the one
    with a cap (deploy/settings.json ModelRequestRateLimitGroup).

    Runs on its own (``-m disruptive``, README §2): the F consumer is then a new
    user with an empty wallet, so F11 tops it up itself instead of relying on
    F05/F07/F08 having run first."""
    if kube is None:
        pytest.skip("needs NEWAPI_CONTRACT_KUBECTL")
    if not cfg.have_paid_model:
        pytest.skip("NEWAPI_CONTRACT_PAID_MODEL unset")
    declared = _live_matches_declared(settings_reader, RATE_LIMIT_OPTIONS)
    total, success, own = _paid_limits(declared)

    def paid():
        return relay.chat(relay_base, fc.paid_key, cfg.paid_model, max_tokens=1, timeout=20)

    # 1 before + one probe per ~1.5 s for the whole rollout window + 3 after
    fc.set_wallet(admin, _paid_wallet(1 + math.ceil((240 + 8) / 1.5) + 3))
    fc.wait_full()
    assert paid().ok, "paid relay before the restart"
    seen, stop, captured = [], threading.Event(), []

    def probe():
        while not stop.is_set():
            try:
                r = paid()
                seen.append(r.status)
                if r.status == 500 and not captured:
                    captured.append(1)
                    fixture_sink.capture("relay_500_valkey_down", r, route="relay")
            except relay.RelayTransportError:
                seen.append(-1)
            time.sleep(1.5)  # stay well under the paid cap

    t = threading.Thread(target=probe, daemon=True)
    t.start()
    t0 = time.time()
    try:
        kube.rollout_restart("deploy/newapi-valkey")
        kube.rollout_status("deploy/newapi-valkey", timeout=240)
    finally:
        time.sleep(8)
        stop.set()
        t.join(timeout=30)
    fc.touched()
    contract_metric("F11", {"restart_s": round(time.time() - t0, 1), "probe_requests": len(seen),
                            "probe_500": seen.count(500), "probe_transport": seen.count(-1),
                            "probe_429": seen.count(429), "probe_200": seen.count(200),
                            "declared_total": total, "declared_success": success, "own_bucket": own})
    after = [paid().status for _ in range(3)]
    assert after == [200, 200, 200], \
        f"the paid relay after the Valkey restart: {after} (500 = the rate-limit script was not reloaded)"


# --------------------------------------------------------------------------- #
#  F12 Redis keys: no free bucket; the paid request uses the declared one      #
# --------------------------------------------------------------------------- #
@pytest.mark.contract_id("F12")
def test_f12_redis_key_format(cfg, admin, kube, relay_base, fc, settings_reader):
    """One paid request, then the Valkey key types. Self-contained: it tops up
    the F consumer (empty when F12 runs alone) and waits out the per-user
    window (F07 just before it fills the bucket; a 429 here writes no key)."""
    if kube is None:
        pytest.skip("needs NEWAPI_CONTRACT_KUBECTL (valkey-cli)")
    if not cfg.have_paid_model:
        pytest.skip("NEWAPI_CONTRACT_PAID_MODEL unset")
    declared = _live_matches_declared(settings_reader, RATE_LIMIT_OPTIONS)
    total, success, own = _paid_limits(declared)
    fc.set_wallet(admin, _paid_wallet(1))
    fc.wait_full()
    r = relay.chat(relay_base, fc.paid_key, cfg.paid_model, max_tokens=1)
    fc.touched()
    assert r.ok, f"paid relay: {r.error_summary()}"
    time.sleep(1)
    uid = fc.user.id
    subject = f"{uid}:{PAID_GROUP}" if own else f"{uid}"
    want = {f"rateLimit:{uid}:{FREE}": "none", f"rateLimit:MRRLS:{uid}:{FREE}": "none"}
    if success > 0:
        want[f"rateLimit:MRRLS:{subject}"] = "list"
    if total > 0:
        want[f"rateLimit:{subject}"] = "hash"
    assert any(v != "none" for v in want.values()), \
        "the declared settings cap group default nowhere: no bucket to look for"
    got = {k: kube.key_type(k) for k in want}
    wrong = {k: (got[k], v) for k, v in want.items() if got[k] != v}
    assert not wrong, f"Redis keys (got, want): {wrong}"

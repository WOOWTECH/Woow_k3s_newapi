"""Offline self-checks for the contract suite — run in CI with plain python3.

CI (.gitea/workflows/ci.yml) cannot reach new-api-stg, so it cannot run the
C/F/X tests. It runs this instead (stdlib only, no pytest), which proves the
suite itself is sound:

  1. the signing copy matches the committed golden vector. The vector ties
     this copy to itself; it matches the proxy's signer today, but a signing
     change in the platform repo does NOT turn CI red here — only a live X04
     run notices. ``NEWAPI_CONTRACT_PROXY_SRC=<woow_paas_platform>/extra/newapi-proxy``
     also loads the proxy's own ``signing.py`` and checks it against the same
     vector (and its reason codes against proxy_reasons.py);
  2. the scrubber removes every secret shape it claims to, and every committed
     fixture passes the scrubber's residue scan *and* the literal acceptance
     grep (``sk-``, ``nap_``, a ``password`` value) with a known proxy reason;
  3. every id C01-C27, F01-F12, X01-X09 is pinned, and every ``test_*``
     function carries exactly one ``contract_id`` (or ``offline``) marker —
     what ``pytest --collect-only`` would show, without pytest;
  4. config, redaction, the CT budget, the settings guard and the report
     aggregation behave (fakes, no network);
  5. any committed gate report under ``reports/`` is green for its pins.

Run: ``python3 tests/contract/selfcheck.py`` (exit 0 = ok). ``test_offline.py``
runs the same checks under pytest.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
    from tests.contract import budget, proxy_reasons, redact, report, scrub, signing
    from tests.contract.config import Config
    from tests.contract.ids import ALL_IDS, CONTRACT_IDS, KNOWN_PARTIAL
else:
    from . import budget, proxy_reasons, redact, report, scrub, signing
    from .config import Config
    from .ids import ALL_IDS, CONTRACT_IDS, KNOWN_PARTIAL

FIXTURES = os.path.join(HERE, "fixtures")
REPORTS = os.path.join(HERE, "reports")

# Golden HMAC vector. Inputs are fixed; the digest changes only when the
# signing scheme deliberately changes (then the proxy image changes too).
GOLDEN_SECRET = b"contract_golden_secret_0123456789abcdef"
GOLDEN = dict(
    method="GET",
    path="/api/user/search",
    query=[("p", "1"), ("keyword", "wct0000000001")],
    body=b"",
    ts="1760000000",
    nonce="nonce_golden_example0",
    kid="web-golden",
    identity="ap",
    client_ip="",
)
GOLDEN_CANONICAL_QUERY = "keyword=wct0000000001&p=1"
GOLDEN_SIG = "b0346af974a01d655d2d5397bb9dd5ee468504f061f0c0f42c3bc60c915f3b29"

# The acceptance-5 literal grep, as a reviewer would run it on the fixture tree.
LITERAL_GREPS = (
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"nap_[A-Za-z0-9]"),
    re.compile(r'"password"\s*:\s*"(?!<redacted>")[^"]+"'),
)


def _golden_sig(mod):
    cq = mod.canonical_query(GOLDEN["query"])
    msg = mod.string_to_sign(GOLDEN["method"], GOLDEN["path"], cq, GOLDEN["body"], GOLDEN["ts"],
                             GOLDEN["nonce"], GOLDEN["kid"], GOLDEN["identity"], GOLDEN["client_ip"])
    return cq, mod.sign(GOLDEN_SECRET, msg) if hasattr(mod, "sign") else None


def check_signing():
    cq, sig = _golden_sig(signing)
    assert cq == GOLDEN_CANONICAL_QUERY, f"canonical_query changed: {cq!r}"
    assert sig == GOLDEN_SIG, f"signing scheme changed: {sig} != {GOLDEN_SIG}"
    kid, secret = signing.first_key(" web-x:" + "a" * 40 + " , cron-y:" + "b" * 40)
    assert kid == "web-x" and secret == b"a" * 40, "first_key parse"
    src = os.environ.get("NEWAPI_CONTRACT_PROXY_SRC")
    if src:
        path = os.path.join(src, "newapi_proxy", "signing.py")
        spec = importlib.util.spec_from_file_location("_proxy_signing", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        import hashlib
        import hmac

        cq2 = mod.canonical_query(GOLDEN["query"])
        msg = mod.string_to_sign(GOLDEN["method"], GOLDEN["path"], cq2, GOLDEN["body"], GOLDEN["ts"],
                                 GOLDEN["nonce"], GOLDEN["kid"], GOLDEN["identity"], GOLDEN["client_ip"])
        sig2 = hmac.new(GOLDEN_SECRET, msg, hashlib.sha256).hexdigest()
        assert sig2 == GOLDEN_SIG, f"the proxy's signing.py ({path}) disagrees with the golden vector"
        pairs, policy, canonical = proxy_reasons.source_literals(src)
        unknown = sorted(f"{k}/{r}" for k, r in pairs if k != "auth" and not proxy_reasons.known(k, r))
        unknown += sorted(f"policy/{p}" for p in policy if p not in proxy_reasons.REASONS["policy"])
        unknown += sorted(f"bad_request/{c}" for c in canonical if c not in proxy_reasons.REASONS["bad_request"])
        assert not unknown, f"proxy_reasons.py lacks codes the proxy source has: {unknown}"


def check_scrub():
    sample = {
        "success": True,
        "data": {
            "token": "nap_" + "A" * 43,
            "item": {"token_ref": "f" * 64, "token_hint": "ab12", "last_used_ip": "198.18.0.1"},
            "key": "sk-" + "B" * 40,
            "nested": ["Bearer eyJabc.eyJdef.sigsigsig", {"password": "hunter2hunter2hunter2hunter2hunter2"}],
            "note": "a sentence mentioning sk-" + "C" * 30 + " inline",
            "keys": {"12": "D" * 48},
        },
    }
    assert scrub.residue(sample), "residue must see the planted secrets first"
    cleaned = scrub.scrub(sample)
    left = scrub.residue(cleaned)
    assert not left, f"scrub left secrets behind: {left}"
    assert cleaned["success"] is True
    assert cleaned["data"]["item"]["last_used_ip"] == "198.18.0.1"
    assert cleaned["data"]["keys"]["12"] == scrub.REDACTED, "batch-reveal keys survived the scrubber"


def _fixture_files():
    return sorted(os.path.join(FIXTURES, n) for n in os.listdir(FIXTURES) if n.endswith(".json"))


def check_fixtures():
    files = _fixture_files()
    assert files, "no committed fixtures"
    for path in files:
        name = os.path.basename(path)
        with open(path) as f:
            text = f.read()
        obj = json.loads(text)
        leak = scrub.residue(obj)
        assert not leak, f"{name}: secret residue {leak}"
        for rx in LITERAL_GREPS:
            assert not rx.search(text), f"{name}: matches the acceptance grep {rx.pattern!r}"
        assert obj.get("_source") in ("live", "contract-shape"), f"{name}: _source"
        if "_transport" in obj:
            assert {"after_send", "route"} <= set(obj), f"{name}: transport fixture fields"
            continue
        assert isinstance(obj.get("_http_status"), int) and isinstance(obj.get("_headers"), dict), \
            f"{name}: _http_status / _headers"
        body = obj.get("body") or {}
        kind = obj.get("_proxy_error") or (obj["_headers"].get("X-Woow-Proxy-Error"))
        if kind:
            assert body.get("proxy_error") == kind, f"{name}: body.proxy_error != {kind}"
            assert proxy_reasons.known(kind, body.get("reason")), \
                f"{name}: reason {body.get('reason')!r} is not one the proxy sends for {kind}"
            assert obj["_http_status"] == proxy_reasons.STATUS[kind], f"{name}: status for {kind}"


def _test_functions():
    for name in sorted(os.listdir(HERE)):
        if not (name.startswith("test_") and name.endswith(".py")):
            continue
        with open(os.path.join(HERE, name)) as f:
            tree = ast.parse(f.read(), filename=name)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                ids, offline = [], False
                for dec in node.decorator_list:
                    src = ast.unparse(dec)
                    m = re.fullmatch(r"""pytest\.mark\.contract_id\(['"]([CFX]\d\d)['"]\)""", src)
                    if m:
                        ids.append(m.group(1))
                    offline = offline or src == "pytest.mark.offline"
                yield name, node.name, ids, offline


def check_ids_complete():
    registry = set(CONTRACT_IDS)
    assert registry == set(ALL_IDS), "CONTRACT_IDS and ALL_IDS disagree"
    assert set(KNOWN_PARTIAL) <= registry, "KNOWN_PARTIAL names an unknown id"
    collected = set()
    for fname, func, ids, offline in _test_functions():
        assert len(ids) + offline == 1, f"{fname}::{func} needs exactly one contract_id (or offline) marker"
        collected.update(ids)
    missing = registry - collected
    assert not missing, f"no test pins these ids: {sorted(missing)}"
    stray = collected - registry
    assert not stray, f"tests pin unknown ids: {sorted(stray)}"


def check_config():
    c = Config(environ={})
    for flag in ("live", "have_kube", "have_newapi", "have_proxy_cron", "have_proxy_web", "have_paid_model",
                 "have_admin_creds", "have_settings_pat"):
        assert getattr(c, flag) is False, f"{flag} should be False with an empty env"
    assert c.user_prefix == "wct" and c.proxy_prefix == "wsct" and c.free_model == "qwen3-4b-cluster1"
    assert c.problems() == [], f"empty env problems: {c.problems()}"
    old = Config(environ={"NEWAPI_CONTRACT_PSQL": "kubectl -n new-api exec x -- psql"})
    assert any("NEWAPI_CONTRACT_PSQL" in p for p in old.problems()), "a removed env command must be refused"
    bad = Config(environ={"NEWAPI_CONTRACT_USER_PREFIX": "wp", "NEWAPI_CONTRACT_PROXY_PREFIX": "wp12"})
    assert len(bad.problems()) >= 2, "tenant-like prefixes must be refused"
    from tests.contract.config import SUITE_TENANT_IPS  # noqa: PLC0415

    assert SUITE_TENANT_IPS[0] == "198.19.255.216" and SUITE_TENANT_IPS[-1] == "198.19.255.255"


def check_redaction():
    s = redact.Secret("nap_" + "Z" * 43)
    for shown in (repr(s), str(s), f"{s}", "%s" % s, repr({"t": s})):
        assert "Z" * 10 not in shown, "a Secret leaked through repr/str/format"
    assert ("Bearer " + s).endswith("Z" * 43) and json.dumps({"t": s}).count("Z") == 43, "wire value lost"
    wrapped = redact.wrap_secrets({"data": {"access_token": "eyJ" + "x" * 30, "items": [{"key": "Opt", "value": 1}],
                                            "keys": {"7": "k" * 48}}})
    assert isinstance(wrapped["data"]["access_token"], redact.Secret)
    assert not isinstance(wrapped["data"]["items"][0]["key"], redact.Secret), "option rows keep their key"
    assert isinstance(wrapped["data"]["keys"]["7"], redact.Secret)
    try:
        redact.assert_secret_shape(redact.Secret("nap_" + "Q" * 40), prefix="nap_", length=47, what="t")
    except AssertionError as e:
        assert "Q" * 10 not in str(e), "assert_secret_shape put the value in its message"
    else:
        raise AssertionError("a 44-char token passed a 47-char shape check")


def check_budget():
    state = {"count": 18, "ttl": 30}
    slept = []

    def counter(key):
        return state["count"], state["ttl"]

    def sleep(s):
        slept.append(s)
        state["count"], state["ttl"] = 0, 1200

    b = budget.CtBudget(counter, reserve=2, sleep=sleep, max_wait=100)
    b.take("k")  # 18 + 1 > 18 -> waits 32 s, then fits
    assert slept == [32] and b.spent == {"k": 1} and b.waits == 1, f"budget wait {slept} {b.spent}"
    state.update(count=19, ttl=1100)
    try:
        b.take("k")
    except budget.BudgetExceeded:
        pass
    else:
        raise AssertionError("a wait longer than max_wait must raise")
    assert budget.is_ct_route("POST", "/api/token/12/key") and budget.is_ct_route("POST", "/api/user/login")
    assert budget.is_ct_route("DELETE", "/api/user/access_tokens/5") and budget.is_ct_route("POST", "/api/verify")
    assert not budget.is_ct_route("GET", "/api/user/access_tokens") and not budget.is_ct_route("GET", "/api/verify/methods")
    assert not budget.is_ct_route("DELETE", "/api/user/sessions/x") and not budget.is_ct_route("POST", "/api/token/")


def check_jwt_resolves_after_pacing():
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import patch

    from tests.contract import newapi, users

    now = {"value": 1000}

    class Clock:
        @staticmethod
        def time():
            return now["value"]

    class Pacing:
        calls = 0

        def take(self, key, label=None):
            self.calls += 1
            if self.calls == 1:
                now["value"] += 1202  # the old 15-minute JWT expires during CT pacing

    class Answer:
        status = 200

        def __init__(self, body):
            self.body = BytesIO(json.dumps(body).encode())
            self.headers = {}

        def read(self):
            return self.body.read()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.body.close()

    sent = []

    class Opener:
        def open(self, req, timeout):
            auth = req.get_header("Authorization")
            sent.append((req.full_url, auth))
            if req.full_url.endswith("/api/user/login"):
                return Answer({"success": True, "data": {"access_token": "fresh", "access_expires_at": 4000}})
            return Answer({"success": True, "data": {}})

    pacing = Pacing()
    base = newapi.Client("http://127.0.0.1", budget=pacing)
    lab = SimpleNamespace(base=base)
    user = users.TestUser(lab, "wct0000000001", "password", 1)
    user.jwt, user.jwt_expires = "initial", 1900
    with patch.object(users, "time", Clock), patch.object(newapi, "_OPENER", Opener()):
        response = user.jwt_client().post("/api/verify", {"scope": "test"})
        assert response.success is True
        assert sent[-1][0].endswith("/api/verify") and sent[-1][1] == "Bearer fresh", \
            f"request used the pre-wait JWT: {sent}"
        assert sent[0][0].endswith("/api/user/login"), f"login did not follow the wait: {sent}"
        assert pacing.calls == 2, f"expected paced request plus login: {pacing.calls}"
        stale = base.with_token("explicit-old")
        stale.get("/api/user/self")
        assert sent[-1][1] == "Bearer explicit-old", "with_token did not preserve explicit stale-token behavior"


class _FakeOptionClient:
    def __init__(self, live, ok=True, base="http://127.0.0.1:3000", statuses=None, fail_after_write=False):
        self.live, self.ok, self.puts = dict(live), ok, []
        self.base = base
        self.statuses = list(statuses or ["https://newapi-stg.woowtech.io"])
        self.status_calls = 0
        self.fail_after_write = fail_after_write

    def get(self, path):
        class R:
            pass

        r = R()
        if path == "/api/status":
            ix = min(self.status_calls, len(self.statuses) - 1)
            address = self.statuses[ix]
            self.status_calls += 1
            if isinstance(address, tuple):
                r.status, r.success, r.data = address
                r.code = "STATUS_ERROR"
                return r
            r.status, r.success, r.code = 200, True, None
            r.data = {"server_address": address} if address is not None else None
            return r
        r.status, r.code = (200, None) if self.ok else (403, "ACCESS_TOKEN_SCOPE_DENIED")
        r.success = self.ok
        r.data = [{"key": k, "value": v} for k, v in self.live.items()] if self.ok else None
        return r

    def put(self, path, body):
        from tests.contract import settings as st  # noqa: PLC0415

        self.puts.append(body)
        self.live[body["key"]] = st.NA.encode(json.loads(body["value"]) if isinstance(body["value"], str)
                                              and body["value"][:1] in "[{" else body["value"])
        if self.fail_after_write and len(self.puts) == 1:
            raise RuntimeError("simulated response loss after write")

        class R:
            success = True
            status = 200
            message_key = None
            code = None

        return R()


def check_settings_guard():
    from tests.contract import settings as st  # noqa: PLC0415

    declared = st.NA.load_layers(list(st.SETTINGS_FILES))
    live = {k: st.NA.encode(v) for k, v in declared.items()}
    quiet = {"notify": lambda m: None}
    # Exercise the guard on whatever deploy/settings*.json declare today, so the
    # check holds before and after a settings PR (the free-trial keys it used to
    # flip are gone with PR-0; GroupRatio.default moves with B9).
    scalar = next(k for k in ("RegisterEnabled", "ModelRequestRateLimitEnabled")
                  if isinstance(declared.get(k), bool))
    flip_to = not declared[scalar]
    assert isinstance(declared.get("GroupRatio"), dict) and "default" in declared["GroupRatio"], \
        "deploy/settings.json must declare GroupRatio.default"
    member_from = declared["GroupRatio"]["default"]
    member_to = member_from + 0.5
    # Missing / production targets and a mismatched server identity all refuse before writes.
    for target in (None, "prod", "unknown"):
        c = _FakeOptionClient(live)
        try:
            with st.SettingsAdmin(c, target=target, **quiet).temporary(scalar, flip_to):
                pass
        except st.SettingsRefused:
            pass
        else:
            raise AssertionError(f"accepted invalid settings target {target!r}")
        assert not c.puts, f"a PUT went out for target {target!r}"
    for base, addresses in (("https://newapi.woowtech.io", ["https://newapi-stg.woowtech.io"]),
                             ("https://unknown.invalid", ["https://newapi-stg.woowtech.io"]),
                             ("https://newapi-stg.woowtech.io", ["https://newapi.woowtech.io"]),
                             ("http://127.0.0.1:3000", ["https://newapi.woowtech.io"]),
                             ("http://127.0.0.1:3000", [(503, False, {"server_address":
                                                                       "https://newapi-stg.woowtech.io"})]),
                             ("http://127.0.0.1:3000", [(200, True, [])])):
        c = _FakeOptionClient(live, base=base, statuses=addresses)
        try:
            with st.SettingsAdmin(c, target="stg", **quiet).temporary(scalar, flip_to):
                pass
        except st.SettingsRefused:
            pass
        else:
            raise AssertionError(f"accepted unsafe settings origin/status {base}")
        assert not c.puts, f"a PUT went out for unsafe origin/status {base}"
    # GET fails -> refuse before any PUT
    c = _FakeOptionClient(live, ok=False)
    sa = st.SettingsAdmin(c, target="stg", **quiet)
    try:
        with sa.temporary(scalar, flip_to):
            pass
    except st.SettingsRefused:
        pass
    else:
        raise AssertionError("flipped although GET /api/option/ failed")
    assert not c.puts, "a PUT went out after a failed GET"
    # drifted -> refuse
    drift = dict(live, GroupRatio=json.dumps(dict(declared["GroupRatio"], default=member_from + 7)))
    c = _FakeOptionClient(drift)
    try:
        with st.SettingsAdmin(c, target="stg", **quiet).temporary_json_member("GroupRatio", "default", member_to):
            pass
    except st.SettingsRefused:
        pass
    else:
        raise AssertionError("flipped a drifted option")
    assert not c.puts
    # clean -> flip, then the declared value comes back (never {})
    c = _FakeOptionClient(live)
    sa = st.SettingsAdmin(c, target="stg", **quiet)
    with sa.temporary_json_member("GroupRatio", "default", member_to):
        flipped = json.loads(c.live["GroupRatio"])
        assert flipped["default"] == member_to
        assert {k: v for k, v in flipped.items() if k != "default"} == \
            {k: v for k, v in declared["GroupRatio"].items() if k != "default"}, "the member flip dropped the other groups"
    assert st.NA.same(declared["GroupRatio"], c.live["GroupRatio"]), "not restored to the declared value"
    assert sa.flipped == ["GroupRatio"]
    assert len(c.puts) == 2 and c.status_calls == 5, "status must be checked before option read and both PUTs"

    # The target changes after the temporary flip; restore must refuse its PUT and retain the note.
    import tempfile

    with tempfile.TemporaryDirectory() as note_dir:
        c = _FakeOptionClient(live, fail_after_write=True)
        sa = st.SettingsAdmin(c, target="stg", note_dir=note_dir, **quiet)
        try:
            with sa.temporary(scalar, flip_to):
                pass
        except RuntimeError as e:
            assert "simulated response loss" in str(e), f"original PUT error was not propagated: {e}"
        else:
            raise AssertionError("a failed initial PUT did not propagate its original error")
        assert len(c.puts) == 2, "the ambiguous initial PUT was not followed by a restore attempt"
        assert st.NA.same(declared[scalar], c.live[scalar]), \
            "the restore after an ambiguous PUT did not return the declared value"
        assert sa.flipped == [scalar]
        assert not os.listdir(note_dir), "restore note remained after the guarded restore succeeded"

    with tempfile.TemporaryDirectory() as note_dir:
        c = _FakeOptionClient(live, statuses=["https://newapi-stg.woowtech.io",
                                               "https://newapi-stg.woowtech.io",
                                               "https://newapi.woowtech.io"])
        sa = st.SettingsAdmin(c, target="stg", note_dir=note_dir, **quiet)
        try:
            with sa.temporary(scalar, flip_to):
                pass
        except st.SettingsRefused:
            pass
        else:
            raise AssertionError("flipped after the staging identity changed before the first PUT")
        assert not c.puts and not sa.flipped, "a PUT or flip record was made after preflight refusal"
        assert not os.listdir(note_dir), "a restore note remained although no flip occurred"

    with tempfile.TemporaryDirectory() as note_dir:
        c = _FakeOptionClient(live, statuses=["https://newapi-stg.woowtech.io",
                                               "https://newapi-stg.woowtech.io",
                                               "https://newapi-stg.woowtech.io",
                                               "https://newapi.woowtech.io"])
        sa = st.SettingsAdmin(c, target="stg", note_dir=note_dir, **quiet)
        try:
            with sa.temporary(scalar, flip_to):
                pass
        except AssertionError as e:
            assert "RESTORE FAILED" in str(e), f"unexpected restore failure: {e}"
        else:
            raise AssertionError("restored after the staging identity changed")
        assert len(c.puts) == 1, "a second PUT went out after the staging identity changed"
        assert os.listdir(note_dir), "restore note was removed despite a refused restore"


def check_report():
    p = lambda o, partial=None: {"id": "C01", "outcome": o, "partial": partial}  # noqa: E731
    assert report.id_status([p("pass"), p("skip")]) == "partial", "pass + skip must be partial"
    assert report.id_status([p("skip"), p("pass")]) == "partial", "order must not matter"
    assert report.id_status([p("skip")]) == "skip" and report.id_status([]) == "missing"
    assert report.id_status([p("pass"), p("fail"), p("skip")]) == "fail"
    assert report.id_status([p("pass", "half")]) == "partial"
    # known_partial: an id documented in KNOWN_PARTIAL (the list may be empty;
    # plant one entry for the check and take it out again)
    planted = "F06" not in KNOWN_PARTIAL
    KNOWN_PARTIAL.setdefault("F06", "selfcheck: a documented partial")
    try:
        tests = {"a": dict(p("pass"), id="F06", partial=KNOWN_PARTIAL["F06"]), "b": dict(p("pass"), id="C01")}
        ids, summary = report.aggregate(tests)
    finally:
        if planted:
            KNOWN_PARTIAL.pop("F06")
    assert ids["F06"]["status"] == "known_partial" and ids["C01"]["status"] == "pass"
    assert summary["missing"] == len(CONTRACT_IDS) - 2
    ids, _ = report.aggregate({"a": dict(p("pass"), id="F07", partial="not documented")})
    assert ids["F07"]["status"] == "partial", "an undocumented partial must stay partial (closes the gate)"
    run1 = {"schema": 2, "env": {"declared": {"x": 1}}, "tests": {"t1": dict(p("skip"), id="C23"),
                                                                  "t2": dict(p("pass"), id="C23")}}
    run2 = {"schema": 2, "env": {"declared": {"x": 1}}, "tests": {"t1": dict(p("pass"), id="C23")}}
    merged = report.merge([run1, run2])
    assert merged["ids"]["C23"]["status"] == "pass", "a staged pass must fill the main run's skip"
    run3 = {"schema": 2, "env": {"declared": {"x": 2}}, "tests": {}}
    try:
        report.merge([run1, run3])
    except ValueError:
        pass
    else:
        raise AssertionError("merged runs against different images")
    pins = report.pins()
    assert pins["newapi"]["tag"] and pins["newapi"]["digest"].startswith("sha256:"), "chart newapi pin"
    assert re.fullmatch(r"[0-9a-f]{40}", pins["proxy"]["tag"] or ""), "stg proxy pin"


def check_committed_reports():
    if not os.path.isdir(REPORTS):
        return
    pins = report.pins()
    for name in sorted(os.listdir(REPORTS)):
        if not name.endswith(".json"):
            continue
        with open(os.path.join(REPORTS, name)) as f:
            rep = json.load(f)
        declared = (rep.get("env") or {}).get("declared")
        if declared == pins:
            problems = report.gate_problems(rep, pins)
            assert not problems, f"reports/{name}: {problems}"
        assert not scrub.residue(rep), f"reports/{name}: secret residue"


def check_free_trial_removed():
    """The F ids pin the free-trial removal (PROD-ALIGN D7 PR-1): the proxy's
    refusal is a known ``denied`` reason, the retired body-policy codes are
    gone, and no F test flips a setting or makes a free key through the proxy."""
    assert proxy_reasons.known("denied", proxy_reasons.FREE_GROUP_REMOVED), "denied/free_group_removed unknown"
    assert proxy_reasons.STATUS["denied"] == 403, "denied must stay 403 (not 5xx, not policy)"
    for gone in ("token_free_models", "token_free_quota"):
        assert not proxy_reasons.known("policy", gone), f"policy/{gone} left with the free trial"
    assert proxy_reasons.STATUS.get("attempt_unknown") == 503, "attempt_unknown (27363b67) missing"
    assert os.path.exists(os.path.join(FIXTURES, "proxy_denied_free_group_removed.json")), \
        "the denied/free_group_removed fixture is missing"
    path = os.path.join(HERE, "test_free_tier_f.py")
    with open(path) as f:
        tree = ast.parse(f.read(), filename="test_free_tier_f.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
            args = {a.arg for a in node.args.args}
            assert "settings_admin" not in args, f"{node.name} flips a setting (the F tests only read options now)"
        if isinstance(node, ast.Attribute) and node.attr in ("make_trial_key", "temporary", "temporary_json_member"):
            raise AssertionError(f"test_free_tier_f.py still calls {node.attr}")


#: F tests that make paid relays but must also run alone (``-m disruptive``,
#: ``-k test_f12``): they top up the F consumer and wait out its window first.
SELF_CONTAINED_PAID = ("test_f11_valkey_restart", "test_f12_redis_key_format")


def _top_level_calls(fn):
    """(line, col, dotted name) of the calls in ``fn``'s own body, nested defs skipped."""
    out, todo = [], list(fn.body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Call):
            f = node.func
            name = (f"{f.value.id}.{f.attr}" if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                    else f.id if isinstance(f, ast.Name) else "")
            out.append((node.lineno, node.col_offset, name))
        todo.extend(ast.iter_child_nodes(node))
    return sorted(out)


def check_paid_f_tests_self_contained():
    """D7 sandbox (2026-12-27): F11/F12 relied on F07 for the wallet and F12
    relayed right after F07's burst (429). Each must call ``fc.set_wallet`` and
    then ``fc.wait_full`` before its first paid relay."""
    with open(os.path.join(HERE, "test_free_tier_f.py")) as f:
        tree = ast.parse(f.read(), filename="test_free_tier_f.py")
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    for name in SELF_CONTAINED_PAID:
        fn = fns.get(name)
        assert fn is not None, f"{name} is missing"
        nested = {n.name for n in fn.body if isinstance(n, ast.FunctionDef)}
        calls = _top_level_calls(fn)

        def first(pred, calls=calls):
            return next((pos[:2] for pos in calls if pred(pos[2])), None)

        relay_at = first(lambda c: c == "relay.chat" or c in nested)
        wallet_at = first(lambda c: c == "fc.set_wallet")
        wait_at = first(lambda c: c == "fc.wait_full")
        assert relay_at, f"{name} makes no paid relay"
        assert wallet_at and wallet_at < relay_at, f"{name}: fc.set_wallet must come before the first paid relay"
        assert wait_at and wallet_at < wait_at < relay_at, \
            f"{name}: fc.wait_full must come after the top-up and before the first paid relay"


CHECKS = (check_signing, check_scrub, check_fixtures, check_ids_complete, check_config, check_redaction,
          check_budget, check_jwt_resolves_after_pacing, check_settings_guard, check_report, check_committed_reports,
          check_free_trial_removed, check_paid_f_tests_self_contained)


def main():
    failures = []
    for check in CHECKS:
        try:
            check()
            print(f"ok   {check.__name__}")
        except AssertionError as e:
            failures.append((check.__name__, str(e)))
            print(f"FAIL {check.__name__}: {e}")
    if failures:
        print(f"\n{len(failures)} self-check(s) failed")
        return 1
    print(f"\nall {len(CHECKS)} self-checks passed; {len(ALL_IDS)} contract ids registered")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

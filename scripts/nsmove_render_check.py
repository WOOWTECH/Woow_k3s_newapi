#!/usr/bin/env python3
"""nsmove (New API release into the Odoo namespace) render contract.

Runs helm template for every combination the nsmove runbooks use and checks
the invariants DESIGN §3.4 / §4.1 / §15 B2 rely on. Standard library only
(CI has no PyYAML); documents are compared as text after dropping Secret
documents (their values are random per render) and `# Source:` comments.

  python3 scripts/nsmove_render_check.py [--base-ref REF]

Checks:
  1. {stg, prod} x {CUR (old ns), TGT (new ns)} x {base, dark, quiesce}
     x {with, without --skip-tests}: helm template exits 0.
  2. dark renders no newapi-cloudflared object; quiesce renders no
     newapi-cloudflared and no newapi-proxy object.
  3. Deployment/newapi-master is byte-identical across base/dark/quiesce of the
     same values file, and TGT's is identical to CUR's.
  4. deploy/nsmove-dark.yaml and deploy/nsmove-quiesce.yaml have no `backup`
     key (backup.suspend is refused by maintenance-guards.yaml).
  5. TGT renders the D1 proxy NetworkPolicy: ingress from exactly
     `podSelector: {}` on 8080/8081, reply mirror to `podSelector: {}`, and no
     namespaceSelector anywhere in it.
  6. newapi-secrets key names: 5 in base/dark, 4 in quiesce (no
     PROXY_VALKEY_PASSWORD; DESIGN §10.2 step 8). Key names only, never values.
  7. --base-ref REF: the existing deployments (new-api, new-api-stg,
     new-api-apporo, both private Token Plan relays) render byte-identically
     with the chart and deploy files at REF (git archive into a temp dir).
Exit 0 all good, 1 a check failed, 2 usage/tool error.
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DARK = "deploy/nsmove-dark.yaml"
QUIESCE = "deploy/nsmove-quiesce.yaml"
SETS = {
    "stg": [("CUR", "new-api-stg", "deploy/woow-k3s-stg.yaml"),
            ("TGT", "paas-stg-system", "deploy/woow-k3s-stg-paas.yaml")],
    "prod": [("CUR", "new-api", "deploy/woow-k3s.yaml"),
             ("TGT", "paas-system", "deploy/woow-k3s-paas.yaml")],
}
EXISTING = [
    ("newapi", "new-api", "deploy/woow-k3s.yaml"),
    ("newapi", "new-api-stg", "deploy/woow-k3s-stg.yaml"),
    ("newapi", "new-api-apporo", "deploy/apporo-k3s.yaml"),
    ("token-plan-relay-prod", "new-api-token-plan-prod", "deploy/token-plan-private-prod.yaml"),
    ("token-plan-relay-stg", "new-api-token-plan-stg", "deploy/token-plan-private-stg.yaml"),
]
SECRET_KEYS_FULL = {"SESSION_SECRET", "CRYPTO_SECRET", "POSTGRES_PASSWORD",
                    "REDIS_PASSWORD", "PROXY_VALKEY_PASSWORD"}

failures = []


def fail(msg):
    failures.append(msg)
    print("FAIL " + msg)


def helm(chart, release, ns, files, skip_tests):
    cmd = ["helm", "template", release, chart, "-n", ns]
    for f in files:
        cmd += ["-f", f]
    if skip_tests:
        cmd.append("--skip-tests")
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def docs(text):
    """{(kind, name): text without '# Source:' lines}; Secrets kept apart."""
    out, secrets = {}, {}
    for d in re.split(r"(?m)^---[ \t]*$", text):
        body = "\n".join(l for l in d.splitlines() if not l.startswith("# Source:")).strip()
        if not body:
            continue
        kinds = re.findall(r"(?m)^kind:[ \t]*(\S+)[ \t]*$", body)
        m = re.search(r"(?ms)^metadata:[ \t]*\n(?:[ \t]+.*\n)*?[ \t]{2}name:[ \t]*(\S+)", body + "\n")
        if len(kinds) != 1 or not m:
            raise SystemExit("unparseable document (kind/metadata.name)")
        key = (kinds[0], m.group(1).strip('"\''))
        if key in out or key in secrets:
            raise SystemExit("duplicate object %s/%s" % key)
        (secrets if kinds[0] == "Secret" else out)[key] = body
    return out, secrets


def secret_key_names(body):
    """Top-level data/stringData key names of one Secret document."""
    names, inside = set(), False
    for line in body.splitlines():
        if re.match(r"^(data|stringData):[ \t]*$", line):
            inside = True
            continue
        if inside:
            m = re.match(r"^  ([A-Za-z0-9_.-]+):", line)
            if m:
                names.add(m.group(1))
            elif line and not line.startswith(" "):
                inside = False
    return names


def without_secrets(text):
    return {k: v for k, v in docs(text)[0].items()}


def check_combinations():
    for env, pair in SETS.items():
        masters = {}
        for label, ns, f in pair:
            renders = {}
            for ov_name, ov in (("base", []), ("dark", [DARK]), ("quiesce", [QUIESCE])):
                for skip in (True, False):
                    rc, out, err = helm("./chart", "newapi", ns, [f] + ov, skip)
                    tag = "%s %s %s %s%s" % (env, label, ns, ov_name, " --skip-tests" if skip else "")
                    if rc != 0:
                        fail("render rc=%d: %s (%s)" % (rc, tag, err.strip().splitlines()[-1:] or ""))
                        continue
                    if skip:
                        renders[ov_name] = docs(out)
            if set(renders) != {"base", "dark", "quiesce"}:
                continue
            for ov_name, (objs, secrets) in renders.items():
                names = {n for (_, n) in objs}
                if ov_name in ("dark", "quiesce") and "newapi-cloudflared" in names:
                    fail("%s %s %s renders newapi-cloudflared" % (env, label, ov_name))
                if ov_name == "quiesce" and "newapi-proxy" in names:
                    fail("%s %s quiesce renders a newapi-proxy object" % (env, label))
                keys = secret_key_names(secrets.get(("Secret", "newapi-secrets"), ""))
                want = SECRET_KEYS_FULL - ({"PROXY_VALKEY_PASSWORD"} if ov_name == "quiesce" else set())
                if keys != want:
                    fail("%s %s %s newapi-secrets has %d keys, want %d" % (env, label, ov_name, len(keys), len(want)))
            base_master = renders["base"][0].get(("Deployment", "newapi-master"))
            if base_master is None:
                fail("%s %s renders no Deployment/newapi-master" % (env, label))
                continue
            for ov_name in ("dark", "quiesce"):
                if renders[ov_name][0].get(("Deployment", "newapi-master")) != base_master:
                    fail("%s %s %s changes Deployment/newapi-master" % (env, label, ov_name))
            masters[label] = base_master
            if label == "TGT":
                check_d1(env, renders["base"][0].get(("NetworkPolicy", "newapi-proxy"), ""))
        if len(masters) == 2 and masters["CUR"] != masters["TGT"]:
            fail("%s TGT Deployment/newapi-master differs from CUR" % env)
        print("ok   %s combinations checked" % env)


def check_d1(env, np):
    if not np:
        fail("%s TGT renders no NetworkPolicy/newapi-proxy" % env)
        return
    if "namespaceSelector" in np:
        fail("%s TGT newapi-proxy NP still has a namespaceSelector" % env)
    ing = np.split("\n  egress:")[0]
    if not re.search(r"(?m)^  ingress:\n    - from:\n        # [^\n]*\n        - podSelector: \{\}\n      ports:\n"
                     r"        - \{ protocol: TCP, port: 8080 \}\n        - \{ protocol: TCP, port: 8081 \}\Z", ing):
        fail("%s TGT newapi-proxy NP ingress is not exactly podSelector: {} on 8080/8081" % env)
    if not re.search(r"(?m)^    - to:\n        - podSelector: \{\}\n      ports:\n        - \{ protocol: TCP, port: 32768, endPort: 60999 \}", np):
        fail("%s TGT newapi-proxy NP reply mirror is not podSelector: {}" % env)


def check_overlays():
    for f in (DARK, QUIESCE):
        text = open(os.path.join(ROOT, f), encoding="utf-8").read()
        if re.search(r"(?m)^\s*backup\s*:", text):
            fail("%s has a backup key" % f)
        if re.search(r"(?m)^\s*encryptedBackup\s*:", text):
            fail("%s touches encryptedBackup" % f)
    print("ok   overlays have no backup key")


def check_base(ref):
    with tempfile.TemporaryDirectory() as tmp:
        arch = subprocess.run(["git", "archive", ref, "chart", "deploy"], cwd=ROOT, capture_output=True)
        if arch.returncode != 0:
            raise SystemExit("git archive %s failed" % ref)
        subprocess.run(["tar", "-x", "-C", tmp], input=arch.stdout, check=True)
        for rel, ns, f in EXISTING:
            rc1, new, _ = helm("./chart", rel, ns, [f], False)
            rc2, old, _ = helm(os.path.join(tmp, "chart"), rel, ns, [os.path.join(tmp, f)], False)
            if rc1 or rc2:
                fail("existing render failed: %s (head rc=%d, %s rc=%d)" % (f, rc1, ref, rc2))
                continue
            a, b = without_secrets(old), without_secrets(new)
            if a != b:
                changed = sorted("%s/%s" % k for k in set(a) | set(b) if a.get(k) != b.get(k))
                fail("%s render differs from %s: %s" % (f, ref, ", ".join(changed)))
            else:
                print("ok   %s unchanged against %s" % (f, ref))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-ref")
    a = ap.parse_args()
    try:
        check_overlays()
        check_combinations()
        if a.base_ref:
            check_base(a.base_ref)
    except SystemExit as e:
        print("ERROR %s" % e)
        return 2
    except Exception as e:  # noqa: BLE001
        print("ERROR %s" % type(e).__name__)
        return 2
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

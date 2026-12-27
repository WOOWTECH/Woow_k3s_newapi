"""Build new-api pricing (ratio 1 = US$2 per 1M tokens) from LiteLLM svc203 costs.
Model ratio = LiteLLM cost (no markup); markup goes on group ratios later.

Usage: build_pricing.py deploy/pricing/litellm-models-YYYYMMDD.json deploy/pricing/pricing-plan.json

API models whose LiteLLM input cost is 0 (OpenRouter ":free" and the like)
are left out of "api" and listed under "unpriced": with
quota_setting.enable_free_model_pre_consume false, new-api bills ModelRatio 0
as a free model for everyone in any group (relay/helper/price.go), outside the
PaaS meter. To sell one, give it a nonzero price here first (an owner
decision); verify-settings refuses a paid group serving a model with ratio 0.

The self-hosted Qwen models (RETIRED) served only the free trial, which was
removed (PROD-ALIGN D; production P7 2026-12-26 took group free out of
new-api, P8 2026-12-27 their ratios, P9 the disabled channel): they are left
out of the plan entirely, so no channel spec can serve them and
apply-pricing never writes their ratios back (it leaves models outside the
plan alone).

"member" holds the member-six short names (PROD-ALIGN B; Odoo profile
member-six-20261222-v1). They are not LiteLLM svc203 model names: the
short-name channel maps each to its apikey-<name> deployment, so their ratios
are fixed here (cost x 1.24 markup; GroupRatio.default is 1), copied from the
final table newapi_ratios.json "api_key" (874cad4d, coordination 2026-12-27
10:22 Q12) and equal to staging. Only the four that production serves.
"""
import json, sys
models = json.load(open(sys.argv[1]))
by = {m["name"]: m for m in models}
SUB = ("chatgpt/", "toypark1234/", "apporo/")
RETIRED = {"qwen3-4b-aicoder", "qwen3-4b-cluster1"}  # free-trial only; trial removed
# short name: (ModelRatio, CompletionRatio, CacheRatio)
MEMBER = {
    "opus": (2.48, 5, 0.05),
    "sonnet": (1.24, 5, 0.05),
    "deepseek-pro": (0.8184, 3, 1),
    "deepseek-flash": (0.186, 4, 1),
}
MEMBER_SOURCE = "member-six short name; newapi_ratios.json api_key (cost x 1.24), PROD-ALIGN B3"
api, internal, unpriced = [], [], []
ratio, comp, cache, src = {}, {}, {}, {}
def setp(name, i, o, cr, origin):
    i = i or 0.0; o = o or 0.0
    ratio[name] = round(i * 1e6 / 2, 6)
    comp[name] = round(o / i, 6) if i else 1
    if cr and i:
        cache[name] = round(cr / i, 6)
    src[name] = origin
for m in models:
    n = m["name"]
    if n.startswith(SUB):
        internal.append(n)
        base = n.split("/", 1)[1]
        eq = by.get("openai/" + base) or by["openai/gpt-6-sol"]
        setp(n, eq["in"], eq["out"], eq["cache_read"], "subscription; priced as " + eq["name"])
    elif n in RETIRED:
        continue
    elif not m["in"]:
        unpriced.append(n)
        src[n] = "LiteLLM cost 0: not sold (ratio 0 would be free for everyone)"
    else:
        api.append(n)
        setp(n, m["in"], m["out"], m["cache_read"], "LiteLLM cost")
for n, (r, c, cr) in MEMBER.items():
    assert n not in by and n not in ratio, f"{n}: a short name must not be a LiteLLM model name"
    ratio[n], comp[n], cache[n], src[n] = r, c, cr, MEMBER_SOURCE
json.dump({"api": sorted(api), "member": sorted(MEMBER), "internal": sorted(internal), "unpriced": sorted(unpriced),
           "ModelRatio": ratio, "CompletionRatio": comp, "CacheRatio": cache, "source": src},
          open(sys.argv[2], "w"), ensure_ascii=False, indent=1)
print(len(api), "api", len(MEMBER), "member", len(internal), "internal", len(unpriced), "unpriced")

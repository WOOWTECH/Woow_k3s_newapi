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
"""
import json, sys
models = json.load(open(sys.argv[1]))
by = {m["name"]: m for m in models}
SUB = ("chatgpt/", "toypark1234/", "apporo/")
RETIRED = {"qwen3-4b-aicoder", "qwen3-4b-cluster1"}  # free-trial only; trial removed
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
json.dump({"api": sorted(api), "internal": sorted(internal), "unpriced": sorted(unpriced),
           "ModelRatio": ratio, "CompletionRatio": comp, "CacheRatio": cache, "source": src},
          open(sys.argv[2], "w"), ensure_ascii=False, indent=1)
print(len(api), "api", len(internal), "internal", len(unpriced), "unpriced")

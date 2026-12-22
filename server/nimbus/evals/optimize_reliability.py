"""Case reliability/overlap/cost for Optimize (#116). CLI/UI/API share this core."""

import re as _re
def _redact(v):
    if isinstance(v,dict):
        return {k:("[redacted]" if _re.search(r"api[_-]?key|authorization|password|secret|token",str(k),_re.I) else _redact(x)) for k,x in v.items()}
    if isinstance(v,list): return [_redact(x) for x in v]
    if isinstance(v,str):
        v=_re.sub(r"(?i)(api[_-]?key|authorization|password|secret|token)\s*[:=]\s*\S+",r"\1=[redacted]",v)
        return _re.sub(r"(?i)bearer\s+\S+","Bearer [redacted]",v)
    return v

VALID={"passed","failed"}
def _rate(n,d): return {"passed":n,"denominator":d,"rate":(n/d if d else None)}
def summarize_case_reliability(comparisons,*,cases,sort_by="id",descending=False,viewer_user=None):
    cases=[dict(c) for c in cases]; ids=[c["id"] for c in cases]
    comps=[]; exclusions=[]
    for comp in comparisons:
        owner=comp.get("user") or (comp.get("config") or {}).get("user")
        if viewer_user is not None and owner is not None and owner!=viewer_user:
            exclusions.append({"evaluation_id":None,"reason":"restricted"}); continue
        comps.append(comp)
    def outcome(comp,side,cid): return ((comp.get(side) or {}).get(cid))
    def catches(comp,cid): return outcome(comp,"reference",cid)=="passed" and outcome(comp,"candidate",cid)=="failed"
    rows=[]
    for c in cases:
        cid=c["id"]; paired=[x for x in comps if outcome(x,"reference",cid) in VALID and outcome(x,"candidate",cid) in VALID]
        ref=[x for x in comps if outcome(x,"reference",cid) in VALID]
        cand=[x for x in comps if outcome(x,"candidate",cid) in VALID]
        caught=[x["id"] for x in comps if catches(x,cid)]
        unique=[x["id"] for x in comps if catches(x,cid) and sum(catches(x,o) for o in ids)==1]
        costs=[]; durs=[]; missing_cost=0
        for x in comps:
            u=(x.get("usage") or {}).get(cid)
            if not u or u.get("cost_usd") is None: missing_cost+=1
            else: costs.append(float(u["cost_usd"]))
            if u and u.get("duration_s") is not None: durs.append(float(u["duration_s"]))
        disagreements=0; repeat_obs=0
        for x in comps:
            reps=((x.get("repeats") or {}).get(cid) or {})
            for side in ("reference","candidate"):
                vals=[v for v in reps.get(side,[]) if v in VALID]
                if len(vals)>1:
                    repeat_obs+=1
                    if len(set(vals))>1: disagreements+=1
        patterns={}
        for x in comps:
            reason=((x.get("failure_reasons") or {}).get(cid))
            if reason and outcome(x,"candidate",cid)=="failed":
                key=_redact(str(reason)).strip().lower()
                patterns.setdefault(key,[]).append(x["id"])
        rp=_rate(sum(outcome(x,"reference",cid)=="passed" for x in ref),len(ref))
        cp=_rate(sum(outcome(x,"candidate",cid)=="passed" for x in cand),len(cand))
        rows.append({"id":cid,"tags":list(c.get("tags") or ([c["category"]] if c.get("category") else [])),
          "critical":bool(c.get("critical")),"evidence":{"comparisons":len(comps),"paired":len(paired),
          "reference":len(ref),"candidate":len(cand),
          "errors":sum(outcome(x,s,cid) in ("error","judge_error") for x in comps for s in ("reference","candidate")),
          "missing":sum(outcome(x,s,cid) is None for x in comps for s in ("reference","candidate")),
          "low_evidence":len(paired)<3},
          "pass_rate":{"reference":rp,"candidate":cp},
          "arm_difference":(cp["rate"]-rp["rate"] if rp["rate"] is not None and cp["rate"] is not None else None),
          "repeat_disagreement":{"disagreements":disagreements,"observations":repeat_obs,
            "rate":(disagreements/repeat_obs if repeat_obs else None)},
          "cost":{"total":(sum(costs) if costs else None),"mean":(sum(costs)/len(costs) if costs else None),
            "denominator":len(costs),"missing":missing_cost},
          "duration":{"total":(sum(durs) if durs else None),"mean":(sum(durs)/len(durs) if durs else None),
            "denominator":len(durs),"missing":len(comps)-len(durs)},
          "regressions":{"caught":len(caught),"unique":len(unique),"comparison_ids":caught,"unique_comparison_ids":unique},
          "failure_patterns":[{"pattern":k,"count":len(v),"comparison_ids":v} for k,v in sorted(patterns.items())]})
    overlap=[]
    for i,a in enumerate(ids):
        for b in ids[i+1:]:
            shared=[x for x in comps if all(outcome(x,s,c) in VALID for s in ("reference","candidate") for c in (a,b))]
            both=sum(catches(x,a) and catches(x,b) for x in shared)
            only_a=sum(catches(x,a) and not catches(x,b) for x in shared)
            only_b=sum(catches(x,b) and not catches(x,a) for x in shared)
            union=both+only_a+only_b
            overlap.append({"left":a,"right":b,"shared_denominator":len(shared),"both_caught":both,
              "only_left":only_a,"only_right":only_b,"jaccard":(both/union if union else None)})
    regression_ids=[x["id"] for x in comps if any(catches(x,c) for c in ids)]
    keymap={"id":lambda r:r["id"],"candidate_pass_rate":lambda r:(r["pass_rate"]["candidate"]["rate"] is None,r["pass_rate"]["candidate"]["rate"] or 0),
      "regressions_caught":lambda r:r["regressions"]["caught"],"cost_mean":lambda r:(r["cost"]["mean"] is None,r["cost"]["mean"] or 0),
      "evidence":lambda r:r["evidence"]["paired"]}
    if sort_by not in keymap: raise ValueError(f"unknown sort_by {sort_by}")
    rows.sort(key=lambda r:(keymap[sort_by](r),r["id"]),reverse=descending)
    return {"cases":rows,"overlap":overlap,"exclusions":exclusions,"sort":{"by":sort_by,"descending":descending},
      "totals":{"comparisons":len(comps),"regressions":len(regression_ids),"regression_ids":regression_ids,
      "detected_by_any":len(regression_ids)}}

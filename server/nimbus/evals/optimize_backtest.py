"""Chronological backtest (#118). Historical results are estimates."""

import re as _re
def _redact(v):
    if isinstance(v,dict):
        return {k:("[redacted]" if _re.search(r"api[_-]?key|authorization|password|secret|token",str(k),_re.I) else _redact(x)) for k,x in v.items()}
    if isinstance(v,list): return [_redact(x) for x in v]
    if isinstance(v,str):
        v=_re.sub(r"(?i)(api[_-]?key|authorization|password|secret|token)\s*[:=]\s*\S+",r"\1=[redacted]",v)
        return _re.sub(r"(?i)bearer\s+\S+","Bearer [redacted]",v)
    return v

def _catches(comp,cid):
    return (comp.get("reference") or {}).get(cid)=="passed" and (comp.get("candidate") or {}).get(cid)=="failed"
def _is_regression(comp,ids): return any(_catches(comp,c) for c in ids)
def _select(cases,training,*,max_cases=None,max_cost_usd=None,max_runtime_s=None,pinned_ids=(),required_tags=()):
    cand={c["id"]:c for c in cases}; ids=list(cand)
    det={i:{x["id"] for x in training if _catches(x,i)} for i in ids}
    reasons=[]
    for p in pinned_ids:
        if p not in cand: reasons.append({"code":"unknown_pin","case_id":p})
        elif max_cost_usd is not None and cand[p].get("cost_usd") is None: reasons.append({"code":"unknown_cost_pin","case_id":p})
    for t in required_tags:
        if not any(t in (c.get("tags") or []) for c in cases): reasons.append({"code":"uncoverable_tag","tag":t})
    def known(sel,key): return sum(cand[i].get(key) or 0 for i in sel)
    def can(sel,i):
        if max_cases is not None and len(sel)+1>max_cases: return False
        if max_cost_usd is not None and (cand[i].get("cost_usd") is None or known(sel,"cost_usd")+cand[i]["cost_usd"]>max_cost_usd+1e-9): return False
        if max_runtime_s is not None and (cand[i].get("runtime_s") is None or known(sel,"runtime_s")+cand[i]["runtime_s"]>max_runtime_s+1e-9): return False
        return True
    if not reasons:
        sel=list(pinned_ids)
        if (max_cases is not None and len(sel)>max_cases) or (max_cost_usd is not None and known(sel,"cost_usd")>max_cost_usd+1e-9) or (max_runtime_s is not None and known(sel,"runtime_s")>max_runtime_s+1e-9):
            reasons.append({"code":"pins_exceed_budget"})
    if reasons: return {"feasible":False,"selected_ids":[],"reasons":reasons}
    sel=list(pinned_ids)
    covered=set().union(*[set(cand[i].get("tags") or []) for i in sel]) if sel else set()
    while set(required_tags)-covered:
        unc=set(required_tags)-covered
        opts=[i for i in ids if i not in sel and set(cand[i].get("tags") or [])&unc and can(sel,i)]
        if not opts: return {"feasible":False,"selected_ids":[],"reasons":[{"code":"required_coverage_infeasible","tags":sorted(unc)}]}
        opts.sort(key=lambda i:(-len(set(cand[i].get("tags") or [])&unc),-len(det[i]),
          cand[i].get("cost_usd") if cand[i].get("cost_usd") is not None else float("inf"),i))
        sel.append(opts[0]); covered|=set(cand[opts[0]].get("tags") or [])
    while True:
        detected=set().union(*[det[i] for i in sel]) if sel else set()
        opts=[i for i in ids if i not in sel and can(sel,i) and det[i]-detected]
        if not opts: break
        opts.sort(key=lambda i:(-len(det[i]-detected),
          cand[i].get("cost_usd") if cand[i].get("cost_usd") is not None else float("inf"),
          cand[i].get("runtime_s") if cand[i].get("runtime_s") is not None else float("inf"),i))
        sel.append(opts[0])
    costs=[cand[i].get("cost_usd") for i in sel]; runs=[cand[i].get("runtime_s") for i in sel]
    return {"feasible":True,"selected_ids":sel,"reasons":[],
      "totals":{"case_count":len(sel),"cost_usd":(sum(costs) if all(v is not None for v in costs) else None),
      "unknown_cost_count":sum(v is None for v in costs),
      "runtime_s":(sum(runs) if all(v is not None for v in runs) else None),
      "training_detections":len(set().union(*[det[i] for i in sel])) if sel else 0}}
def _split(comparisons,split_at,viewer_user=None):
    training=[]; held=[]; exclusions=[]
    for comp in comparisons:
        owner=comp.get("user") or (comp.get("config") or {}).get("user")
        if viewer_user is not None and owner is not None and owner!=viewer_user:
            exclusions.append({"evaluation_id":None,"reason":"restricted","link":None}); continue
        (training if str(comp.get("ts"))<str(split_at) else held).append(comp)
    training.sort(key=lambda x:(str(x.get("ts")),x["id"])); held.sort(key=lambda x:(str(x.get("ts")),x["id"]))
    return training,held,exclusions
def _side(comps):
    dates=[str(x.get("ts")) for x in comps]
    return {"count":len(comps),"comparison_ids":[x["id"] for x in comps],
      "from":(min(dates) if dates else None),"to":(max(dates) if dates else None)}

def backtest_selection(comparisons,*,cases,split_at,max_cases=None,max_cost_usd=None,max_runtime_s=None,
                       pinned_ids=(),required_tags=(),viewer_user=None):
    ids=[c["id"] for c in cases]
    training,held,exclusions=_split(comparisons,split_at,viewer_user)
    for side,comps in (("training",training),("heldout",held)):
        for comp in comps:
            if not any((comp.get(s) or {}).get(c) in ("passed","failed") for s in ("reference","candidate") for c in ids):
                exclusions.append({"evaluation_id":comp["id"],"reason":"no_paired_outcomes","side":side,
                  "link":f"evaluations/{comp['id']}"})
    base={"split_at":str(split_at),"training":_side(training),"heldout":_side(held),
      "label":"historical estimate","is_estimate":True,"exclusions":_redact(exclusions),
      "constraints":{"max_cases":max_cases,"max_cost_usd":max_cost_usd,"max_runtime_s":max_runtime_s,
        "pinned_ids":list(pinned_ids),"required_tags":list(required_tags)}}
    if not training or not held:
        return {**base,"feasible":False,"selection":{"feasible":False,"selected_ids":[]},
          "reasons":[{"code":"insufficient_history","message":"need training and held-out comparisons"}],
          "heldout_results":{"regressions_total":0,"detected":0,"missed":0,"detection_rate":None,
            "missed_comparison_ids":[],"detected_comparison_ids":[]}}
    selection=_select(cases,training,max_cases=max_cases,max_cost_usd=max_cost_usd,
      max_runtime_s=max_runtime_s,pinned_ids=pinned_ids,required_tags=required_tags)
    sel=selection["selected_ids"]
    regs=[x for x in held if _is_regression(x,ids)]
    detected=[x["id"] for x in regs if any(_catches(x,c) for c in sel)]
    missed=[x["id"] for x in regs if x["id"] not in detected]
    return {**base,"feasible":selection["feasible"],"selection":selection,
      "reasons":selection.get("reasons",[]),
      "heldout_results":{"regressions_total":len(regs),"detected":len(detected),"missed":len(missed),
        "detection_rate":(len(detected)/len(regs) if regs else None),
        "detected_comparison_ids":detected,"missed_comparison_ids":missed,
        "missed_links":[{"evaluation_id":i,"link":f"evaluations/{i}"} for i in missed]}}

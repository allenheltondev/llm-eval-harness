"""Export smoke suite + drift recheck (#120). CLI: nimbus optimize export / nimbus optimize recheck."""

import re as _re
def _redact(v):
    if isinstance(v,dict):
        return {k:("[redacted]" if _re.search(r"api[_-]?key|authorization|password|secret|token",str(k),_re.I) else _redact(x)) for k,x in v.items()}
    if isinstance(v,list): return [_redact(x) for x in v]
    if isinstance(v,str):
        v=_re.sub(r"(?i)(api[_-]?key|authorization|password|secret|token)\s*[:=]\s*\S+",r"\1=[redacted]",v)
        return _re.sub(r"(?i)bearer\s+\S+","Bearer [redacted]",v)
    return v

import copy, hashlib, json
class OptimizeExportError(ValueError):
    def __init__(self,code,message): super().__init__(message); self.code=code
def _fingerprint(obj):
    return hashlib.sha256(json.dumps(obj,sort_keys=True,default=str).encode()).hexdigest()
def _case_tags(c): return list(c.get("tags") or ([c["category"]] if c.get("category") else []))
def export_smoke_suite(source_suite,selected_ids,*,constraints=None,created_at=None,source_evaluation_ids=None):
    if not isinstance(source_suite,dict) or not source_suite.get("name") or not isinstance(source_suite.get("cases"),list):
        raise OptimizeExportError("malformed_suite","source suite needs name and cases list")
    by_id={}
    for c in source_suite["cases"]:
        if not isinstance(c,dict) or not c.get("id"): raise OptimizeExportError("malformed_suite","every case needs an id")
        by_id[c["id"]]=c
    selected=list(dict.fromkeys(selected_ids))
    unknown=[i for i in selected if i not in by_id]
    if unknown: raise OptimizeExportError("unknown_case",f"selected cases not in source: {unknown}")
    if not selected: raise OptimizeExportError("empty_selection","select at least one case")
    suite=_redact(copy.deepcopy(source_suite))
    suite["cases"]=[copy.deepcopy(by_id[i]) for i in by_id if i in selected]
    suite["cases"]=_redact(suite["cases"])
    if not suite["name"].endswith("-smoke"): suite["name"]=suite["name"]+"-smoke"
    ordered=[c["id"] for c in suite["cases"]]
    report={"version":1,"kind":"nimbus-optimization-report","created_at":created_at,
      "source":{"name":source_suite["name"],"fingerprint":_fingerprint(source_suite),
        "case_fingerprints":{i:_fingerprint(by_id[i]) for i in ordered}},
      "selected_case_ids":ordered,
      "covered_tags":sorted({t for i in ordered for t in _case_tags(by_id[i])}),
      "constraints":_redact(copy.deepcopy(constraints or {})),
      "source_evaluation_ids":list(source_evaluation_ids or [])}
    return {"suite":suite,"report":report}
def recheck_optimization_report(report,current_suite,*,new_comparisons=(),required_tags=None):
    if not isinstance(report,dict) or report.get("kind")!="nimbus-optimization-report" \
       or not isinstance(report.get("selected_case_ids"),list) or not isinstance(report.get("source"),dict):
        raise OptimizeExportError("malformed_report","not a versioned optimization report")
    if report.get("version")!=1:
        raise OptimizeExportError("unsupported_report_version",f"unsupported report version {report.get('version')}")
    if not isinstance(current_suite,dict) or not isinstance(current_suite.get("cases"),list):
        raise OptimizeExportError("malformed_suite","current suite needs cases list")
    by_id={c["id"]:c for c in current_suite["cases"] if isinstance(c,dict) and c.get("id")}
    selected=report["selected_case_ids"]
    missing=[i for i in selected if i not in by_id]
    fps=(report["source"].get("case_fingerprints") or {})
    changed=[i for i in selected if i in by_id and fps.get(i) and fps[i]!=_fingerprint(by_id[i])]
    req=list(required_tags if required_tags is not None else (report.get("constraints") or {}).get("required_tags") or [])
    covered={t for i in selected if i in by_id for t in _case_tags(by_id[i])}
    lost=[t for t in req if t not in covered]
    present=[i for i in selected if i in by_id]
    newly=[]
    for comp in new_comparisons:
        ids=list(by_id)
        regression=any((comp.get("reference") or {}).get(c)=="passed" and (comp.get("candidate") or {}).get(c)=="failed" for c in ids)
        caught=any((comp.get("reference") or {}).get(c)=="passed" and (comp.get("candidate") or {}).get(c)=="failed" for c in present)
        if regression and not caught: newly.append(comp["id"])
    missing_source=not report["source"].get("name") or not report["source"].get("fingerprint")
    stale=bool(missing or changed or lost or newly or missing_source)
    reasons=[]
    if missing: reasons.append("missing_cases")
    if changed: reasons.append("changed_cases")
    if lost: reasons.append("lost_tag_coverage")
    if newly: reasons.append("newly_missed_regressions")
    if missing_source: reasons.append("missing_source_configuration")
    return {"stale":stale,"refresh_offered":stale,"reasons":reasons,
      "drift":{"changed_cases":changed,"missing_cases":missing,"lost_tag_coverage":lost,
        "newly_missed_regressions":newly,"missing_source_configuration":missing_source},
      "selected_case_ids":list(selected)}
def cli_optimize_export(source_suite,selected_ids,**kw): return export_smoke_suite(source_suite,selected_ids,**kw)
def cli_optimize_recheck(report,current_suite,**kw): return recheck_optimization_report(report,current_suite,**kw)

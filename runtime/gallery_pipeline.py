"""Pipeline/settings/health MCP surface for Photo Intelligence.
Author: @dvkrum
"""
from __future__ import annotations
import json,math,os,time
from pathlib import Path
from typing import Any
from photo_config import STATE_DIR
from photo_settings import effective,load,update,PROFILES

def _valid_time(value:Any,now:float)->float:
    if isinstance(value,bool):
        return 0.0
    try:
        stamp=float(value)
    except (TypeError,ValueError,OverflowError):
        return 0.0
    return stamp if math.isfinite(stamp) and 0 < stamp <= now else 0.0

def checkpoint_time(payload:dict[str,Any],now:float)->float:
    """Return zero when the saved progress time cannot be trusted."""
    return _valid_time(payload.get("coverage_updated_at"),now)

def coverage_stale(payload:dict[str,Any],now:float)->bool:
    """A running stage can advance between two bounded progress reads."""
    stamp=checkpoint_time(payload,now)
    if not stamp or now-stamp>120 or payload.get("coverage_stale") is True or payload.get("coverage_refresh_error"):
        return True
    if payload.get("state")=="RUNNING" and payload.get("phase"):
        heartbeat=_valid_time(payload.get("timestamp"),now)
        return not heartbeat or heartbeat>stamp
    return False

def pipeline_view(payload:dict[str,Any],now:float)->dict[str,Any]:
    """Describe the stored checkpoint without rewriting the scheduler's state."""
    p=payload.copy()
    stamp=checkpoint_time(p,now)
    p["coverage_updated_at"]=stamp or None
    p["coverage_age_seconds"]=round(now-stamp,1) if stamp else None
    p["coverage_stale"]=coverage_stale(p,now)
    if p.get("state")=="COMPLETE" and p["coverage_stale"]:
        p["reported_state"]="COMPLETE"
        p["state"]="UNVERIFIED"
    return p

def _read(path:Path,default):
    try:
        value=json.loads(path.read_text())
        return value if isinstance(value,dict) else default
    except Exception:return default

def _atomic(path:Path,payload):
    tmp=path.with_name("."+path.name+".tmp");tmp.write_text(json.dumps(payload,separators=(",",":"))+"\n");tmp.chmod(0o600);os.replace(tmp,path)

def install(g:dict[str,Any])->None:
    schema=g["_schema"];tools=g["TOOLS"];descriptions=g["DESCRIPTIONS"];readonly=g["READ_ONLY"]
    def settings_get(_):return {"ok":True,"settings":load(),"effective":effective(),"profiles":PROFILES}
    def settings_update(args):
        changes=args.get("changes")
        if not isinstance(changes,dict) or not changes:raise ValueError("changes object required")
        return {"ok":True,"effective":update(changes)}
    def pipeline_status(_):
        p=_read(STATE_DIR/"pipeline_status.json",{"ok":False,"state":"NOT_STARTED"})
        w=_read(STATE_DIR/"source_watcher_status.json",{"ok":False,"state":"NOT_STARTED"})
        return {"ok":True,"pipeline":pipeline_view(p,time.time()),"watcher":w}
    def metrics(_):return {"ok":True,"metrics":_read(STATE_DIR/"pipeline_metrics.json",{})}
    def reconcile(args):
        reason=str(args.get("reason","manual"))[:80]
        _atomic(STATE_DIR/"source_dirty.json",{"dirty":True,"timestamp":time.time(),"reason":"manual:"+reason,"path":""})
        return {"ok":True,"queued":True,"reason":reason}
    def health(_):
        pipe=_read(STATE_DIR/"pipeline_status.json",{});svc=_read(STATE_DIR/"service_status.json",{});watch=_read(STATE_DIR/"source_watcher_status.json",{})
        db=g["gallery_status"]({});src=tools["gallery_source_status"][1]({});sem=tools["gallery_semantic_status"][1]({})
        now=time.time();issues=[]
        if db.get("db_integrity")!="ok":issues.append("DATABASE_INTEGRITY")
        if not pipe or now-_valid_time(pipe.get("timestamp"),now)>120:issues.append("PIPELINE_STALE")
        if not svc or now-_valid_time(svc.get("timestamp"),now)>120:issues.append("SERVICE_STALE")
        if pipe.get("state")=="COMPLETE" and coverage_stale(pipe,now):
            issues.append("COVERAGE_STALE")
        if svc and pipe and svc.get("state") in {"RUNNING","DEGRADED"} and (pipe.get("pid") or pipe.get("state")=="RUNNING"):
            # A new service may spawn a child that immediately exits because an
            # orphan from the *same* release still holds the scheduler lock.
            # An advancing old worker heartbeat alone is not proof of service
            # ownership. Diagnose only; never signal or reap an unverified PID.
            try:
                expected=Path(__file__).resolve().parent/"pipeline_scheduler.py"
                child=svc["children"]["pipeline"]
                managed_pid=int(child["pid"])
                status_pid=int(pipe["pid"])
                lock_pid=int((STATE_DIR/"pipeline_scheduler.pid").read_text().strip())
                argv=[v.decode(errors="replace") for v in
                      (Path("/proc")/str(status_pid)/"cmdline").read_bytes().split(bytes([0])) if v]
                owns=(child.get("running") is True and managed_pid==status_pid==lock_pid
                      and len(argv)>=2 and Path(argv[1]).resolve()==expected.resolve())
                # The reported worker can still be alive after a supervisor
                # restart. Confirm parentage if the supervisor publishes its PID.
                if owns and "pid" in svc:
                    fields=(Path("/proc")/str(status_pid)/"stat").read_text().rsplit(") ",1)[1].split()
                    owns=fields[0]!="Z" and int(fields[1])==int(svc["pid"]) and int(fields[1])>1
                if not owns:issues.append("PIPELINE_OWNER_MISMATCH")
            except (OSError,ValueError,KeyError,TypeError,IndexError):
                issues.append("PIPELINE_OWNER_UNVERIFIED")
        if effective().get("watch_local") and (not watch or now-_valid_time(watch.get("timestamp"),now)>120):issues.append("WATCHER_STALE")
        if not sem.get("available"):issues.append("SEMANTIC_MODEL_UNAVAILABLE")
        deferred=src.get("deferred_sources",[])
        return {"ok":not any(x in issues for x in ("DATABASE_INTEGRITY","PIPELINE_STALE","SERVICE_STALE","PIPELINE_OWNER_MISMATCH","PIPELINE_OWNER_UNVERIFIED","COVERAGE_STALE")),"state":"HEALTHY" if not issues and not deferred else "DEGRADED" if issues or deferred else "HEALTHY","issues":issues,"deferred_sources":deferred,"database":db.get("db_integrity"),"pipeline":pipeline_view(pipe,now).get("state","NOT_STARTED"),"profile":effective()["profile"],"library":db.get("indexed",0),"timestamp":now}
    tools["gallery_settings_get"]=(schema(),settings_get)
    tools["gallery_settings_update"]=(schema({"changes":{"type":"object","additionalProperties":True}},["changes"]),settings_update)
    tools["gallery_pipeline_status"]=(schema(),pipeline_status)
    tools["gallery_pipeline_metrics"]=(schema(),metrics)
    tools["gallery_reconcile"]=(schema({"reason":{"type":"string","maxLength":80,"default":"manual"}}),reconcile)
    tools["gallery_health"]=(schema(),health)
    descriptions.update({
        "gallery_settings_get":"Read Photo Intelligence processing profile and runtime settings.",
        "gallery_settings_update":"Update Photo Intelligence processing profile/settings. Does not modify source photos.",
        "gallery_pipeline_status":"Read unified scheduler and source watcher status.",
        "gallery_pipeline_metrics":"Read aggregate per-stage processing metrics.",
        "gallery_reconcile":"Queue an immediate metadata reconciliation scan.",
        "gallery_health":"Read concise Photo Intelligence health, deferred sources and active profile."
    })
    readonly.update({"gallery_settings_get","gallery_pipeline_status","gallery_pipeline_metrics","gallery_health"})

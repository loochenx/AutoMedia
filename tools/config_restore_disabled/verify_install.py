"""READ-ONLY handoff gate for a separately authorized cold installation.

Uses the pinned NAS-local report from cold-build. No replace, restart, network,
provider, or SQLite writer. All proof values are non-secret file metadata/digests.
"""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from rehearse import Guard, need, file_digest, pack, parse, sha, stamp

KEYS=("Dev","Ino","UID","GID","Size","Mtime","Digest")

def identity(path):
    need(path.resolve()==path,"operator-noncanonical-path")
    for suffix in ("-wal","-shm","-journal"):
        need(not os.path.lexists(str(path)+suffix),"operator-sidecar-present")
    before=stamp(path)
    s=path.lstat()
    need(stat.S_IMODE(s.st_mode)==0o600,"operator-file-mode")
    d=file_digest(path)
    need(before==stamp(path),"operator-stale-file")
    for suffix in ("-wal","-shm","-journal"):
        need(not os.path.lexists(str(path)+suffix),"operator-sidecar-present")
    return dict(zip(KEYS,(s.st_dev,s.st_ino,s.st_uid,s.st_gid,s.st_size,s.st_mtime_ns,d)))

def docker_volume(cid):
    need(re.fullmatch(r"[0-9a-f]{64}",cid),"operator-container-id")
    template='{"ID":{{json .Id}},"Name":{{json .Name}},"Status":{{json .State.Status}},"Running":{{json .State.Running}},"Paused":{{json .State.Paused}},"Restarting":{{json .State.Restarting}},"PID":{{json .State.Pid}},"Mounts":{{json .Mounts}}}'
    p=subprocess.run(["docker","inspect","--type","container","--format",template,cid],capture_output=True,timeout=10)
    need(p.returncode==0 and len(p.stdout)<256*1024,"operator-container-inspect")
    v=parse(p.stdout)
    need(v["ID"]==cid and v["Name"]=="/automedia" and v["Status"]=="exited" and v["PID"]==0 and not any(v[k] for k in ("Running","Paused","Restarting")),"operator-container-not-stopped")
    data=[m for m in v["Mounts"] if m["Destination"]=="/data"]
    need(len(data)==1 and data[0]["Type"]=="bind" and data[0]["RW"] is True,"operator-mount-proof")
    return Path(data[0]["Source"])

def canonical_proof(container,anchor,old):
    # Match the Go struct order, not alphabetically sorted report JSON.
    return json.dumps({"Mount":{"Container":container,"VolumeAnchor":anchor},"Original":{k:old[k] for k in KEYS}},separators=(",",":")).encode()

def verify_ready(report, report_sha, ticket, scope_digest, selection_digest, *, volume_resolver=docker_volume, host=None):
    report=Path(report)
    need(report.is_absolute() and report.stat().st_mode&0o077==0 and report.parent.stat().st_mode&0o077==0,"operator-private-report")
    first=stamp(report)
    need(file_digest(report)==report_sha,"operator-report-digest")
    r=parse(report.read_bytes())
    need(first==stamp(report) and r["ticket"]==ticket and r["scopeDigest"]==scope_digest and r["selectionDigest"]==selection_digest,"operator-scope-approval")
    need(all(re.fullmatch(r"[0-9a-f]{64}",v) for v in (ticket,scope_digest,selection_digest,report_sha,r["candidateSHA"],r["targetSnapshotSHA"],r["targetProofDigest"])),"operator-proof-format")
    need(r["productionWrite"] is False and r["outputRetained"] is True and r["alreadyInstalled"] is False and r["recreatedDisabled"]==28 and r["replayWrites"]==0 and r["newActiveConfigurations"]==0
         and r["unchangedOtherContents"] is True and r["FK"]==r["integrity"]=="ok" and r["scope"]=={"telegram_channels":19,"external_sources":5,"operation_schedule":3,"inventory_schedule":1},"operator-report-invalid")
    container=r["containerId"]
    need(re.fullmatch(r"[0-9a-f]{64}",container),"operator-container-id")
    volume=volume_resolver(container)
    need(volume.is_absolute() and volume.resolve()==volume and volume.is_dir() and stat.S_IMODE(volume.stat().st_mode)==0o700,"operator-volume-invalid")
    host=Path("/etc/machine-id").read_bytes() if host is None else host
    anchor=sha(b"AutoMedia-independent-inventory-v1\x00"+host+b"v7:attached-canonical-volume:"+str(volume).encode())
    need(anchor==r["volumeAnchor"],"operator-volume-anchor")
    original=volume/"core.db"
    candidate=Path(r["candidatePath"])
    need(candidate.parent.parent==volume and candidate.name=="core.db.candidate" and candidate.parent.name.startswith(".am-disabled-install-") and candidate.parent.resolve()==candidate.parent and stat.S_IMODE(candidate.parent.stat().st_mode)==0o700,"operator-stage-invalid")
    old=identity(original)
    new=identity(candidate)
    need(old==r["targetIdentity"] and new==r["candidateIdentity"] and old["Digest"]==r["targetSnapshotSHA"] and new["Digest"]==r["candidateSHA"] and new["Digest"]!=old["Digest"] and new["Dev"]==old["Dev"] and new["Ino"]!=old["Ino"] and new["UID"]==old["UID"] and new["GID"]==old["GID"],"operator-stale-target-or-candidate")
    need(sha(canonical_proof(container,anchor,old))==r["targetProofDigest"],"operator-target-proof")
    need(volume_resolver(container)==volume and first==stamp(report),"operator-state-changed")
    return {"verified":True,"productionWrite":False,"target":str(original),"candidate":str(candidate),
            "targetIdentity":old,"candidateIdentity":new,"scopeDigest":scope_digest,"ticket":ticket,"containerId":container}

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for a in ("report","report-sha","ticket","scope-digest","selection-digest"): p.add_argument("--"+a,required=True)
    a=p.parse_args()
    try:
        print(pack(verify_ready(a.report,a.report_sha,a.ticket,a.scope_digest,a.selection_digest)))
    except (Guard,OSError,ValueError,TypeError,KeyError,subprocess.SubprocessError) as e:
        print(str(e) if isinstance(e,Guard) else "operator-verification-failed",file=sys.stderr)
        sys.exit(2)

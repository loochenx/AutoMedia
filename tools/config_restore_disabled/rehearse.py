"""Offline v6 named-source recreation. No live DB writer or provider client.

Online rehearsal uses a disposable read-only SQLite backup. Cold preview/build
requires a stopped actual AutoMedia bind mount. Cold build outputs a new
private sibling copy only. It never replaces the source database or starts it.
Never print URLs, secrets, peer ids, filenames or exception details.
"""
import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

GROUPS = ("telegram_channels", "external_sources", "operation_schedule", "inventory_schedule")
COUNTS = (19, 5, 3, 1)
OP = {"subscription.reconcile": "订阅核查", "resource.refresh": "资源刷新", "temp.organize": "临时目录整理"}

class Guard(Exception):
    pass

def need(ok, why):
    if not ok:
        raise Guard(why)

def pack(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def object_pairs(pairs):
    out = {}
    for k, v in pairs:
        need(k not in out, "duplicate-json-key")
        out[k] = v
    return out

def parse(raw):
    return json.loads(raw, object_pairs_hook=object_pairs)

def stamp(p):
    s = p.lstat()
    need(stat.S_ISREG(s.st_mode) and s.st_nlink==1 and p.resolve()==p, "file-not-regular")
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns

def file_digest(p):
    h = hashlib.sha256()
    before=stamp(p)
    fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd,"rb") as f:
        s=os.fstat(f.fileno())
        need((s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)==before and s.st_nlink==1,"file-changed")
        while (b := f.read(1 << 20)):
            h.update(b)
        s=os.fstat(f.fileno())
        need((s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)==before and stamp(p)==before,"file-changed")
    return h.hexdigest()

def check_cold(p):
    for ext in ("-wal", "-journal"):
        s = Path(str(p)+ext)
        need(not os.path.lexists(s) or stamp(s)[2] == 0, "cold-source-uncheckpointed")

def short(v, n):
    return isinstance(v,str) and len(v)<=n and not any(ord(x)<32 or ord(x)==127 for x in v)

def project_rows(projector, database):
    proc=subprocess.run([str(projector),str(database)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=330,check=False)
    need(proc.returncode==0 and len(proc.stdout)<256*1024, "cold-source-safe-projection")
    groups=parse(proc.stdout)
    need(isinstance(groups,list) and len(groups)==4 and all(isinstance(g,list) for g in groups),"invalid-projection")
    return [sorted(g,key=pack) for g in groups]

def source_inputs(cold, previous, frozen):
    return [cold/"automedia.sqlite",cold/"secrets.json",cold/"config.json",
            cold.parent/"private-files"/"docker-compose.yml",cold.parent/"old-db.sha256",
            previous,frozen]

def make_items(cold, previous, projector, *, frozen, witness_sha, original_sha):
    p = cold/"automedia.sqlite"
    secret = cold/"secrets.json"
    config = cold/"config.json"
    cronenv = cold.parent/"private-files"/"docker-compose.yml"
    old = cold.parent/"old-db.sha256"
    inputs = source_inputs(cold,previous,frozen)
    marks = [stamp(x) for x in inputs]
    check_cold(p)
    check_cold(frozen)
    need(p!=frozen and re.fullmatch(r"[0-9a-f]{64}",witness_sha) and re.fullmatch(r"[0-9a-f]{64}",original_sha),"approved-source-required")
    need(secret.stat().st_mode & 0o077 == 0 and secret.stat().st_size <= 8<<20, "source-private-storage")
    prior = parse(previous.read_bytes())
    need(file_digest(previous)==witness_sha,"witness-digest-mismatch")
    need(prior["Format"]=="automedia-v68-recovery-copy/1" and not any(prior["Tombstones"].values()), "known-deletion-or-unknown-witness")
    expected = re.fullmatch(r"([0-9a-f]{64})\s+\*?data/automedia\.sqlite",old.read_text().strip())
    need(expected is not None and expected[1] == original_sha == file_digest(p), "cold-source-digest")
    frozen_sha=prior["V6"]["DatabaseSHA256"]
    need(re.fullmatch(r"[0-9a-f]{64}",frozen_sha) and frozen_sha==file_digest(frozen),"frozen-source-digest-mismatch")
    need(file_digest(config)==prior["V6"]["ConfigSHA256"], "source-config-mismatch")
    # v6 next_local_cron() uses the container's local timezone. No default fallback.
    zones = re.findall(r'(?m)^\s*TZ:\s*["\']?([A-Za-z_]+/[A-Za-z_/]+)["\']?\s*$',cronenv.read_text())
    need(zones and len(set(zones))==1 and (not prior["V6Zone"] or prior["V6Zone"]==zones[0]), "source-timezone-unverified")
    zone = zones[0]
    vault = parse(secret.read_bytes())
    items={}
    def add(group, uid, title, enabled, **extra):
        need(re.fullmatch(r"[a-zA-Z0-9_.:-]{1,150}",uid) and short(title,240) and len(title.strip()) and enabled in (0,1), "source-item-invalid")
        k=sha((group+"\0"+uid).encode())
        need(k not in items, "duplicate-source")
        items[k]={"group":group, "sourceId":uid, "title":title,"historicallyEnabled":bool(enabled),"enabled":False,"editVersion":1,**extra}
    # NAS system SQLite rejects innocuous indexed JSON expressions under the
    # secure schema setting. Use the project's pinned SQLite in a static helper.
    groups=project_rows(projector,p)
    # A SQLite backup can have a different physical digest. Prove equality of
    # the complete four authorized table projections, not byte equality of
    # repacked DB files or equivalence of unrelated legacy rows.
    need(groups==project_rows(projector,frozen),"frozen-projection-mismatch")
    derivation=sha(pack(groups).encode())
    peers=set(); aliases=set()
    for uid, peer, label, alias, kind, category, trust, en in groups[0]:
        peer=str(peer); a=alias.lower().lstrip("@")
        need(peer not in peers and (not a or a not in aliases) and re.fullmatch(r"-?[0-9]+",peer) and short(alias,128) and short(category,160) and 0<=trust<=100, "channel-conflict")
        peers.add(peer); aliases.add(a)
        add(GROUPS[0],uid,label,en,peer=peer,username=alias,category=category,sourceKind=kind,trust=trust)
    refs=set(); endpoints=set()
    for uid,name,kind,en,display,ref,tok,enc in groups[1]:
        need(kind in ("rss","torznab") and re.fullmatch(r"external[.][a-f0-9]{32}",ref) and ref not in refs, "feed-reference")
        private=parse(vault[ref])
        url=private["url"]; u=urlsplit(url)
        need(private.get("kind")==kind and u.scheme in ("https","http") and u.hostname and not u.username and not u.password and not u.fragment and (u.scheme+"://"+u.netloc)==display and bool(private.get("token"))==bool(tok) and bool(private.get("enclosurePath"))==bool(enc) and url not in endpoints, "feed-bundle-mismatch")
        refs.add(ref); endpoints.add(url)
        # Pointer is not a token. The typed bundle stays in the protected backup.
        add(GROUPS[1],uid,name,en,sourceKind=kind,backupReference=ref,referenceDigest=sha(pack(private).encode()))
    for uid,cron,en in groups[2]:
        need(uid in OP and short(cron,100) and len(cron.split())==5, "unknown-operation")
        add(GROUPS[2],uid,OP[uid],en,cron=cron,zone=zone)
    for uid,sec,en in groups[3]:
        need(isinstance(sec,int) and sec>0, "unknown-scan")
        add(GROUPS[3],uid,"媒体目录扫描",en,intervalSeconds=sec)
    del vault
    check_cold(p)
    check_cold(frozen)
    need(marks==[stamp(x) for x in inputs], "source-changed")
    need(tuple(sum(v["group"]==g for v in items.values()) for g in GROUPS)==COUNTS and sum(v["historicallyEnabled"] for v in items.values() if v["group"]==GROUPS[0])==17, "scope-mismatch")
    scope={"format":"recreate-disabled/2","sourceDb":original_sha,"frozenDb":frozen_sha,"derivation":derivation,"sourceConfig":file_digest(config),"sourceInstance":prior["V6"]["SourceInstance"],"targetInstance":prior["V7Instance"],"witness":witness_sha,"zone":zone,"records":sha(pack(items).encode()),"keys":sorted(items)}
    need(marks==[stamp(x) for x in inputs], "source-changed")
    return items,scope

def run(args):
    cold,target=Path(args.cold),Path(args.target)
    inputs=source_inputs(cold,Path(args.witness),Path(args.frozen))
    initial=[stamp(x) for x in inputs]
    records,scope=make_items(cold,Path(args.witness),Path(args.projector),frozen=Path(args.frozen),witness_sha=args.witness_sha,original_sha=args.original_sha)
    host=Path("/etc/machine-id").read_bytes()
    def anchor(tag,path):
        return sha(b"AutoMedia-independent-inventory-v1\0"+host+tag.encode()+str(path).encode())
    need(anchor("v6:cold-"+scope["sourceDb"][:8]+":",cold)==scope["sourceInstance"], "source-instance-mismatch")
    need(target.name=="core.db" and target.resolve()==target and scope["targetInstance"]==anchor("v7:attached-canonical-volume:",target.parent), "target-instance-mismatch")
    # Canonical byte spelling matches scope.records. Driver writes solely into
    # its own mkdtemp, populated with SQLite's read-only online backup API.
    req=pack({"records":records,"scope":scope,"approval":args.approval or ""}).encode()
    mode={"online-rehearsal":"target-actual","cold-preview":"cold-preview","cold-build":"cold-build"}[args.mode]
    need((args.mode!="cold-preview" or not args.approval) and (args.mode!="cold-build" or bool(args.approval)),"cold-mode-approval-invalid")
    proc=subprocess.run([args.projector,mode,str(target),args.container],input=req,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=300)
    need(proc.returncode==0,"target-scope-changed-or-snapshot-invalid")
    out=parse(proc.stdout)
    try:
        check_cold(inputs[0])
        check_cold(inputs[-1])
        need(initial==[stamp(x) for x in inputs],"source-changed-during-build")
    except (Guard,OSError):
        # Only the new stage created by the trusted local helper may be removed;
        # never follow redirected or unexpected paths. A failed cleanup is
        # itself a guard failure; do not emit an installable candidate report.
        if out.get("outputRetained"):
            stage=Path(out["candidatePath"])
            need(stage.name=="core.db.candidate" and stage.parent.parent==target.parent and stage.parent.name.startswith(".am-disabled-install-") and stage.resolve()==stage and stage.parent.stat().st_mode&0o777==0o700 and stage.stat().st_nlink==1,"unverified-stage-not-for-install")
            stage.unlink()
            stage.parent.rmdir()
        raise
    return dict(out,scope=dict(zip(GROUPS,COUNTS)),sourceDb=scope["sourceDb"],frozenDb=scope["frozenDb"],witness=scope["witness"],derivation=scope["derivation"],recordsDigest=scope["records"],selectionDigest=sha(pack(scope["keys"]).encode()),zone=scope["zone"],historicalTGEnabled=17)

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for arg in ("cold","target","witness","frozen","projector","container","witness-sha","original-sha"): p.add_argument("--"+arg,required=True)
    p.add_argument("--mode", choices=["online-rehearsal","cold-preview","cold-build"],default="online-rehearsal")
    p.add_argument("--approval",help="Exact preview digest; only an approved cold build retains a private candidate")
    try: print(pack(run(p.parse_args())))
    except (Guard,ValueError,TypeError,KeyError,OSError,subprocess.SubprocessError) as e:
        print(str(e) if isinstance(e,Guard) else "restore-guard-failed ("+type(e).__name__+")",file=sys.stderr); sys.exit(2)

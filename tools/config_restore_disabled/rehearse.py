"""Offline v6 named-source recreation. NO production writer, no provider client.

The only writable DB created by this program is a new, empty SQLite database in
its own 0700 scratch directory. Production is opened read-only through backup().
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
    need(stat.S_ISREG(s.st_mode) and p.resolve()==p, "file-not-regular")
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns

def file_digest(p):
    h = hashlib.sha256()
    with p.open("rb") as f:
        while (b := f.read(1 << 20)):
            h.update(b)
    return h.hexdigest()

def check_cold(p):
    for ext in ("-wal", "-journal"):
        s = Path(str(p)+ext)
        need(not os.path.lexists(s) or stamp(s)[2] == 0, "cold-source-uncheckpointed")

def short(v, n):
    return isinstance(v,str) and len(v)<=n and not any(ord(x)<32 or ord(x)==127 for x in v)

def make_items(cold, previous, projector):
    p = cold/"automedia.sqlite"
    secret = cold/"secrets.json"
    config = cold/"config.json"
    cronenv = cold.parent/"private-files"/"docker-compose.yml"
    old = cold.parent/"old-db.sha256"
    inputs = [p,secret,config,cronenv,old,previous]
    marks = [stamp(x) for x in inputs]
    check_cold(p)
    need(secret.stat().st_mode & 0o077 == 0 and secret.stat().st_size <= 8<<20, "source-private-storage")
    prior = parse(previous.read_bytes())
    need(prior["Format"]=="automedia-v68-recovery-copy/1" and not any(prior["Tombstones"].values()), "known-deletion-or-unknown-witness")
    expected = re.fullmatch(r"([0-9a-f]{64})\s+\*?data/automedia\.sqlite",old.read_text().strip())
    need(expected is not None and expected[1] == file_digest(p), "cold-source-digest")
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
    proc=subprocess.run([str(projector),str(p)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=330,check=False)
    need(proc.returncode==0 and len(proc.stdout)<256*1024, "cold-source-safe-projection")
    groups=parse(proc.stdout)
    need(len(groups)==4,"invalid-projection")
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
    need(marks==[stamp(x) for x in inputs], "source-changed")
    need(tuple(sum(v["group"]==g for v in items.values()) for g in GROUPS)==COUNTS and sum(v["historicallyEnabled"] for v in items.values() if v["group"]==GROUPS[0])==17, "scope-mismatch")
    scope={"format":"recreate-disabled/1","sourceDb":expected[1],"sourceConfig":file_digest(config),"sourceInstance":prior["V6"]["SourceInstance"],"targetInstance":prior["V7Instance"],"witness":file_digest(previous),"zone":zone,"records":sha(pack(items).encode()),"keys":sorted(items)}
    need(marks==[stamp(x) for x in inputs], "source-changed")
    return items,scope

def run(args):
    cold,target=Path(args.cold),Path(args.target)
    records,scope=make_items(cold,Path(args.witness),Path(args.projector))
    host=Path("/etc/machine-id").read_bytes()
    def anchor(tag,path):
        return sha(b"AutoMedia-independent-inventory-v1\0"+host+tag.encode()+str(path).encode())
    need(anchor("v6:cold-"+scope["sourceDb"][:8]+":",cold)==scope["sourceInstance"]
         and scope["targetInstance"] in {anchor("v7:attached-canonical-volume:",p) for p in (target,target.parent)}, "instance-mismatch")
    # Canonical byte spelling matches scope.records. Driver writes solely into
    # its own mkdtemp, populated with SQLite's read-only online backup API.
    req=pack({"records":records,"scope":scope,"approval":args.approval or ""}).encode()
    proc=subprocess.run([args.projector,"target",str(target)],input=req,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=120)
    need(proc.returncode==0,"target-scope-changed-or-snapshot-invalid")
    out=parse(proc.stdout)
    return dict(out,scope=dict(zip(GROUPS,COUNTS)),sourceDb=scope["sourceDb"],selectionDigest=sha(pack(scope["keys"]).encode()),zone=scope["zone"],historicalTGEnabled=17)

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for arg in ("cold","target","witness","projector"): p.add_argument("--"+arg,required=True)
    p.add_argument("--approval",help="Exact preview digest, isolated verification only")
    try: print(pack(run(p.parse_args())))
    except (Guard,ValueError,TypeError,KeyError,OSError,subprocess.SubprocessError) as e:
        print(str(e) if isinstance(e,Guard) else "restore-guard-failed ("+type(e).__name__+")",file=sys.stderr); sys.exit(2)

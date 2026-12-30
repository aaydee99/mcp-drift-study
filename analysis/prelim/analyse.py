import gzip, json, csv, collections as C, statistics as st
P="/home/claude/processed/"
lab={}
for l in gzip.open("/home/claude/analysis/labels_v4.jsonl.gz","rt"):
    r=json.loads(l); lab[r["pair"]]=r
noise=C.Counter(json.loads(l)["noise"] for l in gzip.open(P+"pool.jsonl.gz","rt"))
ch=[json.loads(l) for l in gzip.open(P+"changes.jsonl.gz","rt")]
ev=C.Counter(c["event"] for c in ch)
out={"pool_noise":dict(noise),"events":dict(ev)}
chg=[c for c in ch if c["event"]=="changed"]
days=sorted({c["day"] for c in ch})
perday=C.defaultdict(C.Counter); unl=0
for c in chg:
    L=lab.get(f'{c["old_sha256"]}>{c["new_sha256"]}')
    if not L: unl+=1; perday[c["day"]]["unlabelled"]+=1; continue
    perday[c["day"]][L["type"]]+=1; perday[c["day"]]["lvl_"+L["level"]]+=1
out["unlabelled_changed"]=unl
tot=C.Counter()
for d in days: tot.update(perday[d])
out["types_total"]={k:v for k,v in tot.items()}
out["perday"]={d:dict(perday[d]) for d in days}
# repeat drift
per=C.Counter((c["server"],c["tool"]) for c in chg)
dayset=C.defaultdict(set)
for c in chg: dayset[(c["server"],c["tool"])].add(c["day"])
dist=C.Counter(len(s) for s in dayset.values())
out["tools_changed"]=len(dayset); out["change_days_dist"]=dict(sorted(dist.items()))
# repeat drift excluding numeric-only
dsr=C.defaultdict(set)
for c in chg:
    L=lab.get(f'{c["old_sha256"]}>{c["new_sha256"]}')
    if L and L["type"]!="numeric_only": dsr[(c["server"],c["tool"])].add(c["day"])
out["change_days_dist_real"]=dict(sorted(C.Counter(len(s) for s in dsr.values()).items()))
# servers
srv=C.Counter(c["server"] for c in chg)
out["servers_with_change"]=len(srv); out["top10_server_share"]=sum(v for _,v in srv.most_common(10))/len(chg)
out["top1pct_server_share"]=sum(v for _,v in srv.most_common(max(1,len(srv)//100)))/len(chg)
# tool life / survival
life=json.load(gzip.open(P+"tool_life.json.gz","rt"))
from datetime import date
D=lambda s: date.fromisoformat(s)
obs=[]; 
for k,v in life.items():
    st0=D(v["start"]); end=D(v["last"])
    if v["first_change"]: obs.append(((D(v["first_change"])-st0).days,1))
    else: obs.append(((end-st0).days,0))
out["tools_tracked"]=len(life)
# Kaplan-Meier
km=[]; n=len(obs); s=1.0
for t in range(0,10):
    at=sum(1 for d,e in obs if d>=t); ev_=sum(1 for d,e in obs if d==t and e)
    if at: s*=1-ev_/at
    km.append((t,round(s,4),at,ev_))
out["km"]=km
# propagation
prop=[json.loads(l) for l in gzip.open(P+"propagation.jsonl.gz","rt")]
wc=[p for p in prop if p["copies"]]
fol=[p for p in wc if p["followed"]]
ncop=sum(len(p["copies"]) for p in wc); nfol=sum(len(p["followed"]) for p in wc)
lags=[]
for p in wc:
    for cpy,d in p["followed"].items():
        try: lags.append((D(d)-D(p["day"])).days)
        except Exception: pass
rk=[p for p in wc if p.get("risky")]
out["prop"]={"changes":len(prop),"with_copies":len(wc),"followed_by_any":len(fol),"copies":ncop,"copies_followed":nfol,
 "lag_dist":dict(sorted(C.Counter(lags).items())),"risky_with_copies":len(rk),"risky_followed":sum(1 for p in rk if p["followed"])}
json.dump(out,open("/home/claude/analysis/results.json","w"),indent=1)
print(json.dumps({k:v for k,v in out.items() if k!="perday"},indent=1)[:4000])

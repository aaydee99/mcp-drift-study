import json, csv, matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
R=json.load(open("/home/claude/analysis/results.json"))
ink,body,acc,mut="#2E3238","#474C54","#A65A45","#9AA0A8"
plt.rcParams.update({"font.family":"DejaVu Sans","font.size":10,"axes.edgecolor":mut,"axes.labelcolor":body,
 "xtick.color":body,"ytick.color":body,"axes.spines.top":False,"axes.spines.right":False})
O="/home/claude/analysis/"
days=sorted(R["perday"]); lab=[d[5:] for d in days]
cats=[("numeric_only","Numbers only","#C9CDD2"),("cosmetic","Cosmetic","#9DB2BF"),("functional","Functional","#5C7A8C"),
      ("removal","Removal","#D9A88F"),("scope_widening","Scope widening","#B5654A"),("injection_added","Injection added","#7A2E22")]
fig,ax=plt.subplots(figsize=(7.5,3.6)); b=[0]*len(days)
for k,n,c in cats:
    v=[R["perday"][d].get(k,0) for d in days]; ax.bar(lab,v,bottom=b,color=c,label=n,width=0.7); b=[x+y for x,y in zip(b,v)]
ax.set_ylabel("Tool changes"); ax.set_title("Tool changes per day, by type",loc="left",color=ink,fontsize=11)
ax.legend(frameon=False,fontsize=8,ncol=3,loc="upper left",bbox_to_anchor=(0,-0.12)); fig.tight_layout(); fig.savefig(O+"f1_daily.png",dpi=200)
fig,ax=plt.subplots(figsize=(7.5,3.2))
k=[str(i) for i in range(1,10)]
a=[R["change_days_dist"].get(i,0) for i in k]; r=[R["change_days_dist_real"].get(i,0) for i in k]
x=range(9); ax.bar([i-0.2 for i in x],a,0.4,color="#C9CDD2",label="All changes"); ax.bar([i+0.2 for i in x],r,0.4,color=acc,label="Excluding numbers-only")
ax.set_xticks(list(x)); ax.set_xticklabels(k); ax.set_yscale("log"); ax.set_xlabel("Number of days (of 9) on which the tool changed"); ax.set_ylabel("Tools (log scale)")
ax.set_title("How often a changed tool changed again",loc="left",color=ink,fontsize=11); ax.legend(frameon=False,fontsize=8); fig.tight_layout(); fig.savefig(O+"f2_repeat.png",dpi=200)
fig,ax=plt.subplots(figsize=(7.5,3.2))
t=[p[0] for p in R["km"]]; s=[p[1]*100 for p in R["km"]]
ax.step(t,s,where="post",color=acc,lw=2); ax.set_ylim(85,100.5); ax.set_xlabel("Days since the tool was first seen"); ax.set_ylabel("Tools not yet changed (%)")
ax.set_title("Share of tools still unchanged since first seen (Kaplan–Meier)",loc="left",color=ink,fontsize=11)
ax.annotate(f"{s[-1]:.1f}% after 9 days",(t[-1],s[-1]),xytext=(-110,-18),textcoords="offset points",color=body,fontsize=9)
fig.tight_layout(); fig.savefig(O+"f3_survival.png",dpi=200)
P=R["prop"]
fig,ax=plt.subplots(figsize=(7.5,2.4))
vals=[P["copies_followed"],P["copies"]-P["copies_followed"]]
ax.barh(["Copies"],[vals[0]],color=acc); ax.barh(["Copies"],[vals[1]],left=[vals[0]],color="#C9CDD2")
ax.text(vals[0]/2,0,f"followed the change: {vals[0]:,} ({vals[0]/P['copies']:.0%})",ha="center",va="center",color="white",fontsize=9)
ax.text(vals[0]+vals[1]/2,0,f"did not: {vals[1]:,}",ha="center",va="center",color=ink,fontsize=9)
ax.set_xticks([]); ax.spines["bottom"].set_visible(False); ax.set_title("Copies of a changed tool that made the same change",loc="left",color=ink,fontsize=11)
fig.tight_layout(); fig.savefig(O+"f4_copies.png",dpi=200)
print("ok")

import sys, math, time, json, pickle, datetime
import numpy as np, pandas as pd
sys.path.insert(0,'/workspace/chats/7ba975b20253a832bc14559a/tlbot')
sys.path.insert(0,'/tmp')
import research_sniper as S
import swarm_orb_lab as O
import swarm_trend_lab as L
BAR_MS={'5m':300_000,'15m':900_000,'1h':3_600_000}
ORB_BASE={'variant':'retest','xmin':60,'cutoff':660,'stopmode':'opposite','pen':0.0,'trend':4,'max_w':99,'min_w':0.0,
 'gap_align':'any','max_gap':99,'confirm':0,'recl':0.0,'target':'rr','rr':1.25,'hold':10000,
 'trail_after':0.5,'trail_r':0.5,'buf':0.6,'k':1.0,'ret_off':0.0,'ret_wait':1,'eod_exit':True}
ORB_1H={**ORB_BASE,'start_min':540,'cutoff':840}
TEXP_15={'body':1.4,'clv':0.7,'rmin':1.5,'trend':6,'htf_n':8,'session':'all','start_min':570,'end_min':720,
 'stop':'bar','buf':0.15,'rr':4.0,'hold':16,'trail_after':0.0,'trail_r':0.75,'rsi_max':80}
TEXP_5={**TEXP_15,'htf_n':24,'hold':48}
TEXP_1H={**TEXP_15,'htf_n':2,'start_min':540,'end_min':720,'hold':4}
def _fin(x, default=0.0):
    try:
        x=float(x); return x if np.isfinite(x) else default
    except Exception: return default
def fl_features(d):
    if '_flf' in d: return d['_flf']
    c,h,l,o,atr=d['c'],d['h'],d['l'],d['o'],d['atr']; n=len(c); atr_s=np.maximum(atr,1e-12)
    def sh(a,k):
        out=np.full(n,np.nan)
        if k<=0: out[:]=a
        elif k<n: out[k:]=a[:-k]
        return out
    cols=[]; names=[]; dirs=[]; W=10
    for k in range(W):
        v=(c-sh(c,k+1)) if k==0 else (sh(c,k)-sh(c,k+1))
        v=np.where(np.isfinite(v),v/atr_s,0.0)
        cols.append(np.clip(v,-6,6)); names.append(f'ret{k}'); dirs.append(True)
    for k in range(1,4):
        rg=(sh(h,k)-sh(l,k))/atr_s; bd=(sh(c,k)-sh(o,k))/atr_s
        cl=(sh(c,k)-sh(l,k))/np.maximum(sh(h,k)-sh(l,k),1e-12)-0.5
        cols.append(np.clip(np.where(np.isfinite(rg),rg,0),-6,6)); names.append(f'range{k}'); dirs.append(False)
        cols.append(np.clip(np.where(np.isfinite(bd),bd,0),-6,6)); names.append(f'body{k}'); dirs.append(True)
        cols.append(np.clip(np.where(np.isfinite(cl),cl,0),-0.5,0.5)); names.append(f'clv{k}'); dirs.append(True)
    atr_ratio=np.clip(atr_s/np.maximum(d['atr50'],1e-12),0.1,5.0)
    spread=np.clip((d['ema50']-d['ema200'])/atr_s,-6,6)
    e20=np.clip((c-d['ema20'])/atr_s,-6,6); rsi=np.clip((d['rsi14']-50)/50,-1,1)
    vd=d['vwap_rth']; vdist=np.where(np.isfinite(vd),np.clip((c-vd)/atr_s,-6,6),0.0)
    cols += [atr_ratio,spread,e20,rsi,vdist]; names += ['atr_ratio','trend_spread','ema20_dist','rsi14','vwap_dist']; dirs += [False,True,True,True,True]
    ds=pd.Series(d['et_day'])
    hh=pd.Series(h).groupby(ds).cummax().to_numpy(); ll=pd.Series(l).groupby(ds).cummin().to_numpy()
    dr=np.clip((hh-ll)/atr_s,0,20)
    prev_rng=np.where(np.isfinite(d['prev_rth_high'])&np.isfinite(d['prev_rth_low']),(d['prev_rth_high']-d['prev_rth_low'])/atr_s,0.0)
    prev_rng=np.clip(prev_rng,0,20); vol=np.clip(d['volr'],0.2,5.0)
    cols += [dr,prev_rng,vol]; names += ['day_range_atr','prev_range_atr','volr']; dirs += [False,False,False]
    ap=pd.Series(atr_s).rolling(200,min_periods=30).apply(lambda x: float(np.mean(x<=x[-1])),raw=True).fillna(0.5).to_numpy()
    cols += [ap]; names += ['atr_pct']; dirs += [False]
    F=np.vstack([np.nan_to_num(x,nan=0.0,posinf=0.0,neginf=0.0) for x in cols]).T.astype(np.float32)
    out={'F':F,'names':names,'dir_mask':np.array(dirs,dtype=bool),'day_range_atr':dr,'atr_pct':ap}
    d['_flf']=out; return out
def _regime_meta(d, setup, kind):
    di=setup['decision_i']; s=setup['side']; c,h,l,o,atr=d['c'],d['h'],d['l'],d['o'],d['atr']
    fl=fl_features(d); atr_s=max(float(atr[di]),1e-12)
    ema_spread=(d['ema50'][di]-d['ema200'][di])/atr_s
    vd=d['vwap_rth'][di]; vdist=float((c[di]-vd)/atr_s) if np.isfinite(vd) else 0.0
    rsi=float(d['rsi14'][di]); body=float(d['body'][di]/atr_s); span=float((h[di]-l[di])/atr_s); clv=float(d['clv'][di])
    m=setup.get('meta',{}); atr_prev=float(atr[max(0,di-20)])
    out={'atr_ratio':float(atr_s/max(float(d['atr50'][di]),1e-12)),'atr_chg20':float(atr_s/max(atr_prev,1e-12)),
      'atr_pct':float(fl['atr_pct'][di]),'trend_spread':float(ema_spread),'ema_align':float(s*ema_spread),
      'rsi14':rsi,'rsi_aligned':float(rsi if s>0 else 100-rsi),'gap_atr':float(m.get('gap_atr',0.0)),
      'day_range_atr':float(fl['day_range_atr'][di]),'prev_range_atr':float(m.get('prev_range_atr',0.0)),
      'vwap_dist':float(vdist),'vwap_align':float(s*vdist),'body_atr':body,'span_atr':span,'clv':clv,
      'clv_aligned':float(clv if s>0 else 1-clv),'ext_atr':float(m.get('ext_atr',0.0)),
      'width_atr':float(m.get('width_atr',span)),'range_ratio':float(m.get('range_ratio',span)),
      'first_range_ret':float(m.get('first_range_ret',0.0)),'roc_align':float(m.get('roc_align',0.0)),
      'retest_depth':float(m.get('retest_depth',0.0)),'dow':int(d['et_wd'][di])}
    setup['regime']=out; return out
def orb_retest_setups(d, p):
    o,h,l,c,t=d['o'],d['h'],d['l'],d['c'],d['t']
    atr=d['atr']; et_min=d['et_min']; rth=d['rth']; et_day=d['et_day']; et_wd=d['et_wd']
    tf=d['tf']; bar_min=BAR_MS[tf]//60000
    start=int(p.get('start_min',570)); xmin=int(p.get('xmin',60)); cutoff=int(p.get('cutoff',660))
    expected=max(1,int(round(xmin/bar_min)))
    pen=float(p.get('pen',0.0)); buf=float(p.get('buf',0.6)); trend=int(p.get('trend',4))
    ret_wait=int(p.get('ret_wait',1)); ret_off=float(p.get('ret_off',0.0)); setups=[]; n=len(c)
    starts=np.r_[0,np.flatnonzero(et_day[1:]!=et_day[:-1])+1]; ends=np.r_[starts[1:],n]
    for a,b in zip(starts,ends):
        dm=et_min[a:b]; ridx=np.flatnonzero((dm>=start)&(dm<start+xmin))
        if len(ridx)!=expected: continue
        ridx=ridx+a
        if tf!='1h' and not np.all(rth[ridx]): continue
        if tf=='1h' and not np.all(et_wd[ridx]<5): continue
        rhi=float(np.max(h[ridx])); rlo=float(np.min(l[ridx])); rng=rhi-rlo
        if not rng>0: continue
        atr_end=float(atr[ridx[-1]])
        if not np.isfinite(atr_end) or atr_end<=0: continue
        post=np.flatnonzero((dm>=start+xmin)&(dm<cutoff))+a; post=post[rth[post]]
        if len(post)==0: continue
        i0=int(post[0]); gap=np.nan
        if np.isfinite(d['rth_open'][i0]) and np.isfinite(d['prev_rth_close'][i0]):
            gap=d['rth_open'][i0]-d['prev_rth_close'][i0]
        gap_atr=gap/atr_end if np.isfinite(gap) else 0.0; breakout=None
        for i in post:
            i=int(i)
            if c[i] > rhi + pen*atr[i]: s=1
            elif c[i] < rlo - pen*atr[i]: s=-1
            else: s=0
            if not s: continue
            if trend==4 and not ((d['ema50'][i]>d['ema200'][i]) if s>0 else (d['ema50'][i]<d['ema200'][i])): continue
            if trend==1 and not ((c[i]>d['ema200'][i]) if s>0 else (c[i]<d['ema200'][i])): continue
            if trend==3 and not ((c[i]>d['ema50'][i]) if s>0 else (c[i]<d['ema50'][i])): continue
            breakout=(i,s); break
        if breakout is None: continue
        bi,s=breakout; atrb=float(atr[bi])
        lvl=(rhi+ret_off*atrb) if s>0 else (rlo-ret_off*atrb)
        st=(rlo-buf*atrb) if s>0 else (rhi+buf*atrb); fill=None
        for j in post:
            j=int(j)
            if j<=bi: continue
            if j>bi+ret_wait: break
            if not rth[j]: continue
            if not (l[j]<=lvl<=h[j]): continue
            fill=j; break
        if fill is None: continue
        entry=lvl; risk=(entry-st) if s>0 else (st-entry)
        if not (risk>0 and risk<entry*0.08): continue
        range_end_c=float(c[ridx[-1]]); rth_op=float(d['rth_open'][i0]) if np.isfinite(d['rth_open'][i0]) else float(o[ridx[0]])
        ext=(c[bi]-(rhi if s>0 else rlo))/max(atrb,1e-12); prev_rng=0.0
        if np.isfinite(d['prev_rth_high'][bi]) and np.isfinite(d['prev_rth_low'][bi]):
            prev_rng=max(0.0,(d['prev_rth_high'][bi]-d['prev_rth_low'][bi])/max(atrb,1e-12))
        meta={'range_hi':rhi,'range_lo':rlo,'range_width':rng,'width_atr':rng/max(atr_end,1e-12),
          'gap_atr':float(gap_atr),'ext_atr':float(ext),'first_range_ret':float((range_end_c-rth_op)/max(atr_end,1e-12)),
          'prev_range_atr':prev_rng,'range_ratio':float(rng/max(atr_end,1e-12)),
          'retest_depth':float((s*(lvl-l[fill]))/max(atrb,1e-12)),
          'roc_align':float(s*(c[bi]-c[max(0,bi-8)])/max(atrb,1e-12))}
        stp={'ds':d['name'],'symbol':d['symbol'],'tf':tf,'kind':'orb','decision_i':int(bi),'entry_i':int(fill),
             'side':int(s),'entry':float(entry),'stop':float(st),'limit':True,
             'decision_time':int(t[bi]),'entry_time':int(t[fill]),'meta':meta,'params':{**p}}
        _regime_meta(d,stp,'orb'); setups.append(stp)
    return setups
def texpand_setups(d,p):
    side_arr,stop_arr,_=L.sig_texpand(d,p)
    o,h,l,c,t=d['o'],d['h'],d['l'],d['c'],d['t']; atr=d['atr']; n=len(c); setups=[]
    for i in np.flatnonzero(side_arr!=0):
        i=int(i); ei=i+1
        if ei>=n: continue
        s=int(side_arr[i]); st=float(stop_arr[i]); entry=float(o[ei])
        if not np.isfinite(st): continue
        risk=(entry-st) if s>0 else (st-entry)
        if not (risk>0 and risk<entry*0.08): continue
        atr_s=max(float(atr[i]),1e-12)
        body=float(d['body'][i]/atr_s); span=float((h[i]-l[i])/atr_s)
        htf=int(p.get('htf_n',8)); roc=float(s*(c[i]-c[i-htf])/atr_s) if i>=htf else 0.0
        prev_rng=0.0
        if np.isfinite(d['prev_rth_high'][i]) and np.isfinite(d['prev_rth_low'][i]):
            prev_rng=max(0.0,(d['prev_rth_high'][i]-d['prev_rth_low'][i])/atr_s)
        meta={'width_atr':span,'range_ratio':span,'ext_atr':float(s*(c[i]-d['ema20'][i])/atr_s),
              'body_atr':body,'clv':float(d['clv'][i]),'roc_align':roc,'prev_range_atr':prev_rng,
              'gap_atr':float((d['rth_open'][i]-d['prev_rth_close'][i])/atr_s) if np.isfinite(d['rth_open'][i]) and np.isfinite(d['prev_rth_close'][i]) else 0.0}
        stp={'ds':d['name'],'symbol':d['symbol'],'tf':d['tf'],'kind':'texp','decision_i':i,'entry_i':ei,
             'side':s,'entry':entry,'stop':st,'limit':False,'decision_time':int(t[i]),'entry_time':int(t[ei]),'meta':meta,'params':{**p}}
        _regime_meta(d,stp,'texp'); setups.append(stp)
    return setups
def simulate_setup(d, setup, mgmt):
    o,h,l,c,t=d['o'],d['h'],d['l'],d['c'],d['t']; n=len(c)
    s=int(setup['side']); entry_i=int(setup['entry_i']); entry=float(setup['entry']); stop0=float(setup['stop'])
    risk=(entry-stop0) if s>0 else (stop0-entry)
    if not (risk>0 and risk<entry*0.08): return None
    rr=float(mgmt.get('rr',1.25)); hold=int(mgmt.get('hold',10000))
    trail_after=float(mgmt.get('trail_after',0.0)); trail_r=float(mgmt.get('trail_r',0.8))
    partials=tuple(mgmt.get('partials',()) or ()); be_at=mgmt.get('be_at',None); be_lock=float(mgmt.get('be_lock',0.0))
    adds=tuple(mgmt.get('adds',()) or ()); eod_exit=bool(mgmt.get('eod_exit',False))
    cost=(d['cost_abs'] if d['cost_abs']>0 else d['cost_frac']*entry)
    if setup.get('limit') and entry_i<n:
        stop_same=(l[entry_i]<=stop0) if s>0 else (h[entry_i]>=stop0)
        if stop_same:
            r=(s*(stop0-entry)-cost)/risk
            return {'entry_time':int(t[entry_i]),'exit_time':int(t[entry_i]),'exit_i':entry_i,'r':float(r),
                    'side':s,'hold':0,'reason':'stop_same_bar','units':1.0,'adds':0,'partials':0}
    tg=entry+s*rr*risk; first_j=entry_i+1 if setup.get('limit') else entry_i
    last=min(n-1, entry_i+hold)
    if eod_exit and 'rth_eod_idx' in d:
        eod=float(d['rth_eod_idx'][entry_i])
        if not np.isfinite(eod): return None
        eod=int(round(eod))
        if eod<entry_i: return None
        last=min(last,eod)
    if first_j>last:
        exit_i=entry_i; exit_px=float(c[entry_i]); reason='time'
        r=(s*(exit_px-entry)-cost)/risk
        return {'entry_time':int(t[entry_i]),'exit_time':int(t[exit_i]),'exit_i':exit_i,'r':float(r),'side':s,'hold':0,'reason':reason,'units':1.0,'adds':0,'partials':0}
    units=1.0; total_units=1.0; avg_entry=entry; realized=0.0
    cur_stop=stop0; best=entry; exit_i=-1; exit_px=0.0; reason=''
    partial_done=[False]*len(partials); add_done=[False]*len(adds); adds_count=0; partials_count=0; pending=[]
    for j in range(first_j,last+1):
        oj,hj,lj=float(o[j]),float(h[j]),float(l[j])
        if s>0 and oj<=cur_stop: exit_i,exit_px,reason=j,oj,'stop'; break
        if s<0 and oj>=cur_stop: exit_i,exit_px,reason=j,oj,'stop'; break
        for frac in pending:
            add_u=float(frac); avg_entry=(avg_entry*units+oj*add_u)/(units+add_u)
            units+=add_u; total_units+=add_u; adds_count+=1
        pending=[]
        if s>0:
            if lj<=cur_stop: exit_i,exit_px,reason=j,(oj if oj<cur_stop else cur_stop),'stop'; break
        else:
            if hj>=cur_stop: exit_i,exit_px,reason=j,(oj if oj>cur_stop else cur_stop),'stop'; break
        for pi,(xr,frac) in enumerate(partials):
            if partial_done[pi]: continue
            lvl=entry+s*float(xr)*risk
            hit=(hj>=lvl) if s>0 else (lj<=lvl)
            if not hit: continue
            close_u=min(float(frac),units)
            if close_u>1e-12:
                px=(oj if (s>0 and oj>lvl) else (oj if (s<0 and oj<lvl) else lvl))
                realized += s*(px-avg_entry)*close_u; units-=close_u; partials_count+=1
            partial_done[pi]=True
        if units>1e-12:
            hit_tg=(hj>=tg) if s>0 else (lj<=tg)
            if hit_tg:
                px=(oj if (s>0 and oj>tg) else (oj if (s<0 and oj<tg) else tg))
                exit_i,exit_px,reason=j,px,'target'; break
        if s>0:
            if hj>best: best=hj
        else:
            if lj<best: best=lj
        if trail_after>0 and s*(best-entry)>=trail_after*risk:
            ns=best-s*trail_r*risk; cur_stop=max(cur_stop,ns) if s>0 else min(cur_stop,ns)
        if be_at is not None and s*(best-entry)>=float(be_at)*risk:
            ns=entry+s*be_lock*risk; cur_stop=max(cur_stop,ns) if s>0 else min(cur_stop,ns)
        for ai,(xr,frac) in enumerate(adds):
            if add_done[ai]: continue
            lvl=entry+s*float(xr)*risk
            hit=(hj>=lvl) if s>0 else (lj<=lvl)
            if hit: add_done[ai]=True; pending.append(frac)
    if exit_i<0:
        exit_i=last; exit_px=float(c[last]); reason='time'
    if units>1e-12: realized += s*(exit_px-avg_entry)*units
    r=(realized-cost*total_units)/risk
    return {'entry_time':int(t[entry_i]),'exit_time':int(t[exit_i]),'exit_i':exit_i,'r':float(r),
            'side':s,'hold':int(exit_i-entry_i),'reason':reason,'units':float(total_units),
            'adds':adds_count,'partials':partials_count}
def mgmt_from_params(kind,p):
    if kind=='orb':
        return {'rr':p.get('rr',1.25),'hold':p.get('hold',10000),'trail_after':p.get('trail_after',0.5),
                'trail_r':p.get('trail_r',0.5),'eod_exit':p.get('eod_exit',True)}
    return {'rr':p.get('rr',4.0),'hold':p.get('hold',16),'trail_after':p.get('trail_after',0.0),
            'trail_r':p.get('trail_r',0.75),'eod_exit':p.get('eod_exit',False)}
def eval_setups(ds, setups_by_ds, mgmt_by_kind, gate=None, max_trades_day=None, daily_loss_cap=None, bounds=None, chunks=5):
    if bounds is None: bounds=S.split_bounds(ds)
    t0,train_end,val_end,t1=bounds; alltr=[]; per={}; dsmap={d['name']:d for d in ds}
    for d in ds:
        setups=setups_by_ds.get(d['name'],[])
        if not setups: continue
        dtr=[]; busy=-1; day_counts={}; day_r={}
        for stp in setups:
            di=stp['decision_i']; ei=stp['entry_i']
            if di<busy: continue
            day=int(d['et_day'][ei])
            if max_trades_day is not None and day_counts.get(day,0)>=max_trades_day: continue
            if daily_loss_cap is not None and day_r.get(day,0.0)<=-float(daily_loss_cap): continue
            if gate is not None and not gate(stp,d): continue
            tr=simulate_setup(d,stp,mgmt_by_kind[stp['kind']])
            if tr is None: continue
            tr=dict(tr); tr['setup']=stp; tr['ds']=d['name']; tr['symbol']=d['symbol']; tr['day']=day
            dtr.append(tr); alltr.append(tr); busy=int(tr['exit_i'])
            day_counts[day]=day_counts.get(day,0)+1; day_r[day]=day_r.get(day,0.0)+tr['r']
        if dtr: per[d['name']]=dtr
    def to_metric(trs): return S.metric_block([(x['entry_time'],x['exit_time'],x['r'],x['side'],x['hold'],x['reason']) for x in trs],1,1)
    cal={'all':int(round((t1-t0)/86400000)),'train':int(round((train_end-t0)/86400000)),
         'val':int(round((val_end-train_end)/86400000)),'test':int(round((t1-val_end)/86400000))}
    days={k:max(v,1) for k,v in cal.items()}
    def split_metric(trs,key):
        return S.metric_block([(x['entry_time'],x['exit_time'],x['r'],x['side'],x['hold'],x['reason']) for x in trs],days[key],cal[key])
    tr=[x for x in alltr if x['entry_time']<=train_end]; va=[x for x in alltr if train_end<x['entry_time']<=val_end]; te=[x for x in alltr if x['entry_time']>val_end]
    res={'all':split_metric(alltr,'all'),'train':split_metric(tr,'train'),'val':split_metric(va,'val'),'test':split_metric(te,'test'),
         'split_days':cal,'trades':alltr}
    pos=sum(1 for v in per.values() if sum(x['r'] for x in v)>0)
    res['positive_datasets_pct']=round(100*pos/max(len(ds),1),1); res['datasets_with_trades']=len(per)
    active=set()
    for d in ds: active.update(np.unique(d['et_day'][d['rth']]).tolist())
    tdays=set()
    for x in alltr:
        d=dsmap[x['ds']]; tdays.add(int(d['et_day'][x['setup']['decision_i']]))
    res['active_days']=len(active); res['trade_days']=len(tdays)
    res['active_day_cov']=round(100.0*len(tdays&active)/max(len(active),1),1)
    chunks_out=[]
    if alltr and chunks>1:
        edges=np.linspace(t0,t1,chunks+1)
        for k in range(chunks):
            lo,hi=edges[k],edges[k+1]; ct=[x for x in alltr if lo<=x['entry_time']<hi]
            mm=to_metric(ct); chunks_out.append({'trades':mm['trades'],'pf':mm['profit_factor'],'wr':mm['win_rate'],'exp':mm['expectancy']})
    res['chunks']=chunks_out; res['chunks_positive']=sum(1 for ch in chunks_out if ch['trades']>0 and ch['pf']>1.0)
    res['per_dataset']={k:to_metric(v) for k,v in per.items()}; res['mgmt']=mgmt_by_kind
    return res
def desc_res(r):
    a,tr,va,te=r['all'],r['train'],r['val'],r['test']
    return (f"n={a['trades']} PF={a['profit_factor']:.2f} exp={a['expectancy']:+.3f} WR={a['win_rate']:.1f} "
            f"cov={r['active_day_cov']:.0f}% pos={r['positive_datasets_pct']:.0f}% ch={r['chunks_positive']}/5 | "
            f"train PF={tr['profit_factor']:.2f}/n{tr['trades']} val PF={va['profit_factor']:.2f}/n{va['trades']} test PF={te['profit_factor']:.2f}/n{te['trades']}")
def build_pool(ds, tf, window, H, embargo_ms=86_400_000):
    feats=[]; times=[]; lend=[]; raw=[]; cost=[]; syms=[]; days=[]; inds=[]; names=[]
    for si,d in enumerate(ds):
        fl=fl_features(d); F=fl['F']; c=d['c']; atr=d['atr']; t=d['t']; n=len(c)
        atr_s=np.maximum(atr,1e-12)
        mask=(d['et_wd']<5)&(d['et_min']>=int(window[0]))&(d['et_min']<int(window[1]))
        mask &= (np.arange(n)>=200)
        valid_idx=np.flatnonzero(mask)
        valid_idx=valid_idx[valid_idx+H<n]
        if len(valid_idx)==0: continue
        rr=(c[valid_idx+H]-c[valid_idx])/atr_s[valid_idx]
        cc=(d['cost_abs'] if d['cost_abs']>0 else d['cost_frac']*c[valid_idx])/atr_s[valid_idx]
        feats.append(F[valid_idx]); times.append(t[valid_idx]); lend.append(t[valid_idx+H])
        raw.append(rr.astype(np.float32)); cost.append(cc.astype(np.float32))
        syms.append(np.full(len(valid_idx),si,dtype=np.int16)); days.append(d['et_day'][valid_idx].astype(np.int32))
        inds.append(valid_idx.astype(np.int32)); names.append(np.full(len(valid_idx),d['name'],dtype=object))
    if not feats: return None
    dir_mask=fl_features(ds[0])['dir_mask']
    pool={'F':np.vstack(feats).astype(np.float32),'time':np.concatenate(times).astype(np.int64),
          'label_end':np.concatenate(lend).astype(np.int64),'raw':np.concatenate(raw),
          'cost':np.concatenate(cost),'sym':np.concatenate(syms),'day':np.concatenate(days),
          'idx':np.concatenate(inds),'ds':np.concatenate(names),'dir_mask':dir_mask,'tf':tf,'window':window,'H':H}
    return pool
def compute_analog_stats(ds, setups_by_ds, tf, window, H, K_list=(10,20,40), embargo_ms=86_400_000, min_pool=10, max_pool=30000):
    pool=build_pool(ds,tf,window,H,embargo_ms); stats={'H':H,'window':window,'K_list':K_list,'pool_size':0 if pool is None else len(pool['time'])}
    if pool is None:
        for setups in setups_by_ds.values():
            for stp in setups: stp.setdefault('analog',{}).setdefault(str(H),{})
        return stats
    dm=pool['dir_mask']; Fp=pool['F']; times=pool['time']; lend=pool['label_end']; raw=pool['raw']; cost=pool['cost']; syms=pool['sym']; days=pool['day']
    # rank/sort pool by time for capping
    order=np.argsort(times); Fp=Fp[order]; times=times[order]; lend=lend[order]; raw=raw[order]; cost=cost[order]; syms=syms[order]; days=days[order]
    dsmap={d['name']:d for d in ds}; called=0; ready=0
    for d in ds:
        fl=fl_features(d); Fd=fl['F']; t=d['t']
        for stp in setups_by_ds.get(d['name'],[]):
            di=stp['decision_i']; s=int(stp['side']); T=int(t[di])
            elig=(lend <= T - embargo_ms)
            idx=np.flatnonzero(elig)
            if len(idx)>max_pool: idx=idx[-max_pool:]
            out={'ready':False,'n_pool':int(len(idx)),'H':H}
            if len(idx)>=min_pool:
                P=Fp[idx]; x=Fd[di]
                diff=P-x[None,:]
                if s<0: diff[:,dm]*=-1.0
                dist=np.sqrt(np.mean(diff*diff,axis=1))+1e-9
                maxK=min(max(K_list),len(dist))
                top=np.argpartition(dist,maxK-1)[:maxK]
                top=top[np.argsort(dist[top])]
                dtop=dist[top]; sims=np.exp(-dtop)
                rawtop=raw[idx[top]]; costtop=cost[idx[top]]
                net=s*rawtop-costtop; win=(net>0).astype(float)
                for K in K_list:
                    kk=min(int(K),len(top)); w=sims[:kk]+1e-9
                    out[str(K)]={'fam':float(np.mean(sims[:kk])),'wr':float(np.sum(w*win[:kk])/np.sum(w)),
                        'edge':float(np.sum(w*net[:kk])/np.sum(w)),'n':kk,'dist':float(np.mean(dtop[:kk])),
                        'syms':int(len(np.unique(syms[idx[top[:kk]]]))),'days':int(len(np.unique(days[idx[top[:kk]]]))),
                        'top_win':float(np.mean(win[:kk])),'top_edge':float(np.mean(net[:kk]))}
                out['ready']=True; ready+=1
            stp.setdefault('analog',{}).setdefault(str(H),{})
            for K in K_list:
                if str(K) in out: stp['analog'][str(H)][str(K)]=out[str(K)]
            stp['analog'][str(H)]['meta']={'ready':out['ready'],'n_pool':out['n_pool']}
            called+=1
    stats['called']=called; stats['ready']=ready
    return stats

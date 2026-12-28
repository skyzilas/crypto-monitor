import statistics as st, datetime as dt
# Copied from bt85/det.py (GB-85 backtest detector), 2026-12-28.
from zoneinfo import ZoneInfo
V=ZoneInfo('Europe/Vilnius')
H2=7200000

def bars2h(k, upto):
    """completed 2h bars from 5m candles k[0..upto] (inclusive). returns list of (start,o,h,l,c,turn)"""
    out=[]; cur=None
    for r in k[:upto+1]:
        b=r[0]-r[0]%H2
        if cur is None or cur[0]!=b:
            if cur: out.append(cur)
            cur=[b,r[1],r[2],r[3],r[4],r[6]]
        else:
            cur[2]=max(cur[2],r[2]); cur[3]=min(cur[3],r[3]); cur[4]=r[4]; cur[5]+=r[6]
    if cur: out.append(cur)
    # drop last if not complete (bar end > close time of candle upto)
    if out and out[-1][0]+H2 > k[upto][0]+300000:
        out=out[:-1]
    return out

def ma(c,i,n):
    return sum(c[i-n+1:i+1])/n if i>=n-1 else None

def oi_at(oi, ts):
    t=ts-ts%900000
    for back in (0,900000,1800000):
        if t-back in oi: return t-back, oi[t-back]
    return t, None

def oich(oi, ts, hours):
    t,o0=oi_at(oi, ts)
    o1=oi.get(t-int(hours*3600000))
    return (o0/o1-1)*100 if o0 and o1 else None

def base_turn(k,i):
    w=[r[6] for r in k[max(0,i-51):i-3]]
    return st.median(w) if w else 0

def bb_upper(k, i, n=20):
    if i < n - 1:
        return None
    cs = [r[4] for r in k[i-n+1:i+1]]
    m = sum(cs) / n
    sd = st.pstdev(cs)
    return m + 2 * sd

def compression(k, i, P):
    """Look at completed 2h bars. Returns dict if a tight MA compression existed recently."""
    b=bars2h(k,i)
    if len(b)<32: return None
    c=[x[4] for x in b]
    n=len(b)
    best=None
    for j in range(max(28, n-P['comp_lookback_2h']), n):
        m=[ma(c,j,7),ma(c,j,14),ma(c,j,28)]
        spr=(max(m)/min(m)-1)*100
        if spr<=P['comp_ma_spread_pct']:
            best=j  # latest compressed bar
    if best is None: return None
    # range of the consolidation: last comp_range_2h completed bars ending at the latest bar
    w=b[max(0,n-P['comp_range_2h']):n]
    return {'bar':best,'hi':max(x[2] for x in w),'lo':min(x[3] for x in w),
            'spread':None,'bars':b}

def detect(sym, k, i, oi, P):
    """Evaluate closed candle i. Returns list of signal dicts (setup detectors only)."""
    out=[]
    if i<300: return out
    px=k[i][4]; ts=k[i][0]
    ch24=(px/k[i-288][4]-1)*100
    bt=base_turn(k,i)
    vr4=sum(r[6] for r in k[i-3:i+1])/(4*bt) if bt else 0
    turn1h=sum(r[6] for r in k[i-11:i+1])
    comp=compression(k,i,P)
    # ---------- LONG: compression -> breakout above range ----------
    if comp and P['min_ch24_pct'] <= ch24 < P['max_ch24_pct']:
        hi=comp['hi']
        # fresh: close above range high, and no close above it in the previous fresh_bars candles
        if px>hi and (px/hi-1)*100<=P['max_ext_pct'] and all(k[j][4]<=hi for j in range(i-P['fresh_bars'],i)):
            b2=bars2h(k,i); c2=[z[4] for z in b2]
            mspr=None
            if len(c2)>=28:
                mspr=min((max(q)/min(q)-1)*100 for q in ([ma(c2,j,n) for n in (7,14,28)] for j in range(max(27,len(c2)-6),len(c2))))
            body=(k[i][4]/k[i][1]-1)*100
            tight = mspr is not None and mspr<=P['comp_tight_spread_pct']
            bbu = bb_upper(k, i)
            not_stretched = (body <= P['max_body_pct']) and (bbu is None or px <= bbu * P['max_bb_mult'])
            if vr4>=P['comp_vol_ratio'] and turn1h>=P['min_turn_1h'] and tight and body>=P['comp_min_body_pct'] and not_stretched:
                out.append({'symbol':sym,'direction':'LONG','setup':'compression','price':px,'level':hi,
                            'vr4':vr4,'ch24':ch24,'i':i,'ts':ts,
                            'invalidation':min(r[3] for r in k[i-23:i+1])})
    # ---------- LONG: fresh breakout above prior 24h high with volume + rising OI ----------
    hi24=max(r[2] for r in k[i-288:i-3])
    if px>hi24 and (px/hi24-1)*100<=P['max_ext_pct'] and all(k[j][4]<=hi24 for j in range(i-P['fresh_bars'],i)) and ch24<P['max_ch24_pct']:
        o1=oich(oi,ts,1); o2=oich(oi,ts,2)
        oi_ok=(o1 is not None and o1>=P['bo_oi_1h']) or (o2 is not None and o2>=P['bo_oi_2h'])
        body=(k[i][4]/k[i][1]-1)*100
        bbu = bb_upper(k, i)
        not_stretched = (body <= P['max_body_pct']) and (bbu is None or px <= bbu * P['max_bb_mult'])
        if vr4>=P['bo_vol_ratio'] and oi_ok and turn1h>=P['min_turn_1h'] and body>=P['bo_min_body_pct'] and ch24>=P['bo_min_ch24_pct'] and not_stretched:
            out.append({'symbol':sym,'direction':'LONG','setup':'breakout','price':px,'level':hi24,
                        'vr4':vr4,'ch24':ch24,'i':i,'ts':ts,'oi1h':o1,'oi2h':o2,
                        'invalidation':min(r[3] for r in k[i-23:i+1])})
    # ---------- SHORT: breakdown after a pump ----------
    b=bars2h(k,i)
    if len(b)>=32:
        c2=[x[4] for x in b]; n=len(b)
        m7=ma(c2,n-1,7); m14=ma(c2,n-1,14)
        # recent peak within last peak_lookback hours
        lb=P['peak_lookback_h']*12
        seg=k[i-lb:i+1]
        pk=max(range(len(seg)),key=lambda j: seg[j][2]); peak=seg[pk][2]; pk_i=i-lb+pk
        base=min(r[3] for r in k[max(0,pk_i-288):pk_i+1])
        pump=(peak/base-1)*100 if base else 0
        drop=(1-px/peak)*100
        above_base=(px/base-1)*100 if base else 0
        hrs_since_peak=(i-pk_i)/12
        if pump>=P['short_min_pump_pct'] and P['short_min_drop_pct']<=drop<=P['short_max_drop_pct'] \
           and above_base>=P['short_min_above_base_pct'] and hrs_since_peak>=P['short_min_h_after_peak']:
            below = px<m7 and (not P['short_need_ma14'] or px<m14)
            # fresh loss: previous candle close was above MA7 (approx with same MA) or within fresh window crossed
            prev_above = any(k[j][4]>=m7 for j in range(i-P['fresh_bars'],i))
            sup=min(r[3] for r in k[i-P['short_support_bars']:i])
            broke_sup = px<sup
            sbody=(k[i][1]/k[i][4]-1)*100
            if below and prev_above and (broke_sup or not P['short_need_support']) and vr4>=P['short_vol_ratio'] and turn1h>=P['min_turn_1h'] and sbody>=P['short_min_body_pct']:
                out.append({'symbol':sym,'direction':'SHORT','setup':'breakdown','price':px,'level':m7,
                            'vr4':vr4,'ch24':ch24,'i':i,'ts':ts,'peak':peak,'base':base,'drop':drop,
                            'above_base':above_base,'invalidation':max(r[2] for r in k[i-23:i+1])})
    # SHORT fresh break below prior 24h low with volume + OI rising (new shorts) -- symmetric breakout
    lo24=min(r[3] for r in k[i-288:i-3])
    if not P.get('use_breakdown24'):
        lo24=None
    if lo24 is not None and px<lo24 and (lo24/px-1)*100<=P['max_ext_pct'] and all(k[j][4]>=lo24 for j in range(i-P['fresh_bars'],i)) and ch24>-P['max_ch24_pct']:
        o1=oich(oi,ts,1); o2=oich(oi,ts,2)
        oi_ok=(o1 is not None and o1>=P['bo_oi_1h']) or (o2 is not None and o2>=P['bo_oi_2h'])
        if vr4>=P['bo_vol_ratio'] and oi_ok and turn1h>=P['min_turn_1h']:
            out.append({'symbol':sym,'direction':'SHORT','setup':'breakdown24','price':px,'level':lo24,
                        'vr4':vr4,'ch24':ch24,'i':i,'ts':ts,'oi1h':o1,
                        'invalidation':max(r[2] for r in k[i-23:i+1])})
    return out

DEFAULT=dict(comp_lookback_2h=6, comp_ma_spread_pct=1.5, comp_range_2h=12, comp_vol_ratio=2.0, comp_tight_spread_pct=1.3, comp_min_body_pct=0.5, min_ch24_pct=1.0,
             max_ext_pct=1.0, max_body_pct=1.6, max_bb_mult=1.005, fresh_bars=6, max_ch24_pct=6.0, min_turn_1h=30000,
             bo_vol_ratio=3.0, bo_oi_1h=2.0, bo_oi_2h=3.0, bo_min_body_pct=0.5, bo_min_ch24_pct=1.5,
             peak_lookback_h=24, short_min_pump_pct=15.0, short_min_drop_pct=2.0, short_max_drop_pct=8.0,
             short_min_above_base_pct=10.0, short_min_h_after_peak=1.0, short_need_ma14=False,
             short_support_bars=12, short_need_support=True, short_vol_ratio=1.5, short_min_body_pct=0.8, use_breakdown24=False)

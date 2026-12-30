# -*- coding: utf-8 -*-
"""장비 없이 듀얼광 흐름을 시험한다 (dry-run + 모의 2400).
저장소 폴더에서 32비트 Python으로 실행: python test_dual.py
설정과 세션을 건드리지 않도록 임시 폴더에 복사해서 돌린다. 화면이 잠깐 뜬다."""
import glob, os, shutil, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="dual_test_")
for f in glob.glob(os.path.join(HERE, "*.py")) + glob.glob(os.path.join(HERE, "*.json")):
    shutil.copy(f, TMP)
os.chdir(TMP)
sys.path.insert(0, TMP)
import tkinter as tk, pd_iv_station as D
B=D
msgs=[]
for n in('showerror','showwarning','showinfo','askyesno'): setattr(D.messagebox,n,lambda t='',m='',n=n,**k:(msgs.append((n,t,m)),True)[1])
q=D.App(); q.dry_run.set(True); q.update()
def pump(c,t=20):
    e=time.time()+t
    def chk():
        q.quit() if (not c() or time.time()>e) else q.after(10,chk)
    q.after(20,chk); q.mainloop(); q.after(80,q.quit); q.mainloop(); assert not c(),'timeout'
q.nb.select(q._run_tab); q.update()
q.start_dual(['B']); print(msgs.pop())
q.live_pct_var.set(0)
if not q.led_presets.get('940nm',{}).get('OD0'):
    q.led_presets['940nm']={'OD0':[{'label':'500 uW','percent':41.4}]}; q._refresh_od_options()
q.connect_smu(); q.connect_led(); q.toggle_tl(); q.start_session()
sim=q.tl.inst; led=q.led; lit=set()
o1,o2=led.turn_on,led.off
led.turn_on=lambda ch,p,*a:(lit.add('A'),o1(ch,p,*a)); led.off=lambda ch:(lit.discard('A'),o2(ch))
seen=[]
def sweep(sc,ch,ms,a,b,s,c,r):
    seen.append((('A' in lit),sim.out,sim.lev)); time.sleep(.3)
    if q._abort_evt.is_set(): raise B.MeasurementAborted()
    if boom: raise RuntimeError('sweep fail')
    k=1e-9+2e-6*('A' in lit)+1e-6*sim.out
    return [(a+i*s,(a+i*s)*k+1e-9,'N') for i in range(int(round((b-a)/s))+1)]
boom=False; q._do_sweep=sweep; q.tl_settle.set('0.1')
q.tl_ma.set('50'); q._tl_ma_changed(); q.tl_on(); q.update(); print(q.tl_state['text'])
q._ask_focused=lambda *a,**k:'500 uW'; q.tl_add_preset(); assert q.tl_combo.get()=='500 uW (50 mA)'
q._run_worker(q._measure_dark,'same',what='d'); pump(lambda:q.busy); assert seen[-1][:2]==(False,False),seen
q.start_dual(['A','B','AB']); pump(lambda:q.busy); q.update()
print(seen,[t['label'] for t in q.session.traces]); assert [s[:2] for s in seen[-3:]]==[(True,False),(False,True),(True,True)]
assert not sim.out and not lit
print(open(q.session.dir+'/light_log.csv',encoding='utf-8-sig').read())
print(q.session.bracket_code(), q.session.export_excel(TMP))
n=len(q.session.traces); boom=True; q.start_dual(['AB']); pump(lambda:q.busy); assert not sim.out and not lit and len(q.session.traces)==n
boom=False; q.start_dual(['A','B','AB']); q.after(700,q._abort_evt.set); pump(lambda:q.busy); assert not sim.out and not lit; print('abort traces',len(q.session.traces)-n)
q.tl_led.set('530'); q._tl_led_changed(); q.tl_ma.set('1001'); q.start_dual(['B']); print(msgs[-1]); assert not q.busy and '1000 mA' in msgs[-1][1]+msgs[-1][2]
q.tl_ma.set('200'); q._tl_ma_changed(); q.tl_on(); assert sim.rang==1.0 and abs(sim.lev)==.2; q.tl_ma.set('5'); q._tl_ma_changed(); assert sim.rang==.01 and abs(sim.lev)==.005; q.tl_ma.set('90'); q._tl_ma_changed(); assert sim.rang==.1 and abs(sim.lev)==.09; q.tl_off_clicked(); assert not sim.out
q.tl_ma.set('20'); q.start_dual(['B']); pump(lambda:q.busy); assert seen[-1][2]==-0.02
# 2400 off 실패
w=sim.write
def bad(c):
    if c==':OUTP OFF' and fail[0]: raise IOError('gpib lost')
    w(c)
fail=[False]; sim.write=bad
q.tl_led.set('625'); q._tl_led_changed(); q.start_dual(['B','AB']); q.after(500,lambda:fail.__setitem__(0,True)); m=len(q.session.traces); pump(lambda:q.busy); time.sleep(.1);q.update(); print(msgs[-1]); print('A off',not lit)
fail[0]=False; sim.write=w

# ---------------- I-T 듀얼광: 4200만 가짜로 바꾸고 실제 측정 경로를 그대로 탄다
import csv, json
class FakeSMU:
    dry=False; aborted=0
    def __getattr__(s,n): return lambda *a,**k: None
    def setup_measure_it(s,d,dt,n,names): s.n,s.dt=n,dt
    def trigger(s): s.t0=time.time()
    def read_point(s,name,k): return 1e-9
    def wait_done(s,**k): return True
    def abort(s): s.aborted+=1
    def fetch_with_status(s,name): return [(1e-9*(k+1),'N') for k in range(s.n)]
    def fetch(s,name): e=time.time()-s.t0; return [e*k/(s.n-1) for k in range(s.n)]
real=q.smu; smu=q.smu=FakeSMU()
hist=[]; o_on,o_off=led.turn_on,led.off
def rec(): hist.append(('A' in lit, sim.out and round(abs(sim.lev),4)))
led.turn_on=lambda *a:(o_on(*a),rec()); led.off=lambda ch:(o_off(ch),rec())
def simw(c): w(c); (c.startswith(':OUTP') or c.startswith(':SOUR:CURR:LEV')) and rec()
sim.write=simw
q.led_presets['940nm']['OD2']=[{'label':'2 uW','percent':14.9},{'label':'1 uW','percent':9.0},{'label':'5 uW','percent':25.0}]
q.tl_store.data['station_presets']['625']=[{'label':'2 uW','mA':27},{'label':'0.4 uW','mA':6}]
q.nb.select(q._it_tab); q.it_mode_sel.set('dual'); q.it_od_var.set('OD2'); q.led_ramp_var.set('0.02')
for k,v in dict(pre_s=.2,steady_s=.3,on_s=.2,off_s=.2,post_s=.2).items(): q.it_times[k].set(str(v))
q.it_interval_var.set('0.05'); q.it_dual_bias_var.set('−1, +1'); q.it_repeat_var.set(True)
q.it_sel[q._it_sel_key('A')]=['1 uW (9 %)','2 uW (14.9 %)']; q._refresh_it_plan(); q.update()
print(q.it_start_btn['text']); assert '7회' in q.it_start_btn['text']      # (끔, 6, 27) x 2 + 1
assert q.it_dual_range_var.get()=='10uA'
strip=[]; o_txt=q._light_texts
def spy(): r=o_txt(); strip.append(tuple(v[0] for v in r.values())); return r
q._light_texts=spy
def run(): hist.clear(); q._start_it(); assert q.busy,msgs[-1]; pump(lambda:q.busy,60); assert not sim.out and not lit
run(); tr=q.it_session.traces; print([x['label'] for x in tr])
assert [x['label'] for x in tr]==['940 nm OD2 + B off -1V','940 nm OD2 + 625 nm 6 mA -1V','940 nm OD2 + 625 nm 27 mA -1V',
  '940 nm OD2 + B off 1V','940 nm OD2 + 625 nm 6 mA 1V','940 nm OD2 + 625 nm 27 mA 1V','940 nm OD2 + B off -1V repeat']
ev=tr[2]['events']; print(*ev,sep='\n')
assert [e[1] for e in ev]==['dark','steady','1 uW (9.0%)','steady','2 uW (14.9%)','steady','dark']
assert [(e[2],e[3],e[8],e[9]) for e in ev]==[(0,'',0,0),(0,'',0,1),(9.0,'1 uW',1,1),(0,'',0,1),(14.9,'2 uW',1,1),(0,'',0,1),(0,'',0,0)]
assert all(e[5]==27 and abs(e[6]-27)<.01 for e in ev[1:6]) and [e[4] for e in ev]==['']+['625']*5+['']
assert any('동시' in ' '.join(x) and '눈에 안 보임' in x[0] and '27 mA' in x[1] and 'Bias +1 V' in x for x in strip), strip[:5]
# 점멸하는 동안 고정광이 꺼지지 않는다: 27 mA 측정 하나만 따로 재서 확인
q.it_dual_bias_var.set('1'); q.it_repeat_var.set(False); q.it_sel[q._it_sel_key('B')]=['2 uW (27 mA)']; run()
on=[k for k,h in enumerate(hist) if h[1]==.027]; mid=hist[on[0]:on[-1]+1]; assert all(h[1]==.027 for h in mid) and [h[0] for h in mid if h[0]] , hist
with open(tr[-1]['events_path']) as f: rows=list(csv.reader(f))
assert rows[0]==D.IT_EVENT_HEAD and rows[0][:4]==['Elapsed (s)','Segment','LED (%)','Preset'] and len(rows[3])==11 and rows[0][10]=='B preset' and rows[2][10]=='2 uW' and rows[2][7]==''
# A 고정 · B 점멸: 점멸할 때 A의 off가 불리지 않는다
q.it_role_var.set('A'); q.it_sel[q._it_sel_key('A')]=['2 uW (14.9 %)']; run(); r=tr[-1]; print(r['label']); print(*r['events'],sep='\n')
on=[k for k,h in enumerate(hist) if h[0]]; assert all(h[0] for h in hist[on[0]:on[-1]+1]) and any(h[1] for h in hist)
assert [e[8:10] for e in r['events']]==[[0,0],[1,0],[1,1],[1,0],[1,1],[1,0],[0,0]] and r['events'][2][2:4]==[14.9,'2 uW']
q.it_role_var.set('B')
q.it_sel[q._it_sel_key('B')]=['2 uW (27 mA)']; run()
x=q.it_session.export_excel(TMP,'S'); import openpyxl; wb=openpyxl.load_workbook(x); S=[[c.value for c in r] for r in wb['Summary']]
print(S[0],S[-1],sep='\n'); assert S[0][:10]==["Sheet","Label","Range I","Bias (V)","Interval (s)","Time source","Wavelength","OD","Presets","LED ramp (s)"]
assert S[-1][10:17]==['dual','B','625','27',None,None,'2 uW'] and [c.value for c in wb['IT1'][1]][:8]==['Time (s)','Current (A)','Status',None]+D.IT_EVENT_HEAD[:4]
j=json.load(open(q.it_session.dir+'/session.json',encoding='utf-8')); assert j['traces'][-1]['b_set_mA']==[27] and j['traces'][-1]['steady_light']=='B'
# 중단: 끝난 측정은 남고 둘 다 꺼진다
q.it_sel[q._it_sel_key('B')]=['0.4 uW (6 mA)','2 uW (27 mA)']; n=len(tr); q.after(2200,q._abort_evt.set); run(); print('중단 후',len(tr)-n); assert len(tr)-n==1 and smu.aborted
# 측정 중 B 전류가 달라짐: 저장하지 않고 나머지도 멈춤
n=len(tr); o_read=q.tl.read
cnt=[0]
def drift(): cnt[0]+=1; v,i,t=o_read(); return (v,i*(.9 if cnt[0]>1 else 1),t)
q.tl.read=drift; run(); print(msgs[-1]); assert len(tr)==n and '달라졌' in msgs[-1][2]
q.tl.read=o_read
# 측정 중 오류, 2400 끄기 실패
def boomf(*a): raise RuntimeError('fetch fail')
smu.fetch_with_status=boomf; run(); assert len(tr)==n; del smu.fetch_with_status
fail[0]=True; sim.write=bad; hist.clear(); q._start_it(); pump(lambda:q.busy,60); print(msgs[-2:]); assert not lit and len(tr)<=n+1 and any('끄지 못' in m[1] for m in msgs[-3:])
fail[0]=False; sim.write=w; q.tl.off()
# 큰 전류도 묻지 않고 켠다. 4 V를 넘을 때만 묻고, 거절하면 켜지 않는다
yes=D.messagebox.askyesno; ans=[False]; D.messagebox.askyesno=lambda t='',m='',**k:(msgs.append(('askyesno',t,m)),ans[0])[1]
n0=len(msgs); q.tl_ma.set('150'); q.tl_on(); assert sim.out and len(msgs)==n0
q.tl_ma.set('600'); q._tl_ma_changed(); assert not sim.out and '4 V' in msgs[-1][2] and len(msgs)==n0+1
q._tl_presets().append({'label':'big','mA':600}); q.it_sel[q._it_sel_key('B')]=['0.4 uW (6 mA)','big (600 mA)']; n=len(tr); q.smu=smu
run(); assert len(tr)==n+1 and '4 V' in ' '.join(m[2] for m in msgs[-2:])      # 거절: 앞 조건만 저장
ans[0]=True; q._abort_evt.clear(); n=len(tr); run(); assert len(tr)==n+2 and tr[-1]['events'][1][6]==600 and '625' in q._tl_over, msgs[-3:]
n1=len(msgs); q.tl_on(); q.update(); assert sim.out and sim.prot==10 and len(msgs)==n1 and '초과' in q._light_texts()['B'][0]; print(q._light_texts()['B'][0])
q.tl_ma.set('20'); q._tl_ma_changed(); assert '초과' not in q._light_texts()['B'][0]; q.tl_off_clicked()
# I-V: 측정 중에 묻고, 허용하면 그 단계를 다시 잰다
q._tl_over.clear(); q.smu=real; q.nb.select(q._run_tab); q.tl_ma.set('600'); m=len(q.session.traces); q.start_dual(['B']); pump(lambda:q.busy); assert len(q.session.traces)==m+1 and not sim.out
q._tl_over.clear(); ans[0]=False; q.start_dual(['B']); pump(lambda:q.busy); assert len(q.session.traces)==m+1 and not sim.out; q.tl_ma.set('20')
# 값만 수정: 이름과 I-T에서 고른 세기를 유지하고, 많이 달라지면 묻는다
q.wl_var.set(D.WL_DISPLAY['940nm']); q.od_var.set('OD2'); P=q.led_presets['940nm']['OD2']; k=[x['label'] for x in P].index('2 uW'); q.pct_combo.current(k); q._on_preset_selected()
ka=[x for x in q.it_sel if '|A|' in x and x.endswith('OD2')]; assert any('2 uW (14.9 %)' in q.it_sel[x] for x in ka)
q.live_pct_var.set(15.6); n1=len(msgs); q.update_led_preset(); assert P[k]=={'label':'2 uW','percent':15.6} and q.pct_combo.get()=='2 uW (15.6 %)' and len(msgs)==n1
assert any('2 uW (15.6 %)' in q.it_sel[x] for x in ka) and not any('2 uW (14.9 %)' in q.it_sel[x] for x in ka)
q.live_pct_var.set(60); ans[0]=False; q.update_led_preset(); assert P[k]['percent']==15.6 and '15.6 %' in msgs[-1][2]; ans[0]=True
q.tl_led.set('625'); q._tl_led_changed(); T=q._tl_presets(); k=[x['label'] for x in T].index('2 uW'); q.tl_combo.current(k); q._tl_preset_picked(); q.it_sel['steady|B|625']=['2 uW (27 mA)']
q.tl_ma.set('28.4'); q._tl_ma_changed(); assert '바꾸는 중' in q.tl_combo.get() and q.tl_combo.current()<0; q.tl_ma.set('29'); q._tl_ma_changed(); q.tl_update_preset()
assert T[k]=={'label':'2 uW','mA':29.0} and q.tl_combo.current()==k and q.it_sel['steady|B|625']==['2 uW (29 mA)']
assert json.load(open(D.LED2400_CONFIG_FILE,encoding='utf-8'))['station_presets']['625'][k]['mA']==29.0
q._ask_focused=lambda *a,**kw:'2.1 uW'; q.tl_rename_preset(); assert T[k]=={'label':'2.1 uW','mA':29.0}; q._ask_focused=lambda *a,**kw:'2 uW'; q.tl_rename_preset()
q.tl_ma.set('27'); q._tl_ma_changed(); q.tl_update_preset(); assert q.it_sel['steady|B|625']==['2 uW (27 mA)']; q.tl_ma.set('20')
# 범례는 두 줄까지만
h=[]; o=q._draw_legend; q._draw_legend=lambda *a,**k:(h.append(o(*a,**k)),h[-1])[1]; q.nb.select(q._it_tab); q.update(); q._redraw_it_plot(); em=q.winfo_fpixels('1p')
print('범례 높이',h[-1],'곡선',len(tr)); assert h[-1]<=11*em*(2.2+1.6)+1 and len(tr)>12
assert any('생략' in q.it_canvas.itemcget(i,'text') for i in q.it_canvas.find_all() if q.it_canvas.type(i)=='text')
D.messagebox.askyesno=yes; q.tl_single_var.set(True); q._set_tl_wiring(); assert q.tl_store.led('530')['polarity']==1
D.messagebox.askyesno=None; q.tl_on(); assert sim.out; q.tl_off_clicked(); D.messagebox.askyesno=yes
q.tl_single_var.set(False); q._set_tl_wiring(); assert q.tl_store.led('530')['polarity']==-1
# Dark 전에 켜 둔 BioLED를 끈다
q.nb.select(q._run_tab); q.smu=real; q.live_pct_var.set(20); q.live_on(); assert led.lit; seen.clear(); q._run_worker(q._measure_dark,'same',what='d'); pump(lambda:q.busy); assert seen==[(False,False,0.0)],seen
# 측정 중에 창을 닫아도 둘 다 꺼진다
led.turn_on,led.off=o1,o2; q.tl_ma.set('50')
q.smu=smu; q.it_sel[q._it_sel_key('B')]=['2 uW (27 mA)']; q._start_it(); q.after(900,q.quit); q.mainloop(); assert sim.out
q.destroy(); time.sleep(.5); assert not sim.out and not led.lit and sim.log[-1]=='CLOSE'
print('ALL OK')

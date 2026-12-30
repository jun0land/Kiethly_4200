# -*- coding: utf-8 -*-
"""장비 없이 듀얼광 흐름을 시험한다 (dry-run + 모의 2400).
저장소 폴더에서 실행: py -3-32 test_dual.py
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
fail[0]=False
q.tl_on(); q.destroy(); assert not sim.out and sim.log[-1]=='CLOSE'; print('ALL OK',[m for m in msgs if m[0]=='showerror'])

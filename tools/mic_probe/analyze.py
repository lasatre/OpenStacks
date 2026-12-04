import sys,numpy as np,wave,json
raw=sys.argv[1]; rate=int(sys.argv[2]); name=sys.argv[3]
x=np.frombuffer(open(raw,'rb').read(),dtype='<i2').astype(float)
w=wave.open(name+'.wav','wb'); w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(x.astype('<i2').tobytes()); w.close()
def st(seg):
    if len(seg)==0: return {}
    rms=float(np.sqrt(np.mean(seg**2))); pk=float(np.max(np.abs(seg)))
    X=np.abs(np.fft.rfft(seg*np.hanning(len(seg)))); f=np.fft.rfftfreq(len(seg),1/rate)
    return dict(rms=round(rms,1),peak=pk,dom_hz=round(float(f[np.argmax(X[1:])+1]),1))
n=len(x); win=rate//2
out={'seconds':round(n/rate,2),'overall':st(x),'windows':[]}
for i in range(0,n-win+1,win): out['windows'].append((round(i/rate,1),st(x[i:i+win])))
json.dump(out,open(name+'.json','w'),indent=1)
print(name,'secs',out['seconds'],'overall',out['overall']); print(' windows rms:',[(t,w['rms']) for t,w in out['windows']])
try:
    import matplotlib; matplotlib.use('Agg'); import matplotlib.pyplot as plt
    fig,ax=plt.subplots(2,1,figsize=(9,6)); ax[0].plot(np.arange(n)/rate,x,lw=.3); ax[0].set_title(name+' waveform')
    ax[1].specgram(x,NFFT=1024,Fs=rate,noverlap=512); ax[1].set_ylim(0,8000); fig.tight_layout(); fig.savefig(name+'.png',dpi=80)
except Exception as e: print('no plot',e)

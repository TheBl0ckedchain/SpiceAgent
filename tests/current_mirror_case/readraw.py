import sys, glob, struct
def read(path):
    data=open(path,'rb').read()
    hdr_end=data.find(b'Binary:\n')
    ascii_=hdr_end<0
    if ascii_: hdr_end=data.find(b'Values:\n'); off=hdr_end+8
    else: off=hdr_end+8
    hdr=data[:hdr_end].decode()
    nv=int([l for l in hdr.splitlines() if l.startswith('No. Variables')][0].split(':')[1])
    npnt=int([l for l in hdr.splitlines() if l.startswith('No. Points')][0].split(':')[1])
    lines=hdr.split('Variables:\n')[1].splitlines()
    names=[l.split()[1] for l in lines[:nv]]
    vals=struct.unpack('<%dd'%(nv*npnt),data[off:off+8*nv*npnt])
    return {n:[vals[p*nv+i] for p in range(npnt)] for i,n in enumerate(names)}
lam=0.05; vgs=None
print(f"{'N':>5} {'Iref uA':>8} {'Iout@0.9 uA':>12} {'pred uA':>9} {'err%':>7} {'ratio':>7} {'Vmin(95%)':>9} {'ro MOhm':>8} {'ro pred':>8}")
for k,f in enumerate(sorted(glob.glob(sys.argv[1]+'/point_*/*.raw'))):
    d=read(f); N=1+0.25*k
    vs=d[[n for n in d if 'sweep' in n][0]]; i2=d['i(vm2)']; i1=d['i(vm1)']; vg=d['v(nref)'][0]
    j=min(range(len(vs)),key=lambda i:abs(vs[i]-0.9))
    pred=N*20*(1+lam*0.9)/(1+lam*vg)
    # compliance: first Vout where Iout >= 95% of value at 0.9 V
    vmin=next(vs[i] for i in range(len(vs)) if i2[i]>=0.95*i2[j])
    ro=(vs[j+1]-vs[j-1])/(i2[j+1]-i2[j-1])
    print(f"{N:5.2f} {i1[j]*1e6:8.3f} {i2[j]*1e6:12.4f} {pred:9.4f} {(i2[j]*1e6/pred-1)*100:7.4f} {i2[j]/i1[j]:7.4f} {vmin:9.2f} {ro/1e6:8.3f} {(1+lam*0.9)/(lam*pred*1e-6)/1e6:8.3f}")
print("Vgs(sim) =",vg)

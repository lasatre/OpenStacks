"""rawgrab.py port out.png [seconds]: raw RFB session (own parser, Raw + DesktopSize), prints size changes; saves last frame."""
import socket, struct, sys, time
from PIL import Image
port=int(sys.argv[1]); out=sys.argv[2]; secs=float(sys.argv[3]) if len(sys.argv)>3 else 3
def rn(s,n):
    b=b""
    while len(b)<n:
        d=s.recv(n-len(b))
        if not d: raise EOFError
        b+=d
    return b
s=socket.create_connection(("127.0.0.1",port),timeout=5)
rn(s,12); s.sendall(b"RFB 003.008\n"); n=rn(s,1)[0]; rn(s,n); s.sendall(b"\x01"); rn(s,4); s.sendall(b"\x01")
w,h=struct.unpack(">HH",rn(s,4)); rn(s,16); rn(s,struct.unpack(">I",rn(s,4))[0])
print("init",w,h)
s.sendall(struct.pack(">BxxxBBBBHHHBBBxxx",0,32,24,0,1,255,255,255,16,8,0))
s.sendall(struct.pack(">BxHii",2,2,0,-223))
fb=bytearray(w*h*4)
s.sendall(struct.pack(">BBHHHH",3,0,0,0,w,h))
end=time.time()+secs; s.settimeout(1.0)
while time.time()<end:
    try: t=rn(s,1)[0]
    except socket.timeout: continue
    if t!=0: print("msg",t); continue
    rn(s,1); nr=struct.unpack(">H",rn(s,2))[0]
    for _ in range(nr):
        x,y,rw,rh,enc=struct.unpack(">HHHHi",rn(s,12))
        if enc==-223:
            print("DesktopSize",rw,rh,"(was %dx%d)"%(w,h)); w,h=rw,rh; fb=bytearray(w*h*4)
            s.sendall(struct.pack(">BBHHHH",3,0,0,0,w,h))
        elif enc==0:
            data=rn(s,rw*rh*4)
            for r in range(rh): fb[((y+r)*w+x)*4:((y+r)*w+x+rw)*4]=data[r*rw*4:(r+1)*rw*4]
            print("raw rect",x,y,rw,rh)
    s.sendall(struct.pack(">BBHHHH",3,1,0,0,w,h))
im=Image.frombuffer("RGBA",(w,h),bytes(fb),"raw","BGRA",0,1).convert("RGB")
im.thumbnail((800,800)); im.save(out); print("saved",out,w,h)

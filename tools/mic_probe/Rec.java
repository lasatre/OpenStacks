package dev;
import android.media.AudioRecord;
import java.io.*;
// usage: Rec <seconds> <rate> <out.raw> [source]
public class Rec {
  // Android 9: AudioRecord needs an application context (opPackageName) or native_setup crashes
  static void initCtx() throws Exception {
    Class<?> atc=Class.forName("android.app.ActivityThread");
    Class.forName("android.os.Looper").getMethod("prepareMainLooper").invoke(null);
    Object at=atc.getMethod("systemMain").invoke(null);
    Object ctx=atc.getMethod("getSystemContext").invoke(at);
    Class<?> appc=Class.forName("android.app.Application");
    Object app=appc.newInstance();
    java.lang.reflect.Method m=appc.getDeclaredMethod("attach", Class.forName("android.content.Context"));
    m.setAccessible(true); m.invoke(app, ctx);
    java.lang.reflect.Field f=atc.getDeclaredField("mInitialApplication"); f.setAccessible(true); f.set(at, app);
  }
  public static void main(String[] a) throws Exception {
    int secs=Integer.parseInt(a[0]), rate=Integer.parseInt(a[1]);
    int src = a.length>3?Integer.parseInt(a[3]):1; // 1 = MIC, 6 = VOICE_RECOGNITION
    if (System.getenv("REC_CTX")!=null) initCtx();
    int min=AudioRecord.getMinBufferSize(rate,16,2);
    System.out.println("minbuf="+min);
    AudioRecord r=new AudioRecord(src,rate,16,2,Math.max(min,rate/5)*2);
    System.out.println("state="+r.getState()+" (1=initialized)");
    r.startRecording();
    FileOutputStream f=new FileOutputStream(a[2]);
    byte[] b=new byte[4096]; long end=System.currentTimeMillis()+secs*1000L; long tot=0;
    while(System.currentTimeMillis()<end){int n=r.read(b,0,b.length); if(n>0){f.write(b,0,n);tot+=n;} else if(n<0){System.out.println("read err "+n);break;}}
    r.stop(); r.release(); f.close();
    System.out.println("bytes="+tot);
  }
}

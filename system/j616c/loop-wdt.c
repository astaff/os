/* Loop watchdog feeder for the J616c. Static, no libc; runs from the initramfs.
 * Adapted from agx deployment/watchdog_linux.c. Register layout follows
 * Linux drivers/watchdog/apple_wdt.c (Dual MIT/GPL, The Asahi Linux Contributors).
 *
 *   loop-wdt --monitor   take over WD1 (armed by the patched m1n1, or arm it),
 *                        kick it on fresh /dev/kmsg records, reset the Mac after
 *                        IDLE seconds of kernel-console silence or once the hard
 *                        deadline passes (initial LIMIT, or /run/loop-wdt.deadline).
 *   loop-wdt --interactive  as --monitor, but without a hard deadline: only the
 *                        30 s kernel-console idle bound applies. Alpine's m4max-wdt
 *                        uses it when it was not booted by a loop handoff (no
 *                        handoff.env for this boot), so a healthy interactive
 *                        system is not reset, while a hung one still is.
 *   loop-wdt --reset     flush the NVMe cache, then reset the Mac now through
 *                        WD1 (no PSCI).
 *
 * Only WD1 at the captured /arm-io/wdt reg[0] is touched; never WD0 (reboot to
 * recovery). iBoot then boots the default volume, which is main macOS.
 */
typedef unsigned long u64;
typedef unsigned int u32;
struct timespec { long sec, ns; };
struct pollfd { int fd; short events, revents; };
static long sc(long n,long a,long b,long c,long d,long e,long f) {
 register long x0 __asm__("x0")=a,x1 __asm__("x1")=b,x2 __asm__("x2")=c;
 register long x3 __asm__("x3")=d,x4 __asm__("x4")=e,x5 __asm__("x5")=f;
 register long x8 __asm__("x8")=n;
 __asm__ volatile("svc #0":"+r"(x0):"r"(x1),"r"(x2),"r"(x3),"r"(x4),"r"(x5),"r"(x8):"memory","cc");return x0;
}
#define WD1_BASE 0x50836c000ul
#define REG_COUNT (0x10/4)
#define REG_ALARM (0x14/4)
#define REG_CTL   (0x1c/4)
#define HZ 24000000ul
#define IDLE_S 30ul
#define LIMIT_S 180ul
#define MAX_LIMIT_S 4500ul
static long openfile(const char *s,long flags){return sc(56,-100,(long)s,flags,0600,0,0);}
static long readfd(int fd,void *p,long n){return sc(63,fd,(long)p,n,0,0,0);}
static long writefd(int fd,const void *p,long n){return sc(64,fd,(long)p,n,0,0,0);}
static void closefd(int fd){sc(57,fd,0,0,0,0,0);}
static long length(const char *s){long n=0;while(s[n])n++;return n;}
static int equal(const char *a,const char *b){while(*a&&*a==*b){a++;b++;}return *a==*b;}
static int err(const char *s){writefd(2,s,length(s));return 2;}
static u64 nanos(void){struct timespec t; if(sc(113,1,(long)&t,0,0,0,0)<0)return 0;return (u64)t.sec*1000000000ul+t.ns;}
static void sleep_ns(long n){struct timespec t={n/1000000000l,n%1000000000l};sc(101,(long)&t,0,0,0,0,0);}
static void barrier(void){__asm__ volatile("dsb sy":::"memory");}
static char buffer[8192];
static void message(const char *s){long fd=openfile("/dev/kmsg",1|04000);if(fd>=0){writefd(fd,s,length(s));closefd(fd);}}
static int compatible(void){
 char b[512];long fd=openfile("/sys/firmware/devicetree/base/compatible",0);if(fd<0)return 0;
 long n=readfd(fd,b,sizeof(b)-1);closefd(fd);if(n<0)return 0;b[n]=0;
 int board=0,soc=0;for(long i=0;i<n;){if(equal(b+i,"apple,j616c"))board=1;if(equal(b+i,"apple,t6041"))soc=1;i+=length(b+i)+1;}
 return board&&soc;
}
/* Deadline in seconds of CLOCK_MONOTONIC, from a decimal file; 0 if absent or bad. */
static u64 read_deadline(void){
 long fd=openfile("/run/loop-wdt.deadline",0);if(fd<0)return 0;
 char b[32];long n=readfd(fd,b,sizeof(b)-1);closefd(fd);if(n<=0)return 0;
 u64 v=0;for(long i=0;i<n&&b[i]!='\n';i++){if(b[i]<'0'||b[i]>'9')return 0;v=v*10+(u64)(b[i]-'0');}
 return v;
}
/* The ANS holds acknowledged writes in a volatile cache until an NVMe flush.
 * finish()'s last flush is its sync; the FAT clean flag (umount) and the ext4
 * superblock (remount ro) are written after it, so every mount found them dirty
 * (l1-hv-stages-01..l1-hv-cpus-03). fsync on the namespace sends the flush. */
static long flush_nvme(void){
 long fd=openfile("/dev/nvme0n1",0);if(fd<0)return fd;
 long rc=sc(82,fd,0,0,0,0,0);closefd(fd);return rc;
}
static void reset_now(volatile u32 *r){
 r[REG_CTL]=4; r[REG_ALARM]=0; r[REG_COUNT]=0; barrier(); (void)r[REG_COUNT];
}
static volatile u32 *map_wd1(void){
 long mem=openfile("/dev/mem",2|04010000);if(mem<0)return 0;
 long map=sc(222,0,0x4000,3,1,mem,(long)WD1_BASE);closefd(mem);
 if(map<0&&map>=-4095)return 0;return (volatile u32 *)map;
}
/* "<6>LOOP: WD1 rate check ok|FAILED: expected=N observed=N window_ns=N" to the kernel log. */
static char *put_dec(char *d,u64 v){char t[24];int n=0;do{t[n++]=(char)('0'+v%10);v/=10;}while(v);while(n)*d++=t[--n];return d;}
static char *put_str(char *d,const char *s){while(*s)*d++=*s++;return d;}
static void rate_report(int ok,u64 expected,u64 observed,u64 window_ns){
 char m[160];char *d=m;
 d=put_str(d,ok?"<6>LOOP: WD1 rate check ok: expected=":"<3>LOOP: WD1 rate check FAILED: expected=");
 d=put_dec(d,expected);d=put_str(d," observed=");d=put_dec(d,observed);d=put_str(d," window_ns=");d=put_dec(d,window_ns);
 *d++='\n';*d=0;message(m);
}
int main(int argc,char **argv){
 int reset=argc==2&&equal(argv[1],"--reset");
 int interactive=argc==2&&equal(argv[1],"--interactive");
 if(argc!=2||(!reset&&!interactive&&!equal(argv[1],"--monitor")))return err("usage: loop-wdt --monitor|--interactive|--reset\n");
 if(!compatible())return err("loop-wdt: refusing: not an apple,j616c / apple,t6041 device tree\n");
 volatile u32 *r=map_wd1();if(!r)return err("loop-wdt: cannot map WD1\n");
 if(reset){message(flush_nvme()==0?"<6>LOOP: NVMe cache flushed\n":"<6>LOOP: NVMe flush failed\n");
  message("<6>LOOP: WD1 reset requested\n");sleep_ns(200000000);reset_now(r);sleep_ns(500000000);return err("loop-wdt: reset did not happen\n");}
 long logs=openfile("/dev/kmsg",04000);if(logs<0)return err("loop-wdt: cannot open /dev/kmsg\n");
 sc(62,logs,0,2,0,0,0); /* SEEK_END: only records from now on count as activity */
 if(sc(230,3,0,0,0,0,0)<0)return err("loop-wdt: mlockall failed\n");
 u32 inherited=r[REG_CTL];
 r[REG_ALARM]=(u32)(IDLE_S*HZ);r[REG_COUNT]=0;r[REG_CTL]=4;barrier();
 /* The 30 s idle bound is only meaningful if WD1 really counts at 24 MHz. */
 u64 a=nanos();u32 ca=r[REG_COUNT];sleep_ns(100000000);u32 cb=r[REG_COUNT];u64 b=nanos();
 u64 expected=(b-a)*24/1000,observed=(u32)(cb-ca);
 int rate_ok=a&&b>a&&observed>=expected*9/10&&observed<=expected*11/10;
 rate_report(rate_ok,expected,observed,b-a);
 /* Diagnostic since mx-aurora-gpu-16 (2026-10-27): runs 11/14/15 reset the Mac right at the m1n1->Linux
  * handoff with no evidence; this check is one of the two immediate-reset paths. A failed check is now
  * recorded in the kernel log instead of resetting: the CLOCK_MONOTONIC idle/deadline bounds below still
  * hold, and WD1 stays armed as the hardware backstop. */
 long ready=openfile("/run/loop-wdt.ready",1|0100|01000);
 if(ready<0||writefd(ready,inherited==4?"adopted\n":"armed\n",inherited==4?8:6)<0){reset_now(r);return err("loop-wdt: cannot publish readiness\n");}
 closefd(ready);
 message(inherited==4?"<6>LOOP: WD1 adopted from m1n1; 30 s kernel-console idle bound\n"
                     :"<6>LOOP: WD1 armed (was off); 30 s kernel-console idle bound\n");
 if(interactive)message("<6>LOOP: WD1 interactive: no hard deadline, idle bound only\n");
 u64 started=nanos(),last=started;
 for(;;){
  u64 t=nanos();if(!t||t-last>=IDLE_S*1000000000ul)break;
  if(!interactive){
   u64 limit=read_deadline();
   if(limit){if(limit>MAX_LIMIT_S)limit=MAX_LIMIT_S; if(t>=limit*1000000000ul)break;}
   else if(t-started>=LIMIT_S*1000000000ul)break;
  }
  struct pollfd p={(int)logs,1,0};struct timespec wait={0,100000000};
  long rc=sc(73,(long)&p,1,(long)&wait,0,8,0);
  if(rc<0&&rc!=-4)break;
  for(int i=0;i<64;i++){ /* bounded drain: a flood cannot starve the deadline */
   long n=readfd(logs,buffer,sizeof(buffer));
   if(n>0){last=nanos();r[REG_COUNT]=0;barrier();}
   else if(n==-32)continue;
   else if(n==-11||n==-4)break;
   else goto expired;
  }
 }
expired:
 message("<6>LOOP: WD1 deadline or idle bound reached; resetting\n");
 sleep_ns(200000000);reset_now(r);sleep_ns(500000000);return err("loop-wdt: reset did not happen\n");
}
__asm__(".global _start\n.type _start,%function\n_start:\nmov x29,xzr\nmov x30,xzr\nldr x0,[sp]\nadd x1,sp,#8\nbl main\nmov x8,#93\nsvc #0\nb .\n");

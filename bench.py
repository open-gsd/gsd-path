import os,subprocess,sys,time,unittest
sys.path.insert(0,os.getcwd())
class R(unittest.TextTestResult):
    def startTest(s,t): s._t=time.monotonic(); super().startTest(t)
    def stopTest(s,t):
        super().stopTest(t); print(f"\nTIME {time.monotonic()-s._t:.1f} {t.id()}",flush=True)
if len(sys.argv)==2:
    k=int(sys.argv[1]); P=[subprocess.Popen([sys.executable,"bench.py",str(k*4+i),"16"]) for i in range(4)]
    raise SystemExit(max(p.wait() for p in P))
from tests import ci_shard as c
T=[t for _,_,s in c.discover(c.TESTS,"test_dispatch_driver.py") for t in s]
r=unittest.TextTestRunner(resultclass=R).run(unittest.TestSuite(T[int(sys.argv[1])::16])); raise SystemExit(not r.wasSuccessful())

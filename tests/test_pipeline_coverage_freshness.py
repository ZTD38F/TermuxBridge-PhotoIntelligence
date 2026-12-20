"""Read-only, rate-limited coverage freshness during long stages.
Author: @dvkrum. All test state is synthetic and isolated.
"""
from __future__ import annotations
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'runtime'))
import gallery_pipeline
import pipeline_scheduler as scheduler
import dashboard_server
import gallery_bridge_tools as bridge
import gallery_ocr
import gallery_semantic
import gallery_shizuku
import gallery_taxonomy


class CoverageFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='photo-coverage-test-')
        self.addCleanup(self.temp.cleanup)
        self.state=Path(self.temp.name)
        self.status=self.state/'pipeline_status.json'
        self.p1=patch.object(scheduler,'STATUS',self.status)
        self.p2=patch.object(gallery_pipeline,'STATE_DIR',self.state)
        self.p1.start();self.p2.start()
        self.addCleanup(self.p1.stop);self.addCleanup(self.p2.stop)
        self.original_last=scheduler._LAST_COVERAGE_CHECK
        self.addCleanup(setattr,scheduler,'_LAST_COVERAGE_CHECK',self.original_last)
        scheduler._LAST_COVERAGE_CHECK=0.0

    def heartbeat(self):
        scheduler._heartbeat('ocr',{'profile':'unlimited'},
                             {'available':False,'level':100,'charging':False})

    def read(self):
        return json.loads(self.status.read_text())

    def until(self,predicate,timeout=3):
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            d=self.read()
            if predicate(d):
                return d
            time.sleep(.01)
        self.fail("Coverage callback did not finish in bounded test window")

    def test_long_stage_reads_growing_sqlite_without_writes(self):
        database=self.state/'gallery.sqlite3'
        media=self.state/'media'
        media.mkdir()
        sentinel=media/'fixture.jpg'
        sentinel.write_bytes(b'untouched')
        original=sentinel.stat()
        reads=[]
        connect=sqlite3.connect
        def trace(path,*args,**kwargs):
            reads.append((str(path),kwargs.get('uri')))
            return connect(path,*args,**kwargs)
        with patch.object(bridge,'DB_PATH',database), patch.object(bridge,'STATE_DIR',self.state), \
             patch.object(os,'statvfs',return_value=os.statvfs(self.state)), \
             patch.object(gallery_ocr,'ocr_languages',return_value=[]), \
             patch.object(gallery_semantic,'available',return_value=False), \
             patch.object(gallery_taxonomy,'semantic_available',return_value=False), \
             patch.object(gallery_shizuku,'enabled',return_value=False), \
             patch.object(gallery_shizuku,'available_cached',return_value=False):
            # Only the fixture writer creates tables and inserts progress.
            with bridge._db() as c:
                c.executemany("INSERT INTO images(id,path,name,album,size,mtime,seen) VALUES(?,?,?,'fixtures',9,1,1)",
                              [(n,f'fixture-{n}.jpg',f'fixture-{n}.jpg') for n in range(1,5)])
            scheduler.coverage()
            with bridge._db() as writer:
                def version():
                    return writer.execute("PRAGMA data_version").fetchone()[0]
                for n in range(1,3):
                    writer.execute("INSERT INTO gallery_ocr_index(image_id,size,mtime,languages,processed_at,text_length,error) "
                                   "VALUES(?,9,1,'eng',1,1,NULL)",(n,))
                    writer.commit()
                    before=version()
                    reads.clear()
                    with patch.object(sqlite3,'connect',side_effect=trace):
                        if n==2:
                            self.heartbeat()
                            interim=self.read()
                            self.assertTrue(interim['coverage_stale'])
                            self.assertEqual(interim['coverage']['ocr']['processed'],1)
                            self.assertFalse(reads)
                            scheduler._LAST_COVERAGE_CHECK-=61
                        self.heartbeat()
                        self.until(lambda _:not scheduler._COVERAGE_LOCK.locked())
                    snap=self.read()
                    self.assertFalse(snap['coverage_stale'],snap.get('coverage_refresh_error'))
                    self.assertEqual(snap['coverage']['ocr']['processed'],n)
                    self.assertTrue(reads)
                    self.assertTrue(all(path.endswith('?mode=ro') and uri for path,uri in reads))
                    self.assertEqual(version(),before)
            self.assertEqual(list(media.iterdir()),[sentinel])
            self.assertEqual(sentinel.stat().st_mtime_ns,original.st_mtime_ns)
            self.assertEqual(sentinel.read_bytes(),b'untouched')
            self.assertEqual({p.name for p in self.state.iterdir()}-{'gallery.sqlite3-wal','gallery.sqlite3-shm'},
                             {'gallery.sqlite3','pipeline_status.json','media'})

    def test_missing_index_stays_missing_in_reader(self):
        db=self.state/'missing.sqlite3'
        with patch.object(bridge,'DB_PATH',db):
            with bridge.coverage_reader():
                with self.assertRaises(sqlite3.OperationalError):
                    with bridge._db():
                        self.fail('unexpected writable database')
            self.assertFalse(db.exists())

    def test_http_and_mcp_publish_same_derived_status_without_rewriting(self):
        class FakeRequest:
            def __init__(self,path):
                self.request=f'GET {path} HTTP/1.0\r\nHost: localhost\r\n\r\n'.encode()
                self.output=bytearray()
            def makefile(self,*args,**kwargs):return io.BytesIO(self.request)
            def sendall(self,data):self.output.extend(data)
        def get(url):
            r=FakeRequest(url)
            dashboard_server.Handler(r,('127.0.0.1',1),None)
            header,body=bytes(r.output).split(b'\r\n\r\n',1)
            self.assertIn(b' 200 ',header)
            return json.loads(body)
        empty=lambda _:{}
        tools={name:({},empty) for name in ('gallery_metadata_status','gallery_visual_status',
            'gallery_semantic_status','gallery_taxonomy_status','gallery_duplicate_status',
            'gallery_source_status','gallery_settings_get','gallery_health')}
        tools['gallery_pipeline_status']=bridge.TOOLS['gallery_pipeline_status']
        now=time.time()
        cases=[
            ('RUNNING','ocr',now-5,now,True,'RUNNING'),
            ('RUNNING','metadata',now,now-1,False,'RUNNING'),
            ('RUNNING','metadata',now,now+1,True,'RUNNING'),
            ('RUNNING','metadata',now-1,None,True,'RUNNING'),
            ('RUNNING',None,now-1,now,False,'RUNNING'),
            ('COMPLETE',None,now-130,now,True,'UNVERIFIED'),
            ('COMPLETE',None,None,now,True,'UNVERIFIED'),
            ('COMPLETE',None,now+1,now,True,'UNVERIFIED'),
            ('COMPLETE',None,'Infinity',now,True,'UNVERIFIED'),
            ('COMPLETE',None,True,now,True,'UNVERIFIED'),
            ('COMPLETE',None,now-120,now,False,'COMPLETE'),
            ('COMPLETE',None,now-1,now,False,'COMPLETE')]
        with patch.dict(bridge.TOOLS,tools),patch.object(bridge,'gallery_status',empty), \
             patch.object(bridge,'gallery_ocr_status',empty), patch.object(time,'time',return_value=now):
            for state,phase,stamp,beat,stale,expected in cases:
                with self.subTest(state=state,phase=phase,stamp=stamp):
                    self.status.write_text(json.dumps({'state':state,'phase':phase,'timestamp':beat,
                        'coverage_updated_at':stamp,'coverage':{'library':4}}))
                    before=self.status.read_bytes()
                    current=bridge.TOOLS['gallery_pipeline_status'][1]({})['pipeline']
                    self.assertEqual(get('/api/status')['pipeline']['pipeline'],current)
                    self.assertEqual(get('/api/pipeline')['pipeline'],current)
                    self.assertEqual(current['coverage_stale'],stale)
                    self.assertEqual(current['state'],expected)
                    self.assertEqual(self.status.read_bytes(),before)
                    if expected=='UNVERIFIED':
                        self.assertEqual(current['reported_state'],'COMPLETE')

    def test_failed_refresh_does_not_promote_recent_counts(self):
        now=time.time()
        self.status.write_text(json.dumps({'coverage_updated_at':now-2,'coverage':{'library':4}}))
        with patch.object(scheduler,'coverage',side_effect=RuntimeError('synthetic')):
            self.heartbeat()
            self.until(lambda _:not scheduler._COVERAGE_LOCK.locked())
        self.assertTrue(self.read()['coverage_stale'])
        self.assertEqual(self.tool()['pipeline']['coverage']['library'],4)

    def test_running_stage_refreshes_coverage_once_per_minute(self):
        counts=[{'ocr':{'processed':4},'library':10},
                {'ocr':{'processed':9},'library':10}]
        hits=[]
        def fake_coverage():
            hits.append(1)
            return counts[min(len(hits)-1,1)]
        with patch.object(scheduler,'coverage',side_effect=fake_coverage):
            self.heartbeat()
            first=self.until(lambda d:d.get('coverage',{}).get('ocr',{}).get('processed')==4)
            self.assertEqual(first['coverage']['ocr']['processed'],4)
            self.assertFalse(first['coverage_stale'])
            self.assertLess(abs(first['coverage_updated_at']-time.time()),5)
            self.heartbeat()
            self.assertEqual(len(hits),1)
            self.assertEqual(self.read()['coverage']['ocr']['processed'],4)
            # Simulate a long stage without a real one-minute sleep.
            self.until(lambda _:not scheduler._COVERAGE_LOCK.locked())
            scheduler._LAST_COVERAGE_CHECK-=61
            self.heartbeat()
            self.until(lambda d:d.get('coverage',{}).get('ocr',{}).get('processed')==9)
            self.assertEqual(len(hits),2)
            self.assertEqual(self.read()['coverage']['ocr']['processed'],9)
            self.assertFalse(self.read()['coverage_stale'])

    def test_slow_coverage_query_cannot_delay_initial_heartbeat(self):
        import threading
        query_started=threading.Event()
        release_query=threading.Event()
        def simulated_slow_query():
            query_started.set()
            if not release_query.wait(3):
                raise TimeoutError('synthetic slow count')
            return {'ocr':{'processed':7}}
        with patch.object(scheduler,'coverage',side_effect=simulated_slow_query):
            before=time.monotonic()
            self.heartbeat()  # must NOT wait for the slow work
            self.assertLess(time.monotonic()-before,0.5)
            self.assertTrue(query_started.wait(1))
            transient=self.read()
            self.assertEqual(transient['state'],'RUNNING')
            self.assertEqual(transient['phase'],'ocr')
            self.assertTrue(transient['coverage_stale'])
            self.assertLess(abs(transient['timestamp']-time.time()),3)
            # A second heartbeat stays cheap while the coverage thread is busy.
            before=time.monotonic()
            self.heartbeat()
            self.assertLess(time.monotonic()-before,0.5)
            release_query.set()
            self.until(lambda d:d.get('coverage',{}).get('ocr',{}).get('processed')==7)
            self.assertFalse(self.read()['coverage_stale'])

    def test_stalled_snapshot_cannot_spawn_second_reader(self):
        import threading
        entered=threading.Event()
        release=threading.Event()
        count=[]
        def blocked():
            count.append(1)
            entered.set()
            release.wait(2)
            return {'library':1}
        with patch.object(scheduler,'coverage',side_effect=blocked):
            try:
                self.heartbeat()
                self.assertTrue(entered.wait(1))
                scheduler._LAST_COVERAGE_CHECK-=121
                self.heartbeat()
                self.assertEqual(len(count),1)
                self.assertLess(abs(self.read()['timestamp']-time.time()),2)
            finally:
                release.set()
            self.until(lambda d:d.get('coverage',{}).get('library')==1)

    def test_failure_retains_old_snapshot_and_marks_stale(self):
        self.status.write_text(json.dumps({'coverage':{'ocr':{'processed':3}},
            'coverage_updated_at':time.time()-180, 'timestamp':time.time()}))
        with patch.object(scheduler,'coverage',side_effect=RuntimeError('synthetic')):
            self.heartbeat()
            p=self.until(lambda d:d.get('coverage_refresh_error')=='COVERAGE_UNAVAILABLE')
        self.assertTrue(p['coverage_stale'])
        self.assertEqual(p['coverage']['ocr']['processed'],3)
        self.assertEqual(p['coverage_refresh_error'],'COVERAGE_UNAVAILABLE')
        self.assertEqual(p['state'],'RUNNING')
        self.assertLess(abs(time.time()-p['timestamp']),5)

    def test_pipeline_api_marks_legacy_recent_heartbeat_counts_stale(self):
        self.status.write_text(json.dumps({'ok':True,'state':'RUNNING',
            'timestamp':time.time(),'coverage':{'ocr':{'processed':3}}}))
        d=self.tool()
        p=d['pipeline']
        self.assertTrue(p['coverage_stale'])
        self.assertIsNone(p['coverage_updated_at'])
        self.assertIsNone(p['coverage_age_seconds'])
        self.assertEqual(p['coverage']['ocr']['processed'],3)

    def test_pipeline_api_live_and_old_freshness(self):
        t=time.time()
        self.status.write_text(json.dumps({'coverage_updated_at':t-30,'timestamp':t}))
        p=self.tool()['pipeline']
        self.assertFalse(p['coverage_stale'])
        self.assertGreater(p['coverage_age_seconds'],20)
        self.status.write_text(json.dumps({'coverage_updated_at':t-200,'timestamp':t}))
        self.assertTrue(self.tool()['pipeline']['coverage_stale'])

    def test_invalid_or_future_checkpoint_never_uses_heartbeat(self):
        for stamp in (time.time()+600, "NaN", "Infinity", -1, True):
            with self.subTest(stamp=stamp):
                self.status.write_text(json.dumps({"coverage_updated_at":stamp,"timestamp":time.time()}))
                before=self.status.read_bytes()
                p=self.tool()["pipeline"]
                self.assertTrue(p["coverage_stale"])
                self.assertIsNone(p["coverage_updated_at"])
                self.assertIsNone(p["coverage_age_seconds"])
                self.assertEqual(self.status.read_bytes(),before)

    def test_bad_checkpoint_does_not_break_heartbeat(self):
        scheduler._LAST_COVERAGE_CHECK=time.monotonic()
        for stamp in ("broken",{},True,time.time()+500):
            with self.subTest(stamp=stamp):
                self.status.write_text(json.dumps({"coverage_updated_at":stamp,"coverage":{"library":9}}))
                self.heartbeat()
                self.assertEqual(self.read()["state"],"RUNNING")
                self.assertEqual(self.read()["coverage"],{"library":9})
                self.assertTrue(self.read()["coverage_stale"])

    def test_explicit_stale_checkpoint_is_preserved(self):
        self.status.write_text(json.dumps({"coverage_updated_at":time.time()-1,"coverage_stale":True}))
        self.assertTrue(self.tool()["pipeline"]["coverage_stale"])

    def test_health_detects_same_release_orphan_without_signaling(self):
        import os
        now=time.time()
        for label,managed,active,svc_state,pipe_state,expect_error in (
            ('mismatch',4101,4102,'RUNNING','RUNNING','PIPELINE_OWNER_MISMATCH'),
            ('matched',4103,4103,'RUNNING','RUNNING',None),
            ('idle orphan',4104,4105,'DEGRADED','IDLE','PIPELINE_OWNER_MISMATCH'),
            ('deferred orphan',4106,4107,'RUNNING','DEFERRED_SOURCE','PIPELINE_OWNER_MISMATCH'),
        ):
            (self.state/'service_status.json').write_text(json.dumps({
                'state':svc_state,'timestamp':now,
                'children':{'pipeline':{'pid':managed,'running':True}}}))
            self.status.write_text(json.dumps({
                'state':pipe_state,'timestamp':now,'pid':active}))
            (self.state/'pipeline_scheduler.pid').write_text(str(active))
            expected=Path(gallery_pipeline.__file__).resolve().parent/'pipeline_scheduler.py'
            command=b'python\x00'+str(expected).encode()+b'\x00'
            d={'_schema':lambda *a,**k:{},'TOOLS':{
                'gallery_source_status':({},lambda _:{'deferred_sources':[]}),
                'gallery_semantic_status':({},lambda _:{'available':True})},
                'DESCRIPTIONS':{},'READ_ONLY':set(),
                'gallery_status':lambda _:{'db_integrity':'ok','indexed':0}}
            gallery_pipeline.install(d)
            with patch.object(gallery_pipeline,'effective',return_value={
                 'watch_local':False,'profile':'unlimited'}), \
                 patch.object(Path,'read_bytes',return_value=command), \
                 patch.object(os,'kill',side_effect=AssertionError('must be read only')):
                h=d['TOOLS']['gallery_health'][1]({})
            if expect_error:
                self.assertFalse(h['ok'],label)
                self.assertIn(expect_error,h['issues'])
                self.assertEqual(h['state'],'DEGRADED')
            else:
                self.assertTrue(h['ok'],h)
                self.assertEqual(h['state'],'HEALTHY')

    def test_health_flags_unknown_pipeline_owner(self):
        now=time.time()
        (self.state/'service_status.json').write_text(json.dumps({
            'state':'RUNNING','timestamp':now,
            'children':{'pipeline':{'pid':4411,'running':True}}}))
        self.status.write_text(json.dumps({
            'state':'RUNNING','timestamp':now,'pid':4411}))
        # Deliberately no scheduler.pid file.
        d={'_schema':lambda *a,**k:{},'TOOLS':{
            'gallery_source_status':({},lambda _:{'deferred_sources':[]}),
            'gallery_semantic_status':({},lambda _:{'available':True})},
            'DESCRIPTIONS':{},'READ_ONLY':set(),
            'gallery_status':lambda _:{'db_integrity':'ok','indexed':0}}
        gallery_pipeline.install(d)
        with patch.object(gallery_pipeline,'effective',return_value={
            'watch_local':False,'profile':'unlimited'}):
            status=d['TOOLS']['gallery_health'][1]({})
        self.assertFalse(status['ok'])
        self.assertIn('PIPELINE_OWNER_UNVERIFIED',status['issues'])

    def test_same_pid_after_reparenting_cannot_look_healthy(self):
        now=time.time()
        (self.state/'service_status.json').write_text(json.dumps({
            'state':'RUNNING','pid':4020,'timestamp':now,
            'children':{'pipeline':{'pid':4021,'running':True}}}))
        (self.state/'pipeline_scheduler.pid').write_text('4021')
        self.status.write_text(json.dumps({'state':'COMPLETE','pid':4021,
            'timestamp':now,'coverage_updated_at':now-160}))
        tool={'_schema':lambda *a,**k:{},'TOOLS':{
            'gallery_source_status':({},lambda _:{'deferred_sources':[]}),
            'gallery_semantic_status':({},lambda _:{'available':True})},
            'DESCRIPTIONS':{},'READ_ONLY':set(),
            'gallery_status':lambda _:{'db_integrity':'ok','indexed':0}}
        gallery_pipeline.install(tool)
        expected=Path(gallery_pipeline.__file__).resolve().parent/'pipeline_scheduler.py'
        original_read_text=Path.read_text
        def fake_read(path,*args,**kwargs):
            if str(path)=='/proc/4021/stat':
                return '4021 (same release) S 1 4021'
            return original_read_text(path,*args,**kwargs)
        with patch.object(gallery_pipeline,'effective',return_value={'watch_local':False,'profile':'balanced'}), \
             patch.object(Path,'read_bytes',return_value=b'python\x00'+str(expected).encode()+b'\x00'), \
             patch.object(Path,'read_text',fake_read), \
             patch.object(os,'kill',side_effect=AssertionError('no signals')), \
             patch.object(os,'killpg',side_effect=AssertionError('no group signals')):
            result=tool['TOOLS']['gallery_health'][1]({})
        self.assertFalse(result['ok'])
        self.assertIn('PIPELINE_OWNER_MISMATCH',result['issues'])
        self.assertIn('COVERAGE_STALE',result['issues'])
        self.assertEqual(result['pipeline'],'UNVERIFIED')

    def test_only_synthetic_scheduler_state_is_written(self):
        with patch.object(scheduler,'coverage',return_value={'library':0}):
            self.heartbeat()
            self.until(lambda d:d.get('coverage',{}).get('library')==0)
        self.assertEqual({p.name for p in self.state.iterdir()},{'pipeline_status.json'})
        self.assertEqual(self.read()['coverage']['library'],0)

    def tool(self):
        schemas=lambda *args,**kwargs:{}
        d={'_schema':schemas,'TOOLS':{},'DESCRIPTIONS':{},'READ_ONLY':set()}
        gallery_pipeline.install(d)
        return d['TOOLS']['gallery_pipeline_status'][1]({})


if __name__=='__main__':
    unittest.main()

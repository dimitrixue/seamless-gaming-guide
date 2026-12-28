"""Acceptance A1-A8: behavior and complete-stage admission, no real game or SDK."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
import subprocess
import sys
from unittest.mock import patch

from games.gta5.adapter import Gta5Adapter
from core.models import MetaInfo
from tests.test_gta5_curated_evasion import _mk_raw
from tests import test_merge_release_integration as merged
from tools import desktop_release as release
from tools.plugin_manifest import validate

ROOT = Path(__file__).resolve().parents[1]
SID = 'ab' * 16


class Behavior(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / 'build/test-tmp')
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    def adapter(self):
        return Gta5Adapter(waypoint_dir=self.folder, curated_routes_path=ROOT / 'games/gta5/knowledge/curated_evasion_routes.json')

    def feed(self, adapter, raw, t, unified=False):
        with patch('time.monotonic', return_value=t):
            if unified:
                adapter.observe_frame(raw)
                return raw
            frame = adapter.transform(raw)
            adapter.observe_frame(frame)
            return frame

    def test_a1_natural_questions_and_negations_snapshot_matrix(self):
        questions = ['消星需要多少时间', '消星的机制是怎样的', '三星通缉会怎样', '我没被警察追',
                     '我没有警星', '我不希望你帮我消星', '我不打算去阿尔塔街施工隧道',
                     '消星的原理如何', '通缉会怎么样', '我不愿意导航去卡森地铁隧道']
        for wanted in (0, 3):
            for active in (False, True):
                for voice in (False, True):
                    for question in questions:
                        with self.subTest(wanted=wanted, active=active, voice=voice, question=question):
                            a = self.adapter()
                            f = self.feed(a, _mk_raw(SID, 300., -500., 32., wanted=wanted), 99.)
                            with patch('games.gta5.adapter.request_mission_evasion_waypoint', return_value='test-token') as write:
                                if active:
                                    a.answer_question('带我去阿尔塔街施工隧道', f)
                                before = copy.deepcopy(vars(a.curated_evasion))
                                auth = {k: copy.deepcopy(v) for k, v in vars(a).items() if k.startswith(('_wp_', '_pending_', '_confirmed_', '_rejected_', '_curated_authorized'))}
                                write.reset_mock()
                                (a.answer_voice_question if voice else a.answer_question)(question, f)
                                self.assertEqual(write.call_count, 0)
                                self.assertEqual(vars(a.curated_evasion), before)
                                self.assertEqual({k: v for k, v in vars(a).items() if k in auth}, auth)
        for command in ('帮我消星', '我被通缉了', '带我去阿尔塔街施工隧道', '换一个消星点'):
            a = self.adapter(); f = self.feed(a, _mk_raw(SID, 300., -500., 32., wanted=3), 99.)
            with patch('games.gta5.adapter.request_mission_evasion_waypoint', return_value='token') as write:
                a.answer_question(command, f)
                self.assertEqual(write.call_count, 1, command)

    def test_a2_zero_before_missing_pose_and_no_revival(self):
        for unified in (False, True):
            for missing in ('z', 'heading', 'pose'):
                a = self.adapter(); raw = _mk_raw(SID, 300., -500., 32., wanted=3)
                f = self.feed(a, raw, 99.)
                with patch('games.gta5.adapter.request_mission_evasion_waypoint', return_value='token') as write:
                    a.answer_question('带我去阿尔塔街施工隧道', f)
                    zero = copy.deepcopy(raw); zero['player_status']['wanted_level'] = 0
                    if unified:
                        zero = self.adapter().transform(zero)
                        if missing == 'pose': zero.pose = None
                        elif missing == 'heading': zero.pose.heading_yaw_deg = None
                        else: zero.pose.position = None
                    elif missing == 'pose': zero['location'] = {}
                    else: zero['location'].pop(missing)
                    out = self.feed(a, zero, 100., unified)
                    self.assertFalse(a.curated_evasion.active)
                    for key in ('_curated_authorized_session', '_pending_wp_token', '_confirmed_wp_token', '_rejected_wp_token'):
                        self.assertIsNone(getattr(a, key))
                    self.assertEqual(a._wp_retry_count, 0)
                    out = self.feed(a, raw, 101.)
                    self.assertFalse(a.curated_evasion.active)
                    self.assertNotIn('proactive_voice_prompt', out.extensions)
                    self.assertEqual(write.call_count, 1)
        a = self.adapter(); f = self.feed(a, _mk_raw(SID, 300., -500., 32., wanted=0), 99.)
        a.answer_question('带我去阿尔塔街施工隧道', f)
        self.feed(a, _mk_raw(SID, 300., -500., 32., wanted=0), 100.)
        self.assertTrue(a.curated_evasion.active)

    def test_a3_interrupted_exposure_cannot_reroute_on_recovery(self):
        for unified in (False, True):
            for interruption in ('gap', 'stale', 'error', 'age'):
                a = self.adapter(); raw = _mk_raw(SID, 300., -500., 32., wanted=3)
                f = self.feed(a, raw, 99.)
                a.answer_question('带我去阿尔塔街施工隧道', f)
                end = a.curated_evasion.load_routes()[0].stages[-1]
                raw['location'].update(x=end.x, y=end.y, z=end.z); raw['interior_id'] = end.require_interior_ids[0]
                f = self.feed(a, raw, 100.)
                if interruption != 'gap':
                    bad = f.model_copy(deep=True) if unified else copy.deepcopy(raw)
                    if unified:
                        if interruption == 'stale': bad.extensions['telemetry_stale'] = True
                        elif interruption == 'age': bad.meta = MetaInfo(source_age_sec=6.)
                        else: bad.meta = MetaInfo(error='unavailable')
                    elif interruption == 'age': bad['meta'] = {'source_age_sec':6.}
                    else: bad['telemetry_stale' if interruption == 'stale' else 'error'] = True
                    self.feed(a, bad, 102., unified)
                resume = 112. if interruption == 'gap' else 104.
                fresh = self.adapter().transform(raw) if unified else raw
                resumed = self.feed(a, fresh, resume, unified)
                self.assertEqual(a.curated_evasion.active_route_id, 'underground_garage')
                self.assertEqual(a.curated_evasion._compromised_until_mono, {})
                self.assertNotIn('proactive_voice_prompt', resumed.extensions)

    def test_a8_pending_copy_keeps_complete_warning_and_one_arrow(self):
        a = self.adapter(); raw = _mk_raw(SID, 300., -500., 32., wanted=3)
        f = self.feed(a, raw, 99.); a.answer_question('带我去阿尔塔街施工隧道', f)
        f = self.feed(a, raw, 100.)
        sub = f.extensions['hud_objective_nav']['sub']
        self.assertEqual(sub.count('按引路人箭头指引'), 1)
        self.assertNotIn('紫线', sub)
        self.assertIn('千万不要上', sub)
        self.assertIn(a._navigation_text(a.curated_evasion.load_routes()[0].stages[0].sub), sub)


class Packaging(unittest.TestCase):
    setUp = merged.MergedReleaseTests.setUp
    complete_stage = merged.MergedReleaseTests.complete_stage
    sources = merged.MergedReleaseTests.sources
    build = merged.MergedReleaseTests.build

    def add_asset(self, name, data=b'reviewed'):
        p = self.root / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(data)
        with (self.root / 'packaging/desktop-assets.txt').open('a') as manifest: manifest.write(name + '\n')
        inner = self.stage / '_internal' / name; inner.parent.mkdir(parents=True, exist_ok=True); inner.write_bytes(data)

    def add_binary(self):
        p = self.plugin / 'bin'; p.mkdir(exist_ok=True)
        (p / 'GTAVTelemetryServer.dll').write_bytes(b'unit test fixture, not an assembly')
        doc = dict(schema_version='1.0', artifact='GTAVTelemetryServer.dll', framework='.NET Framework 4', reference_sha256='a'*64, reference_version='3.6.0.0', source_sha256=release.digest(self.plugin/'GTAVTelemetryServer.cs').hex(), artifact_sha256=release.digest(p/'GTAVTelemetryServer.dll').hex())
        (p / 'build-manifest.json').write_text(json.dumps(doc),'utf8'); self.complete_stage()
        return doc

    def test_a4_missing_frozen_files_preserve_previous_release(self):
        self.add_asset('games/gta5/manifest.json')
        self.add_asset('games/gta5/knowledge/curated_evasion_routes.json')
        for binary in (False, True):
            if binary: self.add_binary()
            self.build()
            out = self.root/'dist'/(release.NAME+'-release')
            before = {p.relative_to(out):p.read_bytes() for p in out.rglob('*') if p.is_file()}
            names = ['games/gta5/manifest.json','games/gta5/knowledge/curated_evasion_routes.json','plugins/gta5/GTAVTelemetryServer.cs']
            if binary: names += ['plugins/gta5/bin/GTAVTelemetryServer.dll','plugins/gta5/bin/build-manifest.json']
            for name in names:
                p = self.stage/'_internal'/name; data = p.read_bytes(); p.unlink()
                with self.assertRaisesRegex(ValueError,'Missing frozen'): self.build()
                self.assertEqual(before,{p.relative_to(out):p.read_bytes() for p in out.rglob('*') if p.is_file()})
                p.write_bytes(data)

    def test_a5_manifest_fields_and_explicit_sdk_hash(self):
        doc = self.add_binary(); p = self.plugin/'bin/build-manifest.json'
        spec=(ROOT/'packaging/yinluren.spec').read_text('utf8')
        prefix=spec[spec.index('plugin_root ='):spec.index('game_data =')]
        for key in doc:
            bad = dict(doc); del bad[key]; p.write_text(json.dumps(bad),'utf8')
            with self.assertRaises(ValueError): self.sources()
            with self.assertRaises(ValueError): exec(prefix, {'root':self.root,'Path':Path})
        for key,value in [('reference_sha256','x'*64),('reference_version','invalid'),('artifact','other.dll'),('schema_version',2),('framework','net8')]:
            bad=dict(doc);bad[key]=value;p.write_text(json.dumps(bad),'utf8')
            with self.assertRaises(ValueError): self.sources()
        p.write_text(json.dumps(doc),'utf8')
        reference=self.root/'sdk-reference.fixture';reference.write_bytes(b'wrong')
        with self.assertRaisesRegex(ValueError,'SDK checksum'): validate(self.plugin,reference)
        tools=self.root/'tools';tools.mkdir()
        for name in ('plugin_manifest.py','build_desktop_exe.ps1'):
            (tools/name).write_bytes((ROOT/'tools'/name).read_bytes())
        command=['powershell','-NoProfile','-ExecutionPolicy','Bypass','-File',str(tools/'build_desktop_exe.ps1'),'-ValidateOnly','-PythonInterpreter',sys.executable,'-VoiceModelDirectory',str(self.models)]
        for payload, valid in [(json.dumps(doc),True), ('{',False), (json.dumps({'source_sha256':doc['source_sha256'],'artifact_sha256':doc['artifact_sha256']}),False)]:
            p.write_text(payload,'utf8')
            result=subprocess.run(command,capture_output=True,text=True)
            self.assertEqual(result.returncode==0,valid,result.stdout+result.stderr)
        p.write_text(json.dumps(doc),'utf8')

    def test_a6_license_and_source_reference_are_bundled(self):
        assets=(ROOT/'packaging/desktop-assets.txt').read_text('utf8').splitlines()
        self.assertIn('games/gta5/knowledge/collectibles.LICENSE',assets)
        self.assertIn('collectibles.LICENSE',(ROOT/'games/gta5/knowledge/sources.json').read_text('utf8'))

    def test_a7_independent_release_rejects_lock_and_model_drift(self):
        self.build(); output=self.root/'dist'/(release.NAME+'-release')
        before={p.relative_to(output):p.read_bytes() for p in output.rglob('*') if p.is_file()}
        correct=self.lock.read_bytes()
        for content in (b'{', b'{}', json.dumps({'sha256':{**release.MODELS,'tokens.txt':'0'*64}}).encode()):
            self.lock.write_bytes(content)
            with self.assertRaisesRegex(ValueError,'ASR model lock'): self.build()
        self.lock.write_bytes(correct)
        manifest=self.root/'packaging/desktop-assets.txt'; text=manifest.read_text();manifest.write_text(text.replace('packaging/voice-model.sha256.json\n',''))
        with self.assertRaisesRegex(ValueError,'ASR model lock'): self.build()
        manifest.write_text(text);self.lock.unlink()
        with self.assertRaisesRegex(ValueError,'ASR model lock'): self.build()
        self.lock.write_bytes(correct);(self.models/'tokens.txt').write_bytes(b'drift')
        with self.assertRaisesRegex(ValueError,'ASR asset'): self.build()
        self.assertEqual(before,{p.relative_to(output):p.read_bytes() for p in output.rglob('*') if p.is_file()})

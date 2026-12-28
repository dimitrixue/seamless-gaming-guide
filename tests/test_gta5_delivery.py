"""Production defaults and acceptance regressions, independent of legacy fixtures."""
from __future__ import annotations
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from games.gta5.adapter import Gta5Adapter
from games.gta5.curated_evasion import DEFAULT_CURATED_ROUTES_PATH, CuratedEvasionRouter, _within_stage
from games.gta5.tools.audit_knowledge import audit_curated_routes
from games.gta5.tools.record_evasion_points import merge_stage_coordinates
from games.gta5.tools.sync_curated_routes import derived_documents
from tests.test_gta5_curated_evasion import _mk_raw

ROOT = Path(__file__).resolve().parents[1]
TMP_ROOT = ROOT / "build" / "test-tmp"
TMP_ROOT.mkdir(parents=True, exist_ok=True)
SID = "abababababababababababababababab"

class TestProductionRoutes(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TMP_ROOT)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.enterContext(patch("games.gta5.adapter.RUNTIME_CURATED_ROUTES_PATH", self.folder / "absent.json"))

    def test_default_adapter_has_nine_routes_36_stages_and_tiers(self):
        adapter = Gta5Adapter()
        routes = adapter.curated_evasion.load_routes()
        self.assertEqual(len(routes), 9)
        self.assertEqual(sum(len(r.stages) for r in routes), 36)
        self.assertEqual([sum(r.priority_tier == tier for r in routes) for tier in ("highest", "medium", "low")], [2, 2, 5])
        by_id = {r.route_id: r for r in routes}
        for rid, count in (("underground_garage",7),("strawberry_light_rail",11),("parking_garage_little_seoul",5),("underground_garage_legion",2)):
            self.assertEqual(len(by_id[rid].stages), count)
        for route in routes[:2]:
            self.assertTrue(route.hide_stage_counter)
            self.assertEqual([s.write_map_waypoint for s in route.stages], [True] + [False] * (len(route.stages)-1))
            self.assertTrue(route.stages[-1].require_interior_ids)
            self.assertTrue(any(s.voice_prompt for s in route.stages))
            self.assertTrue(any(not s.voice_prompt for s in route.stages))
        seoul = by_id["parking_garage_little_seoul"].stages[-1]
        self.assertEqual(seoul.require_interior_ids, (15618,))
        self.assertEqual(seoul.trigger_interior_ids, (15618,))

    def test_corrupt_runtime_falls_back_and_valid_override_logs_full_replacement(self):
        override = self.folder / "broken.json"
        override.write_text('{"routes": [1]}', encoding="utf-8")
        with patch("games.gta5.adapter.RUNTIME_CURATED_ROUTES_PATH", override):
            with self.assertLogs("games.gta5.curated_evasion", level="INFO") as logs:
                routes = Gta5Adapter().curated_evasion.load_routes()
        self.assertEqual(len(routes),9)
        self.assertIn("falling back", " ".join(logs.output))
        doc = json.loads(DEFAULT_CURATED_ROUTES_PATH.read_text(encoding="utf-8"))
        doc["routes"] = doc["routes"][:1]
        override.write_text(json.dumps(doc), encoding="utf-8")
        with patch("games.gta5.adapter.RUNTIME_CURATED_ROUTES_PATH", override):
            with self.assertLogs("games.gta5.curated_evasion", level="INFO") as logs:
                self.assertEqual(len(Gta5Adapter().curated_evasion.load_routes()),1)
        text = " ".join(logs.output)
        self.assertIn(str(override),text)
        self.assertIn("version=",text)
        self.assertIn("replaces the complete default nine-route pack",text)

    def test_single_source_derivatives_audit_aliases_and_coordinate_merge(self):
        folder = DEFAULT_CURATED_ROUTES_PATH.parent
        doc = json.loads(DEFAULT_CURATED_ROUTES_PATH.read_text(encoding="utf-8"))
        for name, expected in derived_documents(doc).items():
            self.assertEqual(json.loads((folder/name).read_text(encoding="utf-8")),expected)
        self.assertEqual(audit_curated_routes(folder),[])
        router = Gta5Adapter().curated_evasion
        for text, expected in (("地下车库","parking_garage_little_seoul"),("下水道","river_drain_tunnel"),("地铁隧道","strawberry_light_rail"),("阿尔塔街施工隧道","underground_garage")):
            self.assertEqual(router.match_route_id(text),expected)
        route=doc["routes"][0]; original=copy.deepcopy(route)
        key=route["stages"][2]["id"]
        updated=merge_stage_coordinates(route,[{"stage_id":key,"x":1.,"y":2.,"z":3.}])
        expected=copy.deepcopy(route)
        expected["stages"][2].update(x=1.,y=2.,z=3.)
        self.assertEqual(updated,expected)
        self.assertEqual(route,original)
        with self.assertRaises(ValueError): merge_stage_coordinates(route,[{"x":1.,"y":2.,"z":3.}])

    def test_strict_interior_height_and_trigger_radius_for_all_gated_stages(self):
        for route in Gta5Adapter().curated_evasion.load_routes():
            for st in route.stages:
                if not (st.require_interior_ids or st.trigger_interior_ids): continue
                with self.subTest(stage=st.stage_id):
                    interior=(st.require_interior_ids or st.trigger_interior_ids)[0]
                    self.assertFalse(_within_stage(st,st.x,st.y,st.z,None))
                    self.assertFalse(_within_stage(st,st.x,st.y,None,interior))
                    self.assertFalse(_within_stage(st,st.x,st.y,float("nan"),interior))
                    self.assertFalse(_within_stage(st,st.x,st.y,st.z+st.max_dz+.01,interior))
                    self.assertFalse(_within_stage(st,st.x,st.y,st.z,0))
                    self.assertTrue(_within_stage(st,st.x,st.y,st.z,interior))
                    if st.trigger_interior_ids:
                        self.assertFalse(_within_stage(st,st.x+50,st.y,st.z+st.max_dz+.01,interior))

    def test_negative_queries_never_write_or_mutate_active_or_idle_routes(self):
        cases=[(0,"不要去阿尔塔街施工隧道"),(0,"卡森大街地铁隧道在哪里"),(0,"三星通缉有什么惩罚"),(0,"消星需要多久"),(3,"别帮我消星"),(3,"帮我找一下武器店"),(3,"换电台"),(3,"切换武器")]
        for active in (False,True):
            for wanted,text in cases:
                for voice in (False,True):
                    with self.subTest(active=active,wanted=wanted,text=text,voice=voice):
                        adapter=Gta5Adapter(waypoint_dir=self.folder)
                        frame=adapter.transform(_mk_raw(SID,-600.,-1000.,35.,wanted=wanted))
                        if active:
                            with patch("games.gta5.adapter.request_mission_evasion_waypoint",return_value="first"):
                                adapter.answer_question("导航去小首尔多层停车场",frame)
                        snapshot=copy.deepcopy(vars(adapter.curated_evasion))
                        with patch("games.gta5.adapter.request_mission_evasion_waypoint") as write:
                            reply=(adapter.answer_voice_question if voice else adapter.answer_question)(text,frame)
                        self.assertEqual(write.call_count,0)
                        self.assertEqual(vars(adapter.curated_evasion),snapshot)
                        if "卡森" in text:
                            hint=reply[0] if isinstance(reply,tuple) else reply
                            self.assertIn("卡森",hint.title)

    def test_readonly_active_seoul_query_at_entry_cannot_observe_or_advance(self):
        adapter=Gta5Adapter(waypoint_dir=self.folder)
        frame=adapter.transform(_mk_raw(SID,-600.,-1000.,35.,wanted=3))
        with patch("games.gta5.adapter.request_mission_evasion_waypoint",return_value="first"):
            adapter.answer_question("导航去小首尔多层停车场",frame)
        route=next(r for r in adapter.curated_evasion.load_routes() if r.route_id=="parking_garage_little_seoul")
        # Change the read-only query snapshot without ingesting it as new telemetry.
        snapshot_frame=frame.model_copy(deep=True)
        st=route.stages[0]
        snapshot_frame.pose.position.x, snapshot_frame.pose.position.y, snapshot_frame.pose.position.z = st.x,st.y,st.z
        before=copy.deepcopy(vars(adapter.curated_evasion))
        with patch.object(adapter,"observe_frame",side_effect=AssertionError("query must not observe")), patch("games.gta5.adapter.request_mission_evasion_waypoint") as write:
            adapter.answer_voice_question("最近的藏身点在哪",snapshot_frame,allow_side_effects=False)
            adapter.answer_question("帮我消星",snapshot_frame,allow_side_effects=False)
        self.assertEqual(write.call_count,0)
        self.assertEqual(vars(adapter.curated_evasion),before)

    def test_zero_and_wanted_positive_requests_and_control_gates(self):
        for wanted in (0,3):
            adapter=Gta5Adapter(waypoint_dir=self.folder)
            frame=adapter.transform(_mk_raw(SID,300.,-500.,32.,wanted=wanted))
            with patch("games.gta5.adapter.request_mission_evasion_waypoint",return_value="token") as write:
                adapter.answer_voice_question("带我去阿尔塔街施工隧道",frame)
            self.assertEqual(write.call_count,1)
            self.assertTrue(adapter.curated_evasion.active)
        for field,value in (("is_player_control_on",False),("is_dead",True),("is_cutscene_active",True),("telemetry_stale",True)):
            adapter=Gta5Adapter(waypoint_dir=self.folder)
            frame=adapter.transform(_mk_raw(SID,300.,-500.,32.,wanted=3))
            frame.extensions[field]=value
            with patch("games.gta5.adapter.request_mission_evasion_waypoint") as write:
                adapter.answer_voice_question("帮我消星",frame)
            self.assertEqual(write.call_count,0)
            self.assertFalse(adapter.curated_evasion.active)

    def test_contradictory_raw_cutscene_flag_never_authorizes_navigation(self):
        adapter=Gta5Adapter(waypoint_dir=self.folder)
        raw=_mk_raw(SID,300.,-500.,32.,wanted=3)
        raw.update(is_cutscene_active=True,is_player_control_on=True)
        frame=adapter.transform(raw)
        with patch("games.gta5.adapter.request_mission_evasion_waypoint") as write:
            adapter.answer_voice_question("帮我消星",frame)
        self.assertEqual(write.call_count,0)
        self.assertFalse(adapter.curated_evasion.active)

    def test_arrived_exposed_is_not_safe_and_leaving_revokes_arrival_timer(self):
        adapter=Gta5Adapter(waypoint_dir=self.folder)
        route=adapter.curated_evasion.load_routes()[0]; st=route.stages[-1]
        raw=_mk_raw(SID,st.x,st.y,st.z,wanted=3)
        raw["interior_id"]=st.require_interior_ids[0]
        frame=adapter.transform(raw)
        adapter.answer_question("带我去阿尔塔街施工隧道",frame)
        with patch("games.gta5.adapter.time.monotonic",return_value=100.): frame=adapter.transform(raw)
        self.assertTrue(adapter.curated_evasion.arrived_final)
        self.assertEqual(frame.extensions["hud_objective_nav"]["tone"],"danger")
        self.assertNotIn("proactive_voice_prompt",frame.extensions)
        with patch("games.gta5.adapter.time.monotonic",return_value=103.99):
            frame=adapter.transform(_mk_raw(SID,300.,-501.,32.,wanted=3))
        self.assertFalse(adapter.curated_evasion.arrived_final)
        self.assertIsNone(adapter.curated_evasion._arrived_exposed_since_mono)
        with patch("games.gta5.adapter.time.monotonic",return_value=104.): adapter.transform(_mk_raw(SID,300.,-501.,32.,wanted=3))
        self.assertEqual(adapter.curated_evasion.active_route_id,route.route_id)

    def test_rejected_waypoint_recovers_twice_with_throttle_and_manual_target_revokes(self):
        adapter=Gta5Adapter(waypoint_dir=self.folder)
        raw=_mk_raw(SID,300.,-500.,32.,wanted=3)
        with patch("games.gta5.adapter.time.monotonic",return_value=100.), patch("games.gta5.adapter.request_mission_evasion_waypoint",side_effect=["one","two","three"]) as write:
            frame=adapter.transform(raw)
            adapter.answer_question("带我去阿尔塔街施工隧道",frame)
            raw["waypoint_receipt"]="rejected:one"; raw["is_player_control_on"]=False
            adapter.transform(raw)
            self.assertEqual(write.call_count,1)
            raw["is_player_control_on"]=True
            with patch("games.gta5.adapter.time.monotonic",return_value=101.99): adapter.transform(raw)
            self.assertEqual(write.call_count,1)
            with patch("games.gta5.adapter.time.monotonic",return_value=102.): frame=adapter.transform(raw)
            self.assertEqual(write.call_count,2)
            self.assertIn("按引路人箭头指引",frame.extensions["hud_objective_nav"]["sub"])
            self.assertNotIn("沿紫线",frame.extensions["guidance_direction"])
            raw["waypoint_receipt"]="rejected:two"
            with patch("games.gta5.adapter.time.monotonic",return_value=104.): adapter.transform(raw)
            raw["waypoint_receipt"]="rejected:three"
            with patch("games.gta5.adapter.time.monotonic",return_value=200.): adapter.transform(raw)
            self.assertEqual(write.call_count,3)
        # An explicit player waypoint prevents recovery even with a fresh rejection.
        adapter=Gta5Adapter(waypoint_dir=self.folder)
        with patch("games.gta5.adapter.request_mission_evasion_waypoint",return_value="first") as write:
            raw=_mk_raw(SID,300.,-500.,32.,wanted=3); frame=adapter.transform(raw)
            adapter.answer_question("带我去阿尔塔街施工隧道",frame)
            raw.update(waypoint_receipt="rejected:first",waypoint={"x":9000.,"y":9000.,"z":0.})
            with patch("games.gta5.adapter.time.monotonic",return_value=1e9): adapter.transform(raw)
            self.assertEqual(write.call_count,1)

class TestRerouteBoundaries(unittest.TestCase):
    def setUp(self):
        self.router=CuratedEvasionRouter(default_path=DEFAULT_CURATED_ROUTES_PATH)
        self.route=self.router.load_routes()[0]
        self.st=self.route.stages[-1]
        self.args=dict(session=SID,wanted_level=3,interior_id=self.st.require_interior_ids[0])
        self.router.activate(self.st.x,self.st.y,self.st.z,0.,route_id=self.route.route_id,now_mono=0.,**self.args)

    def evaluate(self,t,**kwargs):
        args={**self.args, "stars_flashing":False,"in_police_sight":True,**kwargs}
        return self.router.evaluate(self.st.x,self.st.y,self.st.z,0.,now_mono=t,**args)

    def test_arrival_sight_and_stars_disagree_without_inventing_a_respotted_edge(self):
        for t in (0., 4.):
            self.assertIsNone(self.evaluate(t, in_police_sight=False).rerouted_reason)
        self.assertEqual(self.evaluate(5., stars_flashing=True).rerouted_reason, "respotted")

    def test_flashing_while_seen_needs_continuous_exposure(self):
        for t in (0., 3.99):
            self.assertIsNone(self.evaluate(t, stars_flashing=True).rerouted_reason)
        self.evaluate(4., wanted_level=None)
        for t in (5., 8.99):
            self.assertIsNone(self.evaluate(t, stars_flashing=True).rerouted_reason)
        self.assertEqual(self.evaluate(9., stars_flashing=True).rerouted_reason, "respotted")

    def test_four_second_boundary_and_blacklist_all_entrypoints_exact_expiry(self):
        self.evaluate(0.)
        self.assertIsNone(self.evaluate(3.99).rerouted_reason)
        self.assertEqual(self.evaluate(4.).rerouted_reason,"respotted")
        for t in (4.,63.99,64.):
            expected=t>=64.
            for entry in ("preview_route","activate","switch_next"):
                method=getattr(self.router,entry)
                kwargs=dict(route_id=self.route.route_id,now_mono=t)
                if entry!="preview_route": kwargs.update(self.args)
                result=method(self.st.x,self.st.y,self.st.z,0.,**kwargs)
                self.assertEqual(result is not None,expected,(entry,t))

    def test_re_exposed_edge_and_ten_second_cooldown_and_zero_star(self):
        self.assertEqual(self.evaluate(0.,evasion_phase="re_exposed").rerouted_reason,"respotted")
        for t in (9.99,10.,14.,40.):
            self.assertIsNone(self.evaluate(t,evasion_phase="re_exposed").rerouted_reason)
        self.evaluate(40.1,evasion_phase="searching",stars_flashing=True,in_police_sight=False)
        self.assertEqual(self.evaluate(41.,evasion_phase="re_exposed").rerouted_reason,"respotted")
        for t in (50.99,51.):
            self.evaluate(t-.01,evasion_phase="searching",stars_flashing=True,in_police_sight=False)
            result=self.evaluate(t,evasion_phase="re_exposed")
            self.assertEqual(result.rerouted_reason=="respotted",t==51.)
        self.router.reset()
        self.router.activate(self.st.x,self.st.y,self.st.z,0.,route_id=self.route.route_id,now_mono=0.,**{**self.args,"wanted_level":0})
        for t in (0.,4.,10.,60.):
            self.assertIsNone(self.evaluate(t,wanted_level=0,evasion_phase="re_exposed").rerouted_reason)

    def test_exhausted_blacklist_never_reuses_compromised_hideout(self):
        for route in self.router.load_routes(): self.router._compromised_until_mono[route.route_id]=60.
        for entry in ("preview_route","activate","switch_next"):
            kwargs=dict(now_mono=59.99)
            if entry!="preview_route": kwargs.update(self.args)
            self.assertIsNone(getattr(self.router,entry)(300.,-500.,32.,0.,**kwargs))
        self.assertIsNone(self.router._reroute_on_respotted(self.router.load_routes(),self.route.route_id,300.,-500.,32.,0.,interior_id=None,nearby_police=[],now_mono=0.))
        self.assertIn("临时机动",self.router.degraded_reason)
        self.assertIsNotNone(self.router.preview_route(300.,-500.,32.,0.,now_mono=60.))

class TestPackageValidation(unittest.TestCase):
    def test_fixed_model_lock_and_missing_or_corrupt_models_fail_fast(self):
        lock=json.loads((ROOT/"packaging/voice-model.sha256.json").read_text(encoding="utf-8"))
        self.assertEqual(set(lock["sha256"]), {"encoder.int8.onnx","decoder.onnx","joiner.int8.onnx","tokens.txt"})
        for name,digest in lock["sha256"].items():
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
            local_model = ROOT / "data/runtime/voice" / name
            if local_model.is_file():
                self.assertEqual(hashlib.sha256(local_model.read_bytes()).hexdigest(),digest)
        with tempfile.TemporaryDirectory(dir=TMP_ROOT) as tmp:
            command=["powershell","-NoProfile","-ExecutionPolicy","Bypass","-File",str(ROOT/"tools/build_desktop_exe.ps1"),"-ValidateOnly","-VoiceModelDirectory",tmp]
            missing=subprocess.run(command,capture_output=True,text=True)
            self.assertNotEqual(missing.returncode,0)
            self.assertIn("model incomplete",missing.stdout+missing.stderr)
            (Path(tmp)/"encoder.int8.onnx").write_bytes(b"corrupt")
            corrupt=subprocess.run(command,capture_output=True,text=True)
            self.assertNotEqual(corrupt.returncode,0)
            self.assertIn("SHA-256 mismatch",corrupt.stdout+corrupt.stderr)

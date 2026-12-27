"""Offscreen playback queue and game-neutral capability regressions."""
import os
import unittest
from unittest.mock import Mock, patch
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtWidgets import QApplication
from core.hud_overlay import HudAppController
from core.adapter_base import BaseGameAdapter
from core.guide_agent import LlmGuideAgent

class TestProactiveVoiceQueue(unittest.TestCase):
    def setUp(self):
        self.app=QApplication.instance() or QApplication([])
        with patch("core.hud_overlay.Win32HotkeyManager.reload",return_value={}), patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable",return_value=False):
            self.c=HudAppController(self.app,"http://127.0.0.1","gta5")
        self.addCleanup(self.c.shutdown)
        self.enterContext(patch.object(self.c._voice,"start"))
        self.enterContext(patch.object(self.c._voice,"cancel"))
        self.c._loop=Mock()
        self.c.voice_enabled=True
        self.c._hud_suppressed=False
        self.c._request_in_flight=False

    def send(self,key,priority="normal",context="session-a"):
        self.c._queue_proactive({"id":key,"text":key+"提示", "context":context,"priority":priority},context,valid=True)

    def done(self):
        self.c._on_turn_event(self.c._turn,"done","")
        self.app.processEvents()

    def test_busy_new_stage_retained_until_idle_without_repeat_telemetry(self):
        self.send("A")
        self.c._on_turn_event(self.c._turn,"playing",0.)
        self.send("B")
        self.c._queue_proactive(None,"session-a",valid=True)
        self.assertEqual(self.c._voice.start.call_count,1)
        self.done()
        self.assertEqual(self.c._voice.start.call_count,2)
        self.assertEqual(self.c._voice.start.call_args.kwargs["speak_text"],"B提示")

    def test_prompt_waits_for_audio_loop_without_being_consumed(self):
        self.c._loop=None
        self.send("A")
        self.assertEqual(self.c._voice.start.call_count,0)

        self.assertEqual(self.c._pending_proactive["id"],"A")
        self.c._loop=Mock()
        self.c._consume_proactive()
        self.assertEqual(self.c._voice.start.call_count,1)

    def test_pre_pcm_failure_retries_once_and_played_prompt_deduplicates(self):
        self.send("A")
        self.assertNotIn("A",self.c._proactive_confirmed)
        self.c._on_turn_event(self.c._turn,"error","before PCM")
        self.done()
        self.assertEqual(self.c._voice.start.call_count,2)
        self.done()
        self.send("A")
        self.assertEqual(self.c._voice.start.call_count,2)
        self.send("B")
        self.c._on_turn_event(self.c._turn,"playing",0.)
        self.c._on_turn_event(self.c._turn,"error","partial failure")
        self.done()
        self.send("B")
        self.assertEqual(self.c._voice.start.call_count,3)

    def test_fade_before_first_pcm_dismisses_current_and_pending_only(self):
        self.send("A")
        self.send("B")
        old_turn = self.c._turn
        self.c._handle_hotkey_action("fade_hint")
        self.c._on_turn_event(old_turn, "done", "")
        self.app.processEvents()
        self.send("A")
        self.send("B")
        self.assertFalse(self.c._voice_active)
        self.assertEqual(self.c._voice.start.call_count, 1)
        self.assertFalse(self.c._proactive_confirmed)
        self.send("C", "urgent")
        self.assertEqual(self.c._voice.start.call_count, 2)
        self.send("A", context="session-b")
        self.assertEqual(self.c._voice.start.call_count, 3)

    def test_urgent_preempts_normal_but_never_user_push_to_talk(self):
        self.send("A")
        old_turn=self.c._turn
        self.send("urgent","urgent")
        self.assertEqual(self.c._voice.start.call_count,2)
        self.assertGreater(self.c._turn,old_turn)
        self.c._on_turn_event(old_turn,"done","")
        self.assertTrue(self.c._voice_active)
        self.c._playing_proactive=None
        self.c._reminding=False
        self.c._voice_active=True
        cancels=self.c._voice.cancel.call_count
        self.send("new-urgent","urgent")
        self.assertEqual(self.c._voice.start.call_count,2)
        self.assertEqual(self.c._voice.cancel.call_count,cancels)
        self.done()
        self.assertEqual(self.c._voice.start.call_count,3)

    def test_repeated_frames_and_invalid_context(self):
        self.send("A")
        for _ in range(3): self.send("A")
        self.assertEqual(self.c._voice.start.call_count,1)
        self.c._on_turn_event(self.c._turn,"playing",0.)
        self.done()
        self.send("A")
        self.assertEqual(self.c._voice.start.call_count,1)
        self.c._voice_active=True
        self.send("B")
        self.c._queue_proactive(None,None,valid=False)
        self.assertIsNone(self.c._pending_proactive)
        self.done()
        self.assertEqual(self.c._voice.start.call_count,1)

    def test_user_reply_first_pcm_deduplicates_matching_proactive_stage(self):
        self.c._voice_active=True
        self.c._reminding=False
        self.c._on_turn_event(self.c._turn,"answer", {"context_summary": {"spoken_prompt_id":"A","spoken_prompt_context":"session-a"}})
        self.c._on_turn_event(self.c._turn,"playing",0.)
        self.done()
        self.send("A")
        self.assertEqual(self.c._voice.start.call_count,0)
        self.c._voice_active=True
        self.c._queue_proactive({"id":"B","text":"B提示","context":"session-a"},"session-a",valid=True,stage="B")
        self.c._queue_proactive(None,"session-a",valid=True,stage="silent-next-stage")
        self.done()
        self.assertEqual(self.c._voice.start.call_count,0)

    def test_production_silent_stage_cancels_inflight_and_rejects_old_callbacks(self):
        from games.gta5.adapter import Gta5Adapter
        from games.gta5.curated_evasion import DEFAULT_CURATED_ROUTES_PATH
        from tests.test_gta5_curated_evasion import _mk_raw
        sid = "abababababababababababababababab"
        with patch("games.gta5.adapter.DEFAULT_CURATED_ROUTES_PATH", DEFAULT_CURATED_ROUTES_PATH), patch("games.gta5.adapter.RUNTIME_CURATED_ROUTES_PATH", DEFAULT_CURATED_ROUTES_PATH.parent / "absent-loop2.json"):
            adapter = Gta5Adapter()
        raw = _mk_raw(sid, 300., -500., 32.)
        with patch("games.gta5.adapter.request_mission_evasion_waypoint", return_value="one"):
            adapter.answer_voice_question("带我去阿尔塔街施工隧道", adapter.transform(raw))
            first = adapter.transform(raw).extensions
        self.c._queue_proactive(first.get("proactive_voice_prompt"), first["proactive_voice_context"], valid=True, stage=first["proactive_voice_stage"])
        old_turn = self.c._turn
        old_id = self.c._voice.start.call_args.kwargs["prompt_id"]
        self.assertEqual(self.c._voice.start.call_count, 1)
        stage3 = adapter.curated_evasion.load_routes()[0].stages[2]
        silent = adapter.transform(_mk_raw(sid, stage3.x, stage3.y, stage3.z)).extensions
        self.assertIsNone(silent.get("proactive_voice_prompt"))
        self.c._queue_proactive(None, silent["proactive_voice_context"], valid=True, stage=silent["proactive_voice_stage"])
        self.assertEqual(self.c._voice.cancel.call_count, 1)
        self.assertIsNone(self.c._playing_proactive)
        self.c._on_turn_event(old_turn, "error", "old pre-PCM failure")
        self.c._on_turn_event(old_turn, "done", "")
        self.app.processEvents()
        self.c._consume_proactive()
        self.assertEqual(self.c._voice.start.call_count, 1, old_id)
        self.assertIsNone(self.c._pending_proactive)

    def test_silent_stage_preserves_ptt_and_stale_stage_cannot_refill_or_consume(self):
        self.c._voice_active = True
        self.c._reminding = False
        self.c._queue_proactive(None, "session-a", valid=True, stage="one")
        self.c._queue_proactive(None, "session-a", valid=True, stage="silent")
        self.assertEqual(self.c._voice.cancel.call_count, 0)
        self.c._voice_active = False
        stale = {"id": "old", "text": "old text", "context": "session-a", "_stage": "one"}
        self.c._pending_proactive = stale
        self.c._consume_proactive()
        self.assertIsNone(self.c._pending_proactive)
        self.c._playing_proactive = stale
        self.c._on_turn_event(self.c._turn, "done", "")
        self.app.processEvents()
        self.assertIsNone(self.c._pending_proactive)
        self.assertEqual(self.c._voice.start.call_count, 0)

    def test_base_voice_hook_preserves_legacy_signature_without_reentry(self):
        class Adapter(BaseGameAdapter):
            game_id="example"
            def transform(self,raw): return None
            def answer_question(self,question,frame): self.calls+=1
        adapter=Adapter(); adapter.calls=0
        LlmGuideAgent._adapter_voice_answer(adapter,"question",None,allow_side_effects=True)
        self.assertEqual(adapter.calls,1)

    def test_zone_change_cancels_other_game_reminder_and_honors_manifest_opt_out(self):
        from core.models import TelemetryFrame
        for gid, expected in (("re4_remake", 1), ("gta5", 0)):
            with self.subTest(game=gid):
                frame = TelemetryFrame(game_id=gid, timestamp="now", region={"chapter": 1, "zone_id": 40100})
                self.c._on_telemetry(frame.model_dump(mode="json", exclude_none=True))
                self.c._voice.cancel.reset_mock()
                self.c._voice_active = self.c._reminding = True
                frame.region.zone_id = 50200
                self.c._on_telemetry(frame.model_dump(mode="json", exclude_none=True))
                self.assertEqual(self.c._voice.cancel.call_count, expected)
                self.assertEqual(self.c._voice_active, expected == 0)

class TestReadOnlyAdapterCapabilities(unittest.TestCase):
    def test_other_adapters_readonly_and_typeerror_is_not_replayed(self):
        class Adapter(BaseGameAdapter):
            game_id="example"
            def transform(self,raw): return None
            def answer_question(self,question,frame,*,allow_side_effects=False):
                self.calls.append(allow_side_effects)
                raise TypeError("business logic failed")
        adapter=Adapter();adapter.calls=[]
        with self.assertRaisesRegex(TypeError,"business logic failed"):
            LlmGuideAgent._adapter_answer(adapter,"question",None,allow_side_effects=True)
        self.assertEqual(adapter.calls,[False])
        adapter.calls=[]
        with self.assertRaisesRegex(TypeError,"business logic failed"):
            LlmGuideAgent._adapter_voice_answer(adapter,"question",None,allow_side_effects=True)
        self.assertEqual(adapter.calls,[False])

    def test_legacy_signature_is_invoked_once(self):
        class Adapter:
            supports_voice_navigation=False
            def answer_question(self,question,frame): self.calls+=1
        adapter=Adapter();adapter.calls=0
        LlmGuideAgent._adapter_answer(adapter,"question",None,allow_side_effects=True)
        self.assertEqual(adapter.calls,1)

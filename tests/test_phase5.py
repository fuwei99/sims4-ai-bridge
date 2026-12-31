#!/usr/bin/env python3
"""Phase 5 tests: modal dialog hooks + auto-answer (in-game, HTTP, CLI, MCP).

Run:
    python tests/test_phase5.py -v
    python -m unittest discover -s tests -v
"""

import contextlib
import importlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ('in_game_mod', 'mock', 'scripts', 'external', 'tests', 'mcp_server'):
    path = os.path.join(ROOT, sub)
    if path not in sys.path:
        sys.path.insert(0, path)

import mcp_server as mcp  # noqa: E402
import mock_server  # noqa: E402
import s4cli  # noqa: E402
import test_phase1 as p1  # noqa: E402
from s4bridge import config as s4config  # noqa: E402
from s4bridge import dialogs as dialogs_mod  # noqa: E402
from s4bridge.bridge import Bridge  # noqa: E402
from s4bridge.dispatch import BridgeError  # noqa: E402

http = p1.http

BUTTON_OK = 1
BUTTON_CANCEL = 2
BUTTON_CLOSED = 3
BUTTON_ACCEPT = 4
BUTTON_DECLINE = 5


# ---------------------------------------------------------------------- fake TS4 UI
class FakeButtonType(object):
    DIALOG_RESPONSE_OK = BUTTON_OK
    DIALOG_RESPONSE_CANCEL = BUTTON_CANCEL
    DIALOG_RESPONSE_CLOSED = BUTTON_CLOSED
    DIALOG_RESPONSE_ACCEPT = BUTTON_ACCEPT
    DIALOG_RESPONSE_DECLINE = BUTTON_DECLINE


class FakePhoneRingType(object):
    NO_RING = 0
    RING = 1


class FakeResponse(object):
    def __init__(self, response_id, ui_request, text_hash=900):
        self.dialog_response_id = response_id
        self.text = types.SimpleNamespace(hash=text_hash, tokens=[])
        self.ui_request = types.SimpleNamespace(name=ui_request)


class FakeDialog(object):
    def __init__(self, dialog_id, responses=(), phone=False, title_hash=111, text_hash=222,
                 persist=True, picker_rows=None, owner=None):
        self.dialog_id = dialog_id
        self.responses = list(responses)
        self.title = types.SimpleNamespace(hash=title_hash, tokens=[])
        self.text = types.SimpleNamespace(hash=text_hash, tokens=[])
        self.owner = owner or types.SimpleNamespace(sim_id=1002, full_name='陈阿野')
        self._phone = phone
        self.persist = persist
        if picker_rows is not None:
            self.picker_rows = list(picker_rows)

    def get_phone_ring_type(self):
        return FakePhoneRingType.RING if self._phone else FakePhoneRingType.NO_RING


def phone_dialog(dialog_id=7001):
    return FakeDialog(dialog_id, phone=True, responses=[
        FakeResponse(1, 'DIALOG_RESPONSE_ACCEPT'),
        FakeResponse(2, 'DIALOG_RESPONSE_DECLINE'),
    ])


def story_dialog(dialog_id=7002):
    return FakeDialog(dialog_id, responses=[FakeResponse(1, 'DIALOG_RESPONSE_OK')])


def make_service_class():
    class FakeUiDialogService(object):
        def __init__(self):
            self._active_dialogs = {}
            self.shown_calls = []
            self.responded = []
            self.picks = []

        def dialog_show(self, dialog, phone_ring_type=None, *args, **kwargs):
            self.shown_calls.append((dialog, phone_ring_type))
            if getattr(dialog, 'persist', True):
                self._active_dialogs[dialog.dialog_id] = dialog
            return True

        def dialog_respond(self, dialog_id, response_id, client=None):
            self.responded.append((dialog_id, response_id, client))
            return self._active_dialogs.pop(dialog_id, None) is not None

        def _dialog_cancel_internal(self, dialog, *args, **kwargs):
            self._active_dialogs.pop(getattr(dialog, 'dialog_id', None), None)
            return True

        def dialog_pick_result(self, dialog_id, picked_results=None):
            self.picks.append((dialog_id, list(picked_results or [])))
            return True

    return FakeUiDialogService


def make_fake_ui():
    """Fresh fake ``ui`` package + ``services`` module for one test."""
    dialog_mod = types.ModuleType('ui.ui_dialog')
    dialog_mod.ButtonType = FakeButtonType
    dialog_mod.PhoneRingType = FakePhoneRingType
    service_cls = make_service_class()
    service_mod = types.ModuleType('ui.ui_dialog_service')
    service_mod.UiDialogService = service_cls
    ui = types.ModuleType('ui')
    ui.ui_dialog = dialog_mod
    ui.ui_dialog_service = service_mod

    svc = service_cls()
    services = types.ModuleType('services')
    services.ui_dialog_service = lambda: svc
    services.client_manager = lambda: types.SimpleNamespace(get_first_client=lambda: 'client-1')
    services.sim_info_manager = lambda: types.SimpleNamespace(
        get=lambda sid: types.SimpleNamespace(full_name='陈阿野') if int(sid) == 1002 else None)
    modules = {
        'ui': ui,
        'ui.ui_dialog': dialog_mod,
        'ui.ui_dialog_service': service_mod,
        'services': services,
    }
    return modules, svc


class DialogCase(unittest.TestCase):
    """Installs fake ``ui``/``services`` modules and reloads s4bridge.dialogs."""

    settings = {'auto': 'calls', 'calls_as_popups': False, 'delay': 0.0}

    def setUp(self):
        self._saved = {}
        self.svc = None
        self._install_fakes()

    def _install_fakes(self):
        modules, svc = make_fake_ui()
        self.svc = svc
        for name, mod in modules.items():
            self._saved[name] = sys.modules.get(name)
            sys.modules[name] = mod
        self.dialogs = importlib.reload(dialogs_mod)
        self.dialogs._state['settings'].update(self.settings)

    def tearDown(self):
        for name, mod in self._saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod
        importlib.reload(dialogs_mod)


# ---------------------------------------------------------------------- in-game module
class TestDialogHooks(DialogCase):
    def test_install_hooks_captures_shown_dialogs(self):
        self.assertTrue(self.dialogs.install_hooks())
        self.svc.dialog_show(phone_dialog(), FakePhoneRingType.NO_RING)
        items = self.dialogs.list_dialogs()
        self.assertEqual(len(items), 1)
        brief = items[0]
        self.assertEqual(brief['dialog_id'], 7001)
        self.assertTrue(brief['phone_call'])
        self.assertEqual(brief['title'], {'hash': 111})
        self.assertEqual([r['response_id'] for r in brief['responses']], [1, 2])
        self.assertEqual([r['ui_request'] for r in brief['responses']],
                         ['DIALOG_RESPONSE_ACCEPT', 'DIALOG_RESPONSE_DECLINE'])
        self.assertEqual(self.dialogs.status()['stats']['shown'], 1)

    def test_auto_declines_phone_call(self):
        self.dialogs.install_hooks()
        self.svc.dialog_show(phone_dialog(), FakePhoneRingType.NO_RING)
        self.dialogs.tick(now=time.time() + 0.01)
        self.assertEqual(self.svc.responded, [(7001, 2, 'client-1')])
        self.assertEqual(self.dialogs.list_dialogs(), [])
        self.assertEqual(self.dialogs.status()['stats']['auto_answered'], 1)

    def test_non_phone_dialog_is_left_alone_in_calls_mode(self):
        self.dialogs.install_hooks()
        self.svc.dialog_show(story_dialog(), FakePhoneRingType.NO_RING)
        self.dialogs.tick(now=10.0)
        self.dialogs.tick(now=10.1)
        self.assertEqual(self.svc.responded, [])
        self.assertEqual(len(self.dialogs.list_dialogs()), 1)

    def test_all_mode_answers_single_button_dialog(self):
        self.dialogs._state['settings']['auto'] = 'all'
        self.dialogs.install_hooks()
        self.svc.dialog_show(story_dialog(), FakePhoneRingType.NO_RING)
        self.dialogs.tick(now=time.time())
        self.dialogs.tick(now=time.time() + 0.05)
        self.assertEqual(self.svc.responded, [(7002, 1, 'client-1')])

    def test_off_mode_never_answers(self):
        self.dialogs._state['settings']['auto'] = 'off'
        self.dialogs.install_hooks()
        self.svc.dialog_show(phone_dialog(), FakePhoneRingType.NO_RING)
        self.dialogs.tick(now=time.time())
        self.dialogs.tick(now=time.time() + 0.05)
        self.assertEqual(self.svc.responded, [])
        self.assertEqual(len(self.dialogs.list_dialogs()), 1)

    def test_delay_holds_the_answer(self):
        self.dialogs._state['settings']['delay'] = 1.0
        self.dialogs.install_hooks()
        self.svc.dialog_show(phone_dialog(), FakePhoneRingType.NO_RING)
        base = time.time()
        self.dialogs.tick(now=base + 0.1)
        self.dialogs.tick(now=base + 0.5)
        self.assertEqual(self.svc.responded, [])
        self.dialogs.tick(now=base + 1.2)
        self.assertEqual(len(self.svc.responded), 1)

    def test_ring_hook_turns_ringing_call_into_popup(self):
        self.dialogs._state['settings']['calls_as_popups'] = True
        self.dialogs.install_hooks()
        self.assertTrue(self.dialogs.install_ring_hook())
        self.svc.dialog_show(phone_dialog(), FakePhoneRingType.RING)
        self.assertEqual(self.svc.shown_calls[0][1], FakePhoneRingType.NO_RING)
        self.assertTrue(self.dialogs.list_dialogs()[0]['phone_call'])
        self.dialogs.tick(now=time.time())
        self.dialogs.tick(now=time.time() + 0.05)
        self.assertEqual(self.svc.responded, [(7001, 2, 'client-1')])

    def test_ring_hook_leaves_calls_ringing_when_disabled(self):
        self.dialogs._state['settings']['calls_as_popups'] = False
        self.dialogs.install_hooks()
        self.dialogs.install_ring_hook()
        self.svc.dialog_show(phone_dialog(), FakePhoneRingType.RING)
        self.assertEqual(self.svc.shown_calls[0][1], FakePhoneRingType.RING)

    def test_respond_with_aliases(self):
        self.dialogs.install_hooks()
        self.svc.dialog_show(phone_dialog(), FakePhoneRingType.NO_RING)
        result = self.dialogs.respond(7001, 'cancel')
        self.assertTrue(result['ok'])
        self.assertEqual(result['response_id'], BUTTON_CANCEL)
        self.assertFalse(result['still_open'])
        self.assertEqual(self.svc.responded[-1][:2], (7001, BUTTON_CANCEL))

    def test_respond_with_numeric_id_and_auto(self):
        self.dialogs.install_hooks()
        self.svc.dialog_show(phone_dialog(7001), FakePhoneRingType.NO_RING)
        self.assertEqual(self.dialogs.respond(7001, 1)['response_id'], 1)
        self.svc.dialog_show(phone_dialog(7003), FakePhoneRingType.NO_RING)
        self.assertEqual(self.dialogs.respond(7003)['response_id'], 2)

    def test_respond_errors(self):
        self.dialogs.install_hooks()
        with self.assertRaises(BridgeError) as ctx:
            self.dialogs.respond(9999)
        self.assertEqual(ctx.exception.code, 'dialog_not_found')
        self.assertEqual(ctx.exception.http_status, 404)
        self.svc.dialog_show(phone_dialog(), FakePhoneRingType.NO_RING)
        with self.assertRaises(BridgeError) as ctx:
            self.dialogs.respond(7001, 'nonsense')
        self.assertEqual(ctx.exception.code, 'bad_request')
        with self.assertRaises(BridgeError) as ctx:
            self.dialogs.respond('abc', 'ok')
        self.assertEqual(ctx.exception.code, 'bad_request')

    def test_respond_picker_selects_rows(self):
        self.dialogs.install_hooks()
        rows = [types.SimpleNamespace(option_id=11, sim_id=1002), types.SimpleNamespace(option_id=12, sim_id=None)]
        dialog = FakeDialog(7010, responses=[FakeResponse(1, 'DIALOG_RESPONSE_OK')], picker_rows=rows)
        self.svc.dialog_show(dialog, FakePhoneRingType.NO_RING)
        result = self.dialogs.respond(7010, 'ok', picked=['1002'])
        self.assertTrue(result['ok'])
        self.assertEqual(self.svc.picks, [(7010, [11])])
        self.assertEqual(self.svc.responded[-1][:2], (7010, BUTTON_OK))

    def test_picker_is_never_auto_answered(self):
        self.dialogs._state['settings']['auto'] = 'all'
        self.dialogs.install_hooks()
        rows = [types.SimpleNamespace(option_id=11, sim_id=1002)]
        self.svc.dialog_show(FakeDialog(7011, responses=[FakeResponse(1, 'DIALOG_RESPONSE_OK')], picker_rows=rows),
                             FakePhoneRingType.NO_RING)
        self.dialogs.tick(now=10.0)
        self.dialogs.tick(now=10.1)
        self.assertEqual(self.svc.responded, [])

    def test_update_settings_validation(self):
        self.assertEqual(self.dialogs.update_settings({'auto': 'all'})['auto'], 'all')
        self.assertEqual(self.dialogs.update_settings({'delay': 2})['delay'], 2.0)
        with self.assertRaises(BridgeError) as ctx:
            self.dialogs.update_settings({'auto': 'bogus'})
        self.assertEqual(ctx.exception.code, 'bad_request')
        with self.assertRaises(BridgeError) as ctx:
            self.dialogs.update_settings({'delay': 'soon'})
        self.assertEqual(ctx.exception.code, 'bad_request')

    def test_tick_without_ui_module_is_safe(self):
        # no fake ui package at all: hooks cannot be installed, tick must stay quiet
        for name in ('ui', 'ui.ui_dialog', 'ui.ui_dialog_service'):
            sys.modules.pop(name, None)
        self.dialogs = importlib.reload(dialogs_mod)
        self.dialogs.tick(now=10.0)
        self.assertFalse(self.dialogs.status()['hooked'])


# ---------------------------------------------------------------------- HTTP endpoints
class TestAfkDefaults(unittest.TestCase):
    def test_default_dialog_policy_answers_everything(self):
        saved = os.environ.pop('S4BRIDGE_AUTO_DIALOGS', None)
        try:
            self.assertEqual(dialogs_mod._env_settings()['auto'], 'all')
        finally:
            if saved is not None:
                os.environ['S4BRIDGE_AUTO_DIALOGS'] = saved

    def test_afk_cheats_default_and_override(self):
        from s4bridge import bridge as bridge_mod
        saved = os.environ.pop('S4BRIDGE_AFK_CHEATS', None)
        try:
            self.assertEqual(bridge_mod._afk_cheat_commands(),
                             ['ui.dialog.auto_respond', 'Household.autopay_bills true'])
            os.environ['S4BRIDGE_AFK_CHEATS'] = 'off'
            self.assertEqual(bridge_mod._afk_cheat_commands(), [])
            os.environ['S4BRIDGE_AFK_CHEATS'] = 'cmd_a; cmd_b'
            self.assertEqual(bridge_mod._afk_cheat_commands(), ['cmd_a', 'cmd_b'])
        finally:
            os.environ.pop('S4BRIDGE_AFK_CHEATS', None)
            if saved is not None:
                os.environ['S4BRIDGE_AFK_CHEATS'] = saved


class TestDialogEndpoints(DialogCase):
    settings = {'auto': 'off', 'calls_as_popups': False, 'delay': 0.0}

    def setUp(self):
        self._saved = {}
        self._install_fakes()
        self.adapter = p1.RecordingAdapter()
        self.cfg = s4config.Config(host='127.0.0.1', port=0, tick_seconds=0.05,
                                   timeout_seconds=0.4)
        self.bridge = Bridge(adapter=self.adapter, config=self.cfg)
        self.bridge.start(install_alarm=False)
        self.base = 'http://127.0.0.1:%d' % self.bridge.port
        self._stop = threading.Event()
        self._ticker = threading.Thread(target=self._tick_loop, name='s4bridge-ticker')
        self._ticker.daemon = True
        self._ticker.start()
        self._wait_ticks(2)

    def _tick_loop(self):
        while not self._stop.is_set():
            self.bridge.tick()
            time.sleep(0.01)

    def _wait_ticks(self, minimum, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            status, payload = http('GET', self.base + '/health')
            if status == 200 and payload['data']['game']['ticks'] >= minimum:
                return payload['data']
            time.sleep(0.01)
        self.fail('bridge did not tick')

    def tearDown(self):
        self._stop.set()
        self._ticker.join(timeout=2)
        self.bridge.stop()
        DialogCase.tearDown(self)

    def test_health_reports_dialog_hooks(self):
        status, payload = http('GET', self.base + '/health')
        self.assertEqual(status, 200)
        info = payload['data']['dialogs']
        self.assertTrue(info['hooked'])
        self.assertEqual(info['settings']['auto'], 'off')
        self.assertIn('stats', info)

    def test_list_dialogs_and_respond(self):
        self.svc.dialog_show(phone_dialog(), FakePhoneRingType.NO_RING)
        status, payload = http('GET', self.base + '/dialogs')
        self.assertEqual(status, 200)
        data = payload['data']
        self.assertEqual(data['count'], 1)
        self.assertEqual(data['dialogs'][0]['dialog_id'], 7001)
        self.assertTrue(data['dialogs'][0]['phone_call'])

        status, payload = http('POST', self.base + '/dialogs/7001/respond', {'response_id': 'cancel'})
        self.assertEqual(status, 200)
        self.assertEqual(payload['data']['response_id'], BUTTON_CANCEL)
        self.assertFalse(payload['data']['still_open'])
        self.assertEqual(self.svc.responded[-1], (7001, BUTTON_CANCEL, 'client-1'))

        status, payload = http('GET', self.base + '/dialogs')
        self.assertEqual(payload['data']['count'], 0)

    def test_respond_unknown_and_bad_id(self):
        status, payload = http('POST', self.base + '/dialogs/4242/respond', {})
        self.assertEqual(status, 404)
        self.assertEqual(payload['error']['code'], 'dialog_not_found')
        self.assertEqual(payload['error']['details']['open'], [])
        status, payload = http('POST', self.base + '/dialogs/abc/respond', {})
        self.assertEqual(status, 400)
        self.assertEqual(payload['error']['code'], 'bad_request')
        status, payload = http('POST', self.base + '/dialogs/7001/respond', {'response_id': True})
        self.assertEqual(status, 400)

    def test_settings_endpoint_and_auto_answer(self):
        status, payload = http('POST', self.base + '/dialogs/settings', {'auto': 'calls', 'delay': 0.0})
        self.assertEqual(status, 200)
        self.assertEqual(payload['data']['auto'], 'calls')
        self.svc.dialog_show(phone_dialog(), FakePhoneRingType.NO_RING)
        deadline = time.time() + 3.0
        while time.time() < deadline and self.svc.responded == []:
            time.sleep(0.02)
        self.assertEqual(self.svc.responded, [(7001, 2, 'client-1')])
        status, payload = http('GET', self.base + '/health')
        self.assertGreaterEqual(payload['data']['dialogs']['stats']['auto_answered'], 1)

        status, payload = http('POST', self.base + '/dialogs/settings', {'auto': 'bogus'})
        self.assertEqual(status, 400)
        status, payload = http('POST', self.base + '/dialogs/settings', {'delay': 'soon'})
        self.assertEqual(status, 400)

    def test_dialogs_answered_on_main_thread(self):
        self.svc.dialog_show(phone_dialog(), FakePhoneRingType.NO_RING)
        http('POST', self.base + '/dialogs/7001/respond', {'response_id': 'ok'})
        self.assertEqual(self.svc.responded[-1][:2], (7001, 1))


# ---------------------------------------------------------------------- mock server + CLI + MCP
class MockDialogCase(unittest.TestCase):
    def setUp(self):
        self.game = mock_server.MockGame(decay_per_second=0.0)
        self.server = mock_server.build_server('127.0.0.1', 0, game=self.game, quiet=True)
        self.stop = mock_server.start_in_thread(self.server)
        self.base = 'http://127.0.0.1:%d' % self.server.server_address[1]
        self.tmp = tempfile.mkdtemp(prefix='s4-dialog-')
        self._env = {}
        os.environ['S4BRIDGE_NO_LOG'] = '1'
        os.environ['S4BRIDGE_YIELD_FILE'] = os.path.join(self.tmp, 'yield.json')
        os.environ.pop('S4_ACTIVE_SIM', None)
        os.environ.pop('S4BRIDGE_URL', None)
        os.environ.pop('S4BRIDGE_TOKEN', None)

    def tearDown(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        for key in ('S4BRIDGE_NO_LOG', 'S4_ACTIVE_SIM', 'S4BRIDGE_URL', 'S4BRIDGE_TOKEN',
                    'S4BRIDGE_YIELD_FILE'):
            os.environ.pop(key, None)

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = s4cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class TestMockDialogs(MockDialogCase):
    def test_list_and_respond(self):
        status, payload = http('GET', self.base + '/dialogs')
        self.assertEqual(status, 200)
        data = payload['data']
        self.assertEqual(data['count'], 2)
        self.assertEqual([d['dialog_id'] for d in data['dialogs']], [7001, 7002])
        self.assertTrue(data['dialogs'][0]['phone_call'])
        self.assertFalse(data['dialogs'][1]['phone_call'])
        self.assertTrue(data['status']['hooked'])

        status, payload = http('POST', self.base + '/dialogs/7001/respond', {'response_id': 'auto'})
        self.assertEqual(status, 200)
        self.assertEqual(payload['data']['response_id'], 2)
        self.assertFalse(payload['data']['still_open'])

        status, payload = http('GET', self.base + '/dialogs')
        self.assertEqual(payload['data']['count'], 1)
        self.assertEqual(payload['data']['dialogs'][0]['dialog_id'], 7002)

    def test_respond_errors(self):
        status, payload = http('POST', self.base + '/dialogs/4242/respond', {})
        self.assertEqual(status, 404)
        self.assertEqual(payload['error']['code'], 'dialog_not_found')
        status, payload = http('POST', self.base + '/dialogs/7001/respond', {'response_id': 99})
        self.assertEqual(status, 422)
        self.assertEqual(payload['error']['code'], 'dialog_respond_failed')
        status, payload = http('POST', self.base + '/dialogs/7001/respond', {'response_id': True})
        self.assertEqual(status, 400)
        status, payload = http('POST', self.base + '/dialogs/7001/respond', {'picked': 'x'})
        self.assertEqual(status, 400)

    def test_settings(self):
        status, payload = http('POST', self.base + '/dialogs/settings', {'auto': 'all', 'delay': 1.5})
        self.assertEqual(status, 200)
        self.assertEqual(payload['data']['auto'], 'all')
        self.assertEqual(payload['data']['delay'], 1.5)
        status, payload = http('POST', self.base + '/dialogs/settings', {'auto': 'nope'})
        self.assertEqual(status, 400)
        status, payload = http('GET', self.base + '/health')
        self.assertEqual(payload['data']['dialogs']['settings']['auto'], 'all')


class TestCliDialogs(MockDialogCase):
    def test_dialogs_and_respond(self):
        code, out, err = self.run_cli(['--base-url', self.base, 'dialogs'])
        self.assertEqual(code, 0, msg=err)
        self.assertIn('2 open dialog(s)', out)
        self.assertIn('UiDialogPhoneCall', out)
        self.assertIn('2:DIALOG_RESPONSE_DECLINE', out)

        code, out, err = self.run_cli(['--base-url', self.base, 'respond', '7001'])
        self.assertEqual(code, 0, msg=err)
        self.assertIn('answered dialog 7001', out)
        self.assertIn('response 2', out)

        code, out, err = self.run_cli(['--base-url', self.base, 'respond', '7002', '--response', 'ok'])
        self.assertEqual(code, 0, msg=err)
        self.assertIn('response 1', out)

        code, out, err = self.run_cli(['--base-url', self.base, 'respond', '7001'])
        self.assertEqual(code, 1)
        self.assertIn('dialog_not_found', err)

        code, out, err = self.run_cli(['--base-url', self.base, 'dialogs', '--auto', 'all', '--delay', '2'])
        self.assertEqual(code, 0, msg=err)
        self.assertIn('auto=all', out)
        self.assertIn('delay=2.0', out)


class TestMcpDialogs(MockDialogCase):
    def make_server(self):
        return mcp.McpServer(base_url=self.base, token='', log_dir=os.path.join(self.tmp, 'logs'))

    def call(self, server, name, arguments=None):
        result = server.call_tool(name, arguments or {})
        return result, json.loads(result['content'][0]['text'])

    def test_tools_registered(self):
        server = self.make_server()
        names = [t['name'] for t in server.tool_descriptors()]
        for expected in ('list_dialogs', 'respond_dialog', 'set_dialog_policy'):
            self.assertIn(expected, names)

    def test_list_and_respond(self):
        server = self.make_server()
        result, payload = self.call(server, 'list_dialogs')
        self.assertFalse(result['isError'])
        self.assertEqual(payload['data']['count'], 2)

        result, payload = self.call(server, 'respond_dialog', {'dialog_id': 7001})
        self.assertFalse(result['isError'])
        self.assertEqual(payload['data']['response_id'], 2)

        result, payload = self.call(server, 'list_dialogs')
        self.assertEqual(payload['data']['count'], 1)

        result, payload = self.call(server, 'respond_dialog', {'dialog_id': 4242})
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'dialog_not_found')

    def test_respond_argument_validation(self):
        server = self.make_server()
        result, payload = self.call(server, 'respond_dialog', {'dialog_id': ''})
        self.assertTrue(result['isError'])
        result, payload = self.call(server, 'respond_dialog', {'dialog_id': 7001, 'picked': 'x'})
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'bad_request')

    def test_set_policy(self):
        server = self.make_server()
        result, payload = self.call(server, 'set_dialog_policy', {'auto': 'all', 'delay': 1})
        self.assertFalse(result['isError'])
        self.assertEqual(payload['data']['auto'], 'all')
        result, payload = self.call(server, 'set_dialog_policy', {'auto': 'nope'})
        self.assertTrue(result['isError'])
        result, payload = self.call(server, 'set_dialog_policy', {})
        self.assertTrue(result['isError'])


if __name__ == '__main__':
    unittest.main(verbosity=2)

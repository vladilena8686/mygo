"""Startup, cross-OS discovery and token regressions; all writes use temp dirs."""
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

import serve
from llmboard import cli, server
from llmboard.game import Game
from llmboard.util import local_path


class TestConnection(unittest.TestCase):
    def test_unreachable_move_does_not_create_offline_game(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / '.llmboard').mkdir()
            (root / '.llmboard/server.json').write_text(json.dumps({
                'file': r'E:\somewhere\games\game.sgf', 'url': 'http://127.0.0.1:8766',
            }))
            before = list(root.rglob('*'))
            args = cli.build_parser().parse_args(['move', 'Q16'])
            with patch.object(cli, 'ROOT', root), patch.object(cli, '_health', return_value=None), \
                    patch.object(cli, '_wsl_host', return_value=None), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    cli._Context(args)
            self.assertEqual(before, list(root.rglob('*')))

    def test_explicit_offline_ignores_foreign_runtime_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / '.llmboard').mkdir()
            (root / '.llmboard/server.json').write_text(json.dumps({'file': r'E:\wrong.sgf'}))
            args = cli.build_parser().parse_args(['--offline', 'state'])
            with patch.object(cli, 'ROOT', root), contextlib.redirect_stderr(io.StringIO()):
                ctx = cli._Context(args)
            self.assertEqual(ctx.file, root / 'games/game.sgf')

    def test_wsl_gateway_discovery(self):
        args = cli.build_parser().parse_args(['status'])
        info = {'ok': True, 'file': str(Path.cwd() / 'games/game.sgf')}
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(cli, '_wsl_host', return_value='172.24.16.1'), \
                patch.object(cli, '_health', side_effect=[None, info]) as health:
            ctx = cli._Context(args)
        self.assertTrue(ctx.online)
        self.assertEqual(ctx.url, 'http://172.24.16.1:8765')
        self.assertEqual([x.args[0] for x in health.call_args_list],
                         ['http://127.0.0.1:8765', 'http://172.24.16.1:8765'])

    def test_shared_drive_path(self):
        if os.name == 'nt':
            self.assertEqual(local_path('/mnt/e/board/games/game.sgf'), Path('E:/board/games/game.sgf'))
        else:
            self.assertEqual(local_path(r'E:\board\games\game.sgf'), Path('/mnt/e/board/games/game.sgf'))

    def test_token_environment_and_pass(self):
        with patch.dict(os.environ, {'LLMBOARD_TOKEN': 'own-token'}):
            for command in (['move', 'Q16'], ['pass']):
                self.assertEqual(cli.build_parser().parse_args(command).token, 'own-token')
            self.assertEqual(cli.build_parser().parse_args(['pass', '--token', 'override']).token, 'override')

    def test_game_option_parsing_and_online_context(self):
        # --game 可以写在子命令前或后
        for argv in (['--game', 'g2', 'state'], ['state', '--game', 'g2']):
            self.assertEqual(cli.build_parser().parse_args(argv).game, 'g2')
        self.assertIsNone(cli.build_parser().parse_args(['state']).game)

        info = {'ok': True, 'file': str(Path.cwd() / 'games/game.sgf')}
        args = cli.build_parser().parse_args(['state', '--game', 'g2'])
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(cli, '_wsl_host', return_value=None), \
                patch.object(cli, '_health', return_value=info):
            ctx = cli._Context(args)
        self.assertTrue(ctx.online)
        self.assertEqual(ctx.api.game, 'g2')
        self.assertEqual(ctx.api.base, 'http://127.0.0.1:8765/g/g2')

    def test_game_env_and_conflicts(self):
        info = {'ok': True, 'file': str(Path.cwd() / 'games/game.sgf')}
        args = cli.build_parser().parse_args(['state'])
        with patch.dict(os.environ, {'LLMBOARD_GAME': 'g9'}, clear=True), \
                patch.object(cli, '_wsl_host', return_value=None), \
                patch.object(cli, '_health', return_value=info):
            ctx = cli._Context(args)
        self.assertEqual(ctx.api.base, 'http://127.0.0.1:8765/g/g9')

        with patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli._Context(cli.build_parser().parse_args(['--offline', 'state', '--game', 'g2']))
            with self.assertRaises(SystemExit):
                cli._Context(cli.build_parser().parse_args(['--file', 'x.sgf', 'state', '--game', 'g2']))
            with self.assertRaises(SystemExit):
                cli._Context(cli.build_parser().parse_args(['state', '--game', '非法 id!']))


class TestStartup(unittest.TestCase):
    def test_busy_port_does_not_load_or_create_game(self):
        with tempfile.TemporaryDirectory() as td, socket.socket() as occupied:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            root = Path(td)
            with self.assertRaises(SystemExit):
                server.run_server(root / 'missing.sgf', root,
                                  port=occupied.getsockname()[1], state_file=False)
            self.assertEqual(list(root.iterdir()), [])

    def test_repeated_launch_opens_existing_service(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            file = root / 'game.sgf'
            info = {'ok': True, 'file': str(file), 'pid': 123, 'started': 'test'}
            with patch.object(serve, 'RUNTIME', root / '.llmboard'), \
                    patch.object(serve, '_health', return_value=info), \
                    patch.object(serve.webbrowser, 'open') as browser, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(serve.reuse_running(file))
            browser.assert_called_once_with('http://127.0.0.1:8765')
            self.assertEqual(json.loads((root / '.llmboard/server.json').read_text())['port'], 8765)

    def test_second_launch_opens_another_game_on_running_hub(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            other = root / 'other.sgf'
            info = {'ok': True, 'file': str(root / 'game.sgf'), 'pid': 1,
                    'default': 'main', 'games': 2}
            with patch.object(serve, 'RUNTIME', root / '.llmboard'), \
                    patch.object(serve, '_health', return_value=info), \
                    patch.object(serve, '_post_json',
                                 return_value={'ok': True, 'game': {'id': 'g2'},
                                               'default': 'main'}) as posted, \
                    patch.object(serve.webbrowser, 'open') as browser, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(serve.reuse_running(str(other)))
            posted.assert_called_once()
            self.assertEqual(posted.call_args[0][0], 'http://127.0.0.1:8765/api/games/open')
            browser.assert_called_once_with('http://127.0.0.1:8765/g/g2/')

    def test_production_launcher_rejects_alternate_port(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                serve.main(['--port', '8766'])


class TestTokenHTTP(unittest.TestCase):
    def test_tokens_and_external_reload_on_temporary_board(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            file = root / 'game.sgf'
            file.write_text(Game().to_sgf(), encoding='utf-8')
            hub = server.Hub(root, state_file=False, default_file=file)
            svc = hub.session()
            (root / '.llmboard/tokens.json').write_text(json.dumps({'black': 'black-test', 'white': 'white-test'}))
            handler = type('TestHandler', (server.Handler,), {'hub': hub})
            httpd = server._Httpd(('127.0.0.1', 0), handler)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            url = f'http://127.0.0.1:{httpd.server_port}'
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            def play(body, path='/api/play'):
                req = urllib.request.Request(url + path, data=json.dumps(body).encode(),
                                             headers={'Content-Type': 'application/json'})
                with opener.open(req, timeout=3) as response:
                    return json.load(response)
            try:
                original = file.read_bytes()
                for token in (None, 'white-test'):
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        play({'coord': 'Q16', 'color': 'b', 'token': token})
                    self.assertEqual(caught.exception.code, 403)
                    self.assertEqual(file.read_bytes(), original)
                self.assertEqual(play({'coord': 'Q16', 'color': 'b', 'token': 'black-test'})['state']['move_number'], 1)
                self.assertEqual(play({'coord': 'D4', 'color': 'w', 'token': 'white-test'})['state']['move_number'], 2)
                # Moving the cursor back does not delete moves from the SGF tree.
                svc.mutate(lambda game: game.undo())
                self.assertIn(';B[pd]', file.read_text())
                self.assertIn(';W[dp]', file.read_text())
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=3)


if __name__ == '__main__':
    unittest.main(verbosity=2)

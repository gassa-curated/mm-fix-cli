#!/usr/bin/env python3
"""Loopback-only Curated testnet terminal. Run ./curated-gui."""
import argparse
import asyncio
import contextlib
import fcntl
import json
import logging
from pathlib import Path
import secrets
import signal

from aiohttp import web
from gui_core import Service
from gui_login import LoginError, LoginHost
from gui_strategies import SCRIPTS

HERE = Path(__file__).resolve().parent
ASSETS = HERE / 'gui_assets'


def application(service, port, token=None):
    host = service if isinstance(service, LoginHost) else LoginHost(
        getattr(service, 'state_dir', HERE / 'state/gui'), service, start_background=False)
    token = token or secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    # Browsers share host cookies across ports. Separate local terminals must
    # not invalidate each other's session cookie when either page is opened.
    cookie_name = f'curated_gui_{port}'
    hosts = {f'127.0.0.1:{port}', f'localhost:{port}'}
    origins = {'http://' + host for host in hosts}

    @web.middleware
    async def guard(request, handler):
        if request.host not in hosts:
            raise web.HTTPForbidden(text='Unrecognized local Host')
        if request.path.startswith('/api/'):
            if not secrets.compare_digest(request.cookies.get(cookie_name, ''), token):
                raise web.HTTPForbidden(text='Open the local GUI first')
            origin = request.headers.get('Origin')
            if origin and origin not in origins:
                raise web.HTTPForbidden(text='Cross-origin access is disabled')
            if request.method != 'GET':
                if origin not in origins or not secrets.compare_digest(request.headers.get('X-CSRF-Token', ''), csrf):
                    raise web.HTTPForbidden(text='Invalid local request token')
                if request.content_type != 'application/json':
                    raise web.HTTPUnsupportedMediaType()
        try:
            response = await handler(request)
        except (KeyError, ValueError, TypeError) as exc:
            response = web.json_response({'error': str(exc)}, status=400)
        response.headers.update({
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
            'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        })
        return response

    app = web.Application(middlewares=[guard], client_max_size=128 * 1024)

    async def index(request):
        response = web.FileResponse(ASSETS / 'index.html')
        response.set_cookie(cookie_name, token, httponly=True, samesite='Strict', path='/')
        return response

    async def asset(request):
        name = request.match_info['name']
        if name not in ('app.js', 'style.css', 'favicon.svg', 'favicon.png'):
            raise web.HTTPNotFound()
        return web.FileResponse(ASSETS / name)

    async def bootstrap(request):
        return web.json_response({'csrf': csrf, 'scripts': SCRIPTS, 'network': 'testnet',
                                 'login_required': host.login_required, 'defaults': host.defaults()})

    async def state(request):
        return web.Response(text=json.dumps(host.snapshot(), default=str), content_type='application/json')

    async def login(request):
        try:
            body = await request.json()
            result = await host.login(body)
        except LoginError as exc:
            return web.json_response({'error': str(exc)}, status=400)
        except Exception:
            # Never echo arbitrary parser, SDK or filesystem exception text
            # from a credential-bearing request.
            return web.json_response({'error': 'Local login could not be completed. Check the required fields and try again.'}, status=400)
        return web.json_response(result, status=202)

    async def action(request):
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get('payload', {}), dict):
            raise ValueError('Invalid action payload')
        if body.get('kind') == 'login':
            raise LoginError('Use the local login form to configure credentials.')
        op = host.enqueue(body['request_id'], body['kind'], body.get('payload', {}))
        return web.json_response({'operation_id': op['id'], 'status': op['status']}, status=202)

    app.router.add_get('/', index)
    app.router.add_get('/assets/{name}', asset)
    app.router.add_get('/api/bootstrap', bootstrap)
    app.router.add_get('/api/state', state)
    app.router.add_post('/api/login', login)
    app.router.add_post('/api/action', action)
    return app


async def run(args):
    # Import before installing asyncio's signal handlers: QuickFIX adjusts SIGINT.
    import quickfix
    config_path = args.config.resolve()
    args.state_dir.mkdir(parents=True, exist_ok=True)
    lock = (args.state_dir / 'gui.lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit('A GUI already owns this state directory. Open its browser tab.')
    service = Service(json.loads(config_path.read_text()), config_path.parent, args.state_dir) if config_path.exists() else None
    host = LoginHost(args.state_dir, service)
    runner = web.AppRunner(application(host, args.port), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', args.port).start()
    print(f'Curated terminal: http://127.0.0.1:{args.port}', flush=True)
    print('Testnet only. Keys stay on this computer. Close with Ctrl-C to stop scripts and clean up their orders.', flush=True)
    host.start()
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopped.set)
    if args.connect and not host.login_required:
        host.enqueue('startup-' + secrets.token_hex(8), 'connect', {})
    try:
        await stopped.wait()
    finally:
        try:
            await host.close()
        finally:
            await runner.cleanup()
            lock.close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, default=HERE / 'gui.local.json', help='Optional existing account config; otherwise use the local login form')
    p.add_argument('--state-dir', type=Path, default=HERE / 'state/gui')
    p.add_argument('--port', type=int, default=8790)
    p.add_argument('--connect', action='store_true', help='Connect to testnet on startup; does not submit orders or transfers')
    args = p.parse_args()
    if not 1024 <= args.port <= 65535:
        p.error('port must be 1024..65535')
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(run(args))


if __name__ == '__main__':
    main()

"""ASGI timing without retaining request URLs or running database I/O on the event loop."""
import time
from starlette.concurrency import run_in_threadpool

LOGIN_PATHS = frozenset(('/api/v1/auth/telegram/mini-app','/api/v1/auth/telegram/browser/start','/api/v1/auth/telegram/browser/callback'))


class ApiMetricsMiddleware:
    def __init__(self, app, recorder):
        self.app = app
        self.recorder = recorder

    async def __call__(self, scope, receive, send):
        path = scope.get('path','')
        if scope['type'] != 'http' or scope.get('method') == 'OPTIONS' or not path.startswith('/api/v1/') or path == '/api/v1/metrics/frontend-error':
            return await self.app(scope,receive,send)
        started, status_code, elapsed = time.monotonic(), None, None
        async def measured(message):
            nonlocal status_code,elapsed
            if message['type'] == 'http.response.start':
                status_code = message['status']
            await send(message)
            if message['type'] == 'http.response.body' and not message.get('more_body',False):
                elapsed = (time.monotonic()-started) * 1000
        try:
            await self.app(scope,receive,measured)
        finally:
            if elapsed is not None:
                values=[]
                if path in LOGIN_PATHS:
                    outcome = scope.get('metric_login_outcome')
                    if status_code is not None and status_code >= 500:
                        outcome = 'unavailable'
                    elif outcome is None and status_code in (400,401,403,422,429):
                        outcome = 'rejected'
                    if outcome in ('success','rejected','unavailable'):
                        values.extend(('login_' + key, int(outcome == key)) for key in ('success','rejected','unavailable'))
                try:
                    await run_in_threadpool(self.recorder.record,values,latency={'api_latency':elapsed})
                except Exception:
                    pass

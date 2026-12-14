"""Serve immutable produced artifacts on the existing FastMCP ASGI application."""
from contextlib import contextmanager
import logging
import mimetypes
import os
import re

from starlette.responses import FileResponse, PlainTextResponse, Response

import _artifacts as A


class Download(Response):
    def __init__(self, registry, token):
        super().__init__()
        self.registry,self.token=registry,token

    async def __call__(self,scope,receive,send):
        acquired=self.registry.acquire(self.token)
        if acquired is None:
            return await PlainTextResponse('Artifact unavailable',status_code=404,
                                           headers={'Cache-Control':'private, no-store'})(scope,receive,send)
        snap,name=acquired
        try:
            response=FileResponse(snap.path,filename=name,
                media_type=mimetypes.guess_type(name)[0] or 'application/octet-stream',
                headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
            await response(scope,receive,send)
        finally:
            self.registry.release(snap)


class RedactAccess(logging.Filter):
    def filter(self,record):
        # Uvicorn's AccessFormatter requires its original five arguments.
        if record.name=='uvicorn.access' and isinstance(record.args,tuple) and len(record.args)==5:
            args=list(record.args)
            args[2]=re.sub(r'(/artifacts/)[A-Za-z0-9_-]{16,}',r'\1<redacted>',str(args[2]))
            record.args=tuple(args)
            return True
        message=record.getMessage()
        safe=re.sub(r'(/artifacts/)[A-Za-z0-9_-]{16,}',r'\1<redacted>',message)
        if safe!=message:
            record.msg=safe;record.args=()
        return True


def install(mcp):
    registry=A.Registry() if A.enabled() and A.http_transport() else None
    mcp.artifact_registry=registry
    mcp._artifact_download_route=None
    if registry is None:return
    configured=os.environ.get('TC1C_HTTP_PUBLIC_URL','').strip()
    mcp.artifact_public_url=A.public_url(configured) if configured else None
    @mcp.custom_route('/artifacts/{token}',methods=['GET','HEAD'],name='testpilot_artifact',include_in_schema=False)
    async def download(request):
        return Download(registry,request.path_params['token'])
    mcp._artifact_download_route=mcp._custom_starlette_routes[-1]
    for name in ('uvicorn.access','uvicorn.error','mcp.server.streamable_http'):
        logging.getLogger(name).addFilter(RedactAccess())


@contextmanager
def delivery(mcp):
    registry=getattr(mcp,'artifact_registry',None)
    request=None
    if registry is not None:
        try:request=mcp.get_context().request_context.request
        except (LookupError,ValueError,AttributeError):pass
    if request is None:
        with A.delivery(None,None):yield
        return
    def url(token):
        base=mcp.artifact_public_url
        if base is not None:return base+'/artifacts/'+token
        try:return A.public_url(str(request.url_for('testpilot_artifact',token=token)))
        except (ValueError,RuntimeError,AttributeError):
            A.fail('artifact_http_unavailable','Configure TC1C_HTTP_PUBLIC_URL for the HTTP service.')
    with A.delivery(registry,url):yield


async def serve(mcp,transport):
    """Same SDK ASGI app, with a finite drain for abandoned long downloads."""
    import uvicorn
    app=mcp.sse_app() if transport=='sse' else mcp.streamable_http_app()
    config=uvicorn.Config(app,host=mcp.settings.host,port=mcp.settings.port,
                          log_level=mcp.settings.log_level.lower(),timeout_graceful_shutdown=10)
    await uvicorn.Server(config).serve()

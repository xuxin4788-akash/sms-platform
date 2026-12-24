"""Filter successful polling only. Preserve failed requests and application logs."""
from gunicorn.glogging import Logger


class AccessLogger(Logger):
    def access(self, resp, req, environ, request_time):
        # Invitation paths are bearer credentials, including on failure.
        if any(path in environ.get(k,'') for path in ('/apply/','/capture/') for k in ('PATH_INFO','HTTP_REFERER')):
            return
        if (environ.get('REQUEST_METHOD') == 'POST' and
                environ.get('PATH_INFO') == '/api/work/pulse' and
                str(getattr(resp, 'status', '')).split(' ', 1)[0] == '200'):
            return
        return super().access(resp, req, environ, request_time)

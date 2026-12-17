"""Filter successful polling only. Preserve failed requests and application logs."""
from gunicorn.glogging import Logger


class AccessLogger(Logger):
    def access(self, resp, req, environ, request_time):
        if (environ.get('REQUEST_METHOD') == 'POST' and
                environ.get('PATH_INFO') == '/api/work/pulse' and
                str(getattr(resp, 'status', '')).split(' ', 1)[0] == '200'):
            return
        return super().access(resp, req, environ, request_time)

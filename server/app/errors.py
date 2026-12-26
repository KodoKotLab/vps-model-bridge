"""Client-safe error responses. Do not include requests, commands or subprocess errors."""
from fastapi.responses import JSONResponse

HEADERS = {"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"}


class OpenAIError(Exception):
    def __init__(self, message, *, status_code=400, code="invalid_request",
                 type="invalid_request_error", param=None):
        super().__init__(message)
        self.status_code, self.code = status_code, code
        self.error = {"message": message, "type": type, "code": code, "param": param}

    def response(self):
        return JSONResponse({"error": self.error}, status_code=self.status_code, headers=HEADERS)

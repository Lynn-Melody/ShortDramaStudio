from rest_framework.exceptions import APIException


class AgentError(APIException):
    def __init__(self, status, code, detail):
        self.status_code = status
        self.detail = {"code": code, "detail": detail}


def conflict(code, detail):
    return AgentError(409, code, detail)

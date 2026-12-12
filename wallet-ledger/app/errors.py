"""One error shape everywhere: {"code": ..., "message": ..., "request_id": ...}."""


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def body(self, request_id: str | None) -> dict:
        return {"code": self.code, "message": self.message, "request_id": request_id}


def not_found(what: str, ident) -> ApiError:
    return ApiError(404, f"{what.upper()}_NOT_FOUND", f"{what.replace('_', ' ')} {ident} not found")


def insufficient_funds(account_id: int, balance: int, needed: int) -> ApiError:
    return ApiError(
        422,
        "INSUFFICIENT_FUNDS",
        f"wallet {account_id} has {balance} paise; this transfer needs {needed} paise",
    )

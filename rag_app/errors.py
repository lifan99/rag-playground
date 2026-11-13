"""HTTP-safe service errors, independent of storage and parsing."""
from typing import Any


class ServiceError(Exception):
    def __init__(self, http_status: int, code: str, message: str, document_id: str | None = None):
        self.http_status, self.code, self.message = http_status, code, message
        self.document_id = document_id
        super().__init__(message)

    def body(self) -> dict[str, Any]:
        result = {"document_id": self.document_id, "status": "failed",
                  "error": {"code": self.code, "message": self.message}}
        if self.code == "DELETE_PENDING":
            result.update(deletion_state="pending", retryable=True)
        return result


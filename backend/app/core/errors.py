class DomainError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "domain_error"):
        super().__init__(message)
        self.status = status
        self.code = code


class ProviderError(Exception):
    def __init__(self, message: str, code: str = "provider_error", retryable: bool = False, *, diagnostic=None):
        super().__init__(message)
        self.code, self.retryable = code, retryable
        self.diagnostic = diagnostic


class StructuredOutputError(ProviderError):
    def __init__(self, role: str, kind: str, fields=()):
        super().__init__(f"{role} 返回的结构不合法，未发布答案", "structured_output_invalid",
                         diagnostic={"kind": kind, "fields": list(fields)})


class InterruptedRun(Exception):
    pass


class BudgetExhausted(Exception):
    def __init__(self, category="model_calls"):
        self.category = category
        super().__init__(category)

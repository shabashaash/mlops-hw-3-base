"""thin client of the nimbusdesk http service, identity always comes from the caller context"""
import httpx

from nimbus.agent.context import Ctx


class DomainError(RuntimeError):
    def __init__(self, code, message, status=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class DomainClient:
    def __init__(self, services, retries=3, timeout=20.0):
        self.base_url = services.domain_url.rstrip("/")
        self.key = services.domain_key
        self.retries = retries
        self._client = httpx.Client(timeout=timeout)

    def _headers(self, ctx, extra=None):
        head = {
            "Authorization": f"Bearer {self.key}",
            "X-Nimbus-User": ctx.user_id,
        }
        if extra:
            head.update(extra)
        return head

    def _call(self, ctx, method, path, json_body=None, headers=None):
        try:
            resp = self._client.request(
                method, f"{self.base_url}{path}", json=json_body, headers=self._headers(ctx, headers)
            )
        except httpx.TransportError as exc:
            raise DomainError("unavailable", f"nimbusdesk service is unreachable: {exc}") from exc
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = {"error": {"code": "bad_response", "message": resp.text[:200]}}
            err = body.get("error") or {}
            raise DomainError(err.get("code", "domain_error"), err.get("message", "domain call failed"), resp.status_code)
        return resp.json()

    def account(self, ctx):
        return self._call(ctx, "GET", "/v1/account")

    def status(self, ctx, service_id):
        return self._call(ctx, "GET", f"/v1/services/{service_id}/status")

    def ticket(self, ctx, ticket_id):
        return self._call(ctx, "GET", f"/v1/tickets/{ticket_id}")

    def create_ticket(self, ctx, payload, write_key):
        """one attempt, the caller repeats it with the same write key after a lost response"""
        return self._call(ctx, "POST", "/v1/tickets", payload, {"Idempotency-Key": write_key})

    def identity(self, user_id):
        return self._call(Ctx(user_id, "", ""), "GET", "/v1/identity")

    def health(self):
        resp = self._client.get(f"{self.base_url}/health", headers={"Authorization": f"Bearer {self.key}"})
        return {"status": resp.status_code, "body": resp.json() if resp.status_code < 400 else {}}

"""bearer tokens of the teaching stand, the organization comes from the domain service"""
import time

from fastapi import HTTPException

from nimbus.agent.context import Ctx


class Auth:
    def __init__(self, tokens, resolve=None, ttl=30.0):
        # token to user_id, tokens live in the environment only
        self.tokens = tokens
        self.resolve = resolve
        self.ttl = ttl
        self.cache = {}

    def user_of(self, header):
        if not header or not header.lower().startswith("bearer "):
            raise HTTPException(401, "missing bearer token")
        token = header.split(" ", 1)[1].strip()
        user_id = self.tokens.get(token)
        if user_id is None:
            raise HTTPException(401, "unknown token")
        return user_id

    def ctx(self, header):
        user_id = self.user_of(header)
        now = time.time()
        hit = self.cache.get(user_id)
        if hit and now - hit[0] < self.ttl:
            return hit[1]
        if self.resolve is None:
            raise HTTPException(503, "identity service is not configured")
        try:
            data = self.resolve(user_id)
        except Exception as exc:
            raise HTTPException(503, f"identity lookup failed: {exc}") from exc
        ctx = Ctx(user_id, data["tenant_id"], data["role"])
        self.cache[user_id] = (now, ctx)
        return ctx


def check_admin(header, expected):
    if not expected or not header or header != f"Bearer {expected}":
        raise HTTPException(403, "admin token required")

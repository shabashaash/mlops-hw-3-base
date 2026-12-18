"""identity established by the server from the bearer token"""


class Ctx:
    def __init__(self, user_id, tenant_id, role):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.role = role

    def as_dict(self):
        return {"user_id": self.user_id, "tenant_id": self.tenant_id, "role": self.role}

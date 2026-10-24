"""In-memory policy source for isolated HTTP relay tests."""
from contextlib import contextmanager
from app.services.drivemby_size_relay import LoadedPolicy, SizePolicy


class MemoryPolicySource:
    def __init__(self, policy):
        self.policy = policy

    def load(self):
        return LoadedPolicy(self.policy, None)

    @contextmanager
    def locked(self):
        yield

    def acknowledge(self, loaded):
        pass

    def acknowledge_capability(self, loaded):
        pass


def source(policy):
    return MemoryPolicySource(policy) if isinstance(policy, SizePolicy) else policy

import pytest

from regon_mcp import runtime


@pytest.fixture(autouse=True)
def fresh_runtime():
    """Every test starts from the stdio defaults and leaves nothing behind."""
    runtime.use(runtime.Runtime())
    yield
    runtime.use(runtime.Runtime())

import pytest

from argus.safety import gate


@pytest.fixture(autouse=True, scope="session")
def no_copy_left_running():
    """gate.check keeps its cluster copy running until the program ends. Tests of other folders use it,
    and the tests here start their own copies on the same ports, so it is stopped first."""
    gate.stop_copy()

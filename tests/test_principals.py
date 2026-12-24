import pytest

from sprintctl.principals import same_principal


@pytest.mark.parametrize("left,right,same", [
    ("github:100:0", "github:100:0", True),
    ("github:100:0", "github:100:7", True),
    ("https://issuer.example:8443:user:1", "https://issuer.example:8443:user:2", True),
    ("github:100:0", "github:101:0", False),
    ("github:100:0", "gitlab:100:0", False),
    # Without an epoch there is nothing to strip.
    ("local:100", "local:101", False),
    ("worker-1", "worker-1", True),
    ("worker-1", "worker-2", False),
    ("github:100:x", "github:100:y", False),
])
def test_only_the_epoch_is_ignored(left, right, same):
    assert same_principal(left, right) is same
    assert same_principal(right, left) is same

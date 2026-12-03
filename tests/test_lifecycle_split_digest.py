"""Check digest configuration placement in split lifecycle installs."""

import pytest

from lifecycle import core
from test_lifecycle_split_install import split_install  # noqa: F401


@pytest.mark.parametrize("placement", ["private", "public", "both"])
def test_split_install_loads_digest_path(split_install, placement):  # noqa: F811
    private_path, public_path, settings = split_install
    public_digest = str(public_path.with_name("legacy-digest.json"))
    private_digest = str(private_path.with_name("private-digest.json"))
    if placement in {"public", "both"}:
        policy = core.read(public_path)
        policy["digest_config"] = public_digest
        core.save(public_path, policy)
    if placement in {"private", "both"}:
        settings["digest_config"] = private_digest
        core.save(private_path, settings)

    loaded = core.load_config(private_path)

    assert loaded["digest_config"] == (public_digest if placement == "public" else private_digest)

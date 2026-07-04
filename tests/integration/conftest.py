# Copyright 2026 Ubuntu
# See LICENSE file for licensing details.
#
# The integration tests use the Jubilant library. See https://documentation.ubuntu.com/jubilant/
# To learn more about testing, see https://documentation.ubuntu.com/ops/latest/explanation/testing/

import logging
import os
import pathlib
import sys
import time

import jubilant
import pytest

logger = logging.getLogger(__name__)


@pytest.fixture(scope="module")
def juju(request: pytest.FixtureRequest):
    """Create a temporary Juju model for running tests."""
    with jubilant.temp_model() as juju:
        yield juju

        if request.session.testsfailed:
            logger.info("Collecting Juju logs...")
            time.sleep(0.5)  # Wait for Juju to process logs.
            log = juju.debug_log(limit=1000)
            print(log, end="", file=sys.stderr)


@pytest.fixture(scope="session")
def charm():
    """Return the path of the charm under test.

    The charm is built for multiple bases; CHARM_BASE (default
    ubuntu@24.04) picks which artefact to test. CHARM_PATH overrides
    the selection entirely.
    """
    if "CHARM_PATH" in os.environ:
        charm_path = pathlib.Path(os.environ["CHARM_PATH"])
        if not charm_path.exists():
            raise FileNotFoundError(f"Charm does not exist: {charm_path}")
        return charm_path
    charm_paths = list(pathlib.Path(".").glob("*.charm"))
    if not charm_paths:
        raise FileNotFoundError("No .charm file in current directory (run charmcraft pack)")
    if len(charm_paths) == 1:
        return charm_paths[0]
    base = os.environ.get("CHARM_BASE", "ubuntu@24.04")
    # charmcraft names artefacts after the platform, e.g.
    # exim_ubuntu@24.04-amd64.charm (older versions used ubuntu-24.04).
    tokens = (base, base.replace("@", "-"))
    matches = [p for p in charm_paths if any(t in p.name for t in tokens)]
    if len(matches) != 1:
        path_list = ", ".join(str(path) for path in charm_paths)
        raise ValueError(
            f"Cannot pick a charm for {base} from: {path_list}; set CHARM_PATH or CHARM_BASE"
        )
    return matches[0]

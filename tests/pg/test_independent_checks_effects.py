"""PostgreSQL: effect reads never return a contract that their published schema cannot carry."""
import uuid

import jsonschema
import pytest

from sprintctl import effect_basis, effect_intent_export, pg, releases
from sprintctl.application import ApplicationRejection
from sprintctl.effect_verification_export import RESULT_SCHEMA_V3, RESULT_SCHEMA_V4
from tests.pg._shared import PG_MARKS, _PG_URL, dict_row, psycopg
from tests.pg.test_effect_intent import ACCEPTOR, PROPOSER, _app, _items, _propose, _run

pytestmark = PG_MARKS
READS = {
    "work.effect.export-proposal-v2": effect_intent_export.RESULT_SCHEMA,
    "work.effect.export-proposal-v3": RESULT_SCHEMA_V3,
    "work.effect.export-proposal-v4": RESULT_SCHEMA_V4,
    "work.effect.basis-v1": effect_basis.RESULT_SCHEMA,
    "work.effect.basis-v2": effect_basis.RESULT_SCHEMA_V2,
}


@pytest.mark.parametrize("operation", READS)
@pytest.mark.parametrize("profile", releases.SUPPORTED_VERIFICATION_PROFILES)
def test_an_effect_read_matches_its_schema_or_refuses_the_profile(store, monkeypatch, operation, profile):
    monkeypatch.setattr(store, "connection_factory", lambda: psycopg.connect(_PG_URL, row_factory=dict_row))
    item = _items(store)[0]
    pg.reserve(store, item, actor="operator", session_id=uuid.uuid4().hex, role="execution",
               acceptance_contract={"verification_profile": profile})
    intent = _propose(store, item, _run(store, PROPOSER))

    def read():
        return _app(store).invoke(operation, {
            "intent_id": intent["intent_id"], "intent_revision": intent["revision"]}, ACCEPTOR)

    if profile == releases.INDEPENDENT_PROFILE:
        with pytest.raises(ApplicationRejection) as refused:
            read()
        assert refused.value.code == (
            "effect-basis-invalid" if "basis" in operation else "proposal-export-unsupported-contract")
    else:
        result = read()
        jsonschema.validate(result, READS[operation])
        assert result["release"]["acceptance_contract"]["verification_profile"] == profile

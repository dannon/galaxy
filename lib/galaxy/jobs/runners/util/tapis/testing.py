"""Stand-ins for running the Pulsar-over-Tapis runner with no Tapis tenant (``token_source: fake``)."""

from typing import Any

from galaxy.jobs.runners.util.tapis.tokens import UserTapisToken

FAKE_ACCESS_TOKEN = "local-fake-tapis-token"
FAKE_TAPIS_USERNAME = "galaxy-local"


class FakeTokenSource:
    """The same token for every Galaxy user; only ``LocalTapisClient`` will accept it."""

    def get_user_token(self, user: Any) -> UserTapisToken:
        return UserTapisToken(access_token=FAKE_ACCESS_TOKEN, tapis_username=FAKE_TAPIS_USERNAME)

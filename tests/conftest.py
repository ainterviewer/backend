"""Test-suite settings bootstrap.

``app.settings`` instantiates ``AppSecrets`` at import time, so importing any
module under ``app`` requires the secrets to be present. Likewise the
assistance agent builds its provider (OpenRouter by default) at import, so
anything importing the full router (``app.api.main``) needs that provider's API
key, though no test calls it. Developers get them
from a gitignored ``.env``; CI and fresh clones have none, which turns every
test module into a collection error. Seed throwaway values here -- pytest
imports this file before any test module, so it lands before the first import
of ``app``. ``setdefault`` keeps a real environment authoritative.

The database is the exception. ``app.dependencies`` builds the app's engine at
import from ``DATABASE__DB_PATH``, which defaults to the gitignored
``storage/``: a test that reaches it (a ``with TestClient(app)`` running the
lifespan, say) wrote to the developer's database locally and failed in CI,
which has no ``storage/``. Point it at a fresh directory instead, and assign it
rather than ``setdefault`` it -- no test should ever reach a real database.
Media storage (``STORAGE__BASE_PATH``, default ``storage/``) likewise: a test
that uploads a file wrote it into the developer's ``storage/``. Monkeypatching
``settings.storage.project_storage.base_path`` does not help, since every
access builds a new ``ProjectStorage``; patch ``settings.storage.base_path``.

The model lists are assigned too: which models a project may publish with is
read from the gitignored ``config.toml``, whose absence (CI) would make every
model test only and refuse every publish. Pinned here, the default model may be
distributed and ``TEST_ONLY_MODEL`` may not. Speech is not pinned: an
``APP_SERVICE__`` variable loses to a ``[services]`` table in ``config.toml``,
so a test that needs it patches ``app.distribution.speech_is_test_only``.
"""

import json
import os
import tempfile

import pytest

TEST_ONLY_MODEL = "openrouter:a-test-only-model"

os.environ.setdefault("APP_SECRET__JWT_SECRET_KEY", "test-jwt-secret")
os.environ.setdefault("APP_SECRET__SESSION_SECRET_KEY", "test-session-secret")
os.environ.setdefault("OPENAI_API_KEY", "test-openai-key")
os.environ.setdefault("OPENROUTER_API_KEY", "test-openrouter-key")
os.environ["DATABASE__DB_PATH"] = tempfile.mkdtemp(prefix="ainterviewer-test-")
os.environ["STORAGE__BASE_PATH"] = tempfile.mkdtemp(prefix="ainterviewer-test-storage-")
os.environ["LLM__DEFAULT_MODEL"] = "openrouter:openai/gpt-oss-120b"
os.environ["LLM__MODELS"] = json.dumps(
    ["openrouter:openai/gpt-oss-120b", "openai/gpt-oss-120b"]
)
os.environ["LLM__TEST_ONLY_MODELS"] = json.dumps([TEST_ONLY_MODEL])
os.environ["LLM__DEMO_MODELS"] = json.dumps(["openrouter:openai/gpt-oss-120b"])
os.environ["LLM__DEFAULT_DEMO_MODEL"] = "openrouter:openai/gpt-oss-120b"


def pytest_collection_finish(session):
    """Freeze what collection imported, as the app's lifespan freezes what
    startup made: most tests build their app without running the lifespan, and
    a content room closing collects garbage (`app/collab/rooms.py`), which
    otherwise walks every object the run has made so far, about a second
    apiece."""
    import gc

    gc.collect()
    gc.freeze()


@pytest.fixture(autouse=True)
def cheap_password_hashes(monkeypatch):
    """bcrypt's default cost (12 rounds) takes about 0.2s per hash, which every
    test that creates a user with a password pays, several times over. The
    minimum cost of 4 makes the same kind of hash, which `checkpw` verifies
    just the same, in about a millisecond."""
    import bcrypt

    gensalt = bcrypt.gensalt
    monkeypatch.setattr(
        bcrypt, "gensalt", lambda rounds=4, prefix=b"2b": gensalt(rounds, prefix)
    )


@pytest.fixture(autouse=True)
def no_inference_warm_up(monkeypatch):
    """Starting an interview on the self-hosted model asks the EC2 proxy to
    boot an instance (`app/services/inference_warmup.py`). In a test that is
    a background task nobody awaits, against a proxy that is not there -- or
    worse, a developer's, which would start a real one. Patched rather than
    set through `APP_SERVICE__`, which loses to a `[services]` table in a
    developer's config.toml. A test of the warm-up turns it back on."""
    from app.settings import app_settings

    monkeypatch.setattr(app_settings.services.inference, "warm_up", False)


@pytest.fixture(autouse=True)
def no_webhook_dispatcher(monkeypatch):
    """A test whose `TestClient` runs the lifespan would start the webhook
    dispatcher, a loop polling the database behind the test's back. Patched
    for the reason `no_inference_warm_up` is. Dispatcher tests drive a
    `WebhookDispatcher` of their own."""
    from app.settings import app_settings

    monkeypatch.setattr(app_settings.services.webhooks, "enabled", False)

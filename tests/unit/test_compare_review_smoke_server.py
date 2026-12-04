"""The smoke server turns authentication off, so it must be hard to start."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "compare_review_smoke_server.py"
LOCAL = {
    "DATABASE_URL": "postgresql+asyncpg://u:p@127.0.0.1:5432/db",
    "REDIS_URL": "redis://localhost:6379/0",
}


@pytest.fixture(scope="module")
def smoke() -> ModuleType:
    spec = importlib.util.spec_from_file_location("compare_review_smoke_server", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _refusal(smoke: ModuleType, environ: dict[str, str], **overrides: object) -> str | None:
    arguments: dict[str, object] = {
        "app_env": "development",
        "service_urls": LOCAL,
        "in_container": False,
    }
    arguments.update(overrides)
    return smoke.refusal(environ, **arguments)  # type: ignore[no-any-return]


def test_importing_the_script_exposes_no_application(smoke: ModuleType) -> None:
    # `uvicorn scripts.compare_review_smoke_server:app --host 0.0.0.0` must fail.
    assert not hasattr(smoke, "app")
    assert smoke.BIND_HOST == "127.0.0.1"
    assert "host" not in SCRIPT.read_text().split("def main", 1)[1].split("uvicorn.run", 1)[0]


def test_starts_only_with_the_explicit_opt_in(smoke: ModuleType) -> None:
    assert _refusal(smoke, {"ONTOKIT_SMOKE_AUTH_BYPASS": "1"}) is None
    assert "ONTOKIT_SMOKE_AUTH_BYPASS" in (_refusal(smoke, {}) or "")
    assert _refusal(smoke, {"ONTOKIT_SMOKE_AUTH_BYPASS": "true"}) is not None


@pytest.mark.parametrize(
    ("environ", "overrides"),
    [
        ({"APP_ENV": "production"}, {}),
        ({"APP_ENV": "staging"}, {}),
        ({}, {"app_env": "production"}),
        ({"RAILWAY_ENVIRONMENT": "production"}, {}),
        ({"KUBERNETES_SERVICE_HOST": "10.0.0.1"}, {}),
        ({"PROD_ENVIRONMENT_READY": "parallel-uat-v1"}, {}),
        ({}, {"in_container": True}),
        ({}, {"service_urls": {**LOCAL, "DATABASE_URL": "postgresql://u:p@db.internal/db"}}),
        ({}, {"service_urls": {**LOCAL, "REDIS_URL": "redis://10.1.2.3:6379/0"}}),
    ],
)
def test_refuses_every_deployment_like_setting(
    smoke: ModuleType, environ: dict[str, str], overrides: dict[str, object]
) -> None:
    assert _refusal(smoke, {"ONTOKIT_SMOKE_AUTH_BYPASS": "1", **environ}, **overrides) is not None


def test_main_refuses_without_touching_the_application(
    smoke: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ontokit.core import auth
    from ontokit.main import app

    monkeypatch.delenv("ONTOKIT_SMOKE_AUTH_BYPASS", raising=False)
    assert smoke.main(["smoke"]) == 2
    assert "Refusing to start" in capsys.readouterr().err
    assert auth.get_current_user not in app.dependency_overrides


def test_smoke_scripts_stay_out_of_images_and_distributions() -> None:
    ignored = (ROOT / ".dockerignore").read_text().splitlines()
    assert "scripts/compare_review_smoke_server.py" in ignored
    assert "scripts/seed_compare_review_smoke.py" in ignored
    for dockerfile in ("Dockerfile", "Dockerfile.prod"):
        text = (ROOT / dockerfile).read_text()
        assert "smoke" not in text
        # Scripts enter an image one named file at a time, never as a directory.
        assert "COPY scripts/ " not in text and "scripts/ ./" not in text
    build = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["build"]
    assert build["targets"]["wheel"]["packages"] == ["ontokit"]
    assert "scripts/*smoke*" in build["targets"]["sdist"]["exclude"]


def test_auth_overrides_receive_the_request(
    smoke: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Postponed annotations once left `Request` unresolved, so every call answered 422."""
    import sys
    from types import SimpleNamespace

    from fastapi.dependencies.utils import get_dependant

    from ontokit.core import auth
    from ontokit.main import app

    captured: dict[str, object] = {}
    monkeypatch.setenv(smoke.OPT_IN, "1")

    def no_op(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace(run=no_op))
    monkeypatch.setattr(smoke, "refusal", no_op)
    monkeypatch.setattr(app, "dependency_overrides", captured)

    assert smoke.main(["smoke"]) == 0

    for dependency in (auth.get_current_user, auth.get_current_user_optional):
        dependant = get_dependant(path="/probe", call=captured[dependency])  # type: ignore[arg-type]
        assert dependant.request_param_name == "request"
        assert not dependant.query_params

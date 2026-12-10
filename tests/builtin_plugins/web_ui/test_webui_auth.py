from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from jose import jwt
from nonebug import App
import pytest
from pytest_mock import MockerFixture
from starlette.websockets import WebSocketDisconnect

USERNAME = "admin"
SECRET = "webui-test-secret"
WS_PATHS = [
    "/zhenxun/socket/logs",
    "/zhenxun/socket/system_status",
    "/zhenxun/socket/chat",
]


def make_token(
    sub: str = USERNAME,
    secret: str = SECRET,
    expires: timedelta = timedelta(minutes=5),
) -> str:
    return jwt.encode(
        {"sub": sub, "exp": datetime.now(timezone.utc) + expires},
        secret,
        algorithm="HS256",
    )


@pytest.fixture(autouse=True)
def _load_webui(mocker: MockerFixture):
    """web_ui/config.py 在导入时给全局 app 加 CORS 中间件，
    测试环境中 app 已启动会导致插件加载失败，这里跳过该步骤后再导入"""
    import nonebot

    mocker.patch.object(nonebot.get_app(), "add_middleware")
    import zhenxun.builtin_plugins.web_ui  # noqa: F401


@pytest.fixture
def webui_config(mocker: MockerFixture) -> dict[tuple[str, str], Any]:
    from zhenxun.configs.config import Config

    values: dict[tuple[str, str], Any] = {
        ("web-ui", "username"): USERNAME,
        ("web-ui", "password"): "password",
        ("web-ui", "secret"): SECRET,
    }
    original = Config.get_config

    def fake_get_config(module: str, key: str, default: Any = None, **kwargs):
        if (module, key) in values:
            return values[(module, key)]
        return original(module, key, default, **kwargs)

    mocker.patch.object(Config, "get_config", side_effect=fake_get_config)
    return values


@pytest.fixture
def client(webui_config: dict) -> Iterator[TestClient]:
    from zhenxun.builtin_plugins.web_ui import BaseApiRouter, WsApiRouter

    fastapi_app = FastAPI()
    fastapi_app.include_router(BaseApiRouter)
    fastapi_app.include_router(WsApiRouter)
    with TestClient(fastapi_app) as test_client:
        yield test_client


def _subprotocols(case: str) -> list[str] | None:
    return {
        "missing": None,
        "marker_only": ["zhenxun-webui"],
        "forged": ["zhenxun-webui", make_token(secret="attacker-secret")],
        "expired": ["zhenxun-webui", make_token(expires=timedelta(minutes=-1))],
        "unknown_user": ["zhenxun-webui", make_token(sub="someone-else")],
        "garbage": ["zhenxun-webui", "not-a-jwt"],
    }[case]


@pytest.mark.parametrize("path", WS_PATHS)
@pytest.mark.parametrize(
    "case",
    ["missing", "marker_only", "forged", "expired", "unknown_user", "garbage"],
)
def test_ws_rejects_invalid_token(client: TestClient, path: str, case: str):
    with (
        pytest.raises(WebSocketDisconnect) as exc_info,
        client.websocket_connect(path, subprotocols=_subprotocols(case)),
    ):
        pass
    assert exc_info.value.code == 1008


def test_ws_rejects_when_password_not_set(client: TestClient, webui_config: dict):
    webui_config[("web-ui", "password")] = None
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(
            "/zhenxun/socket/logs", subprotocols=["zhenxun-webui", make_token()]
        ),
    ):
        pass


@pytest.mark.parametrize("path", WS_PATHS)
def test_ws_accepts_valid_token(client: TestClient, path: str):
    with client.websocket_connect(
        path, subprotocols=["zhenxun-webui", make_token()]
    ) as websocket:
        assert websocket.accepted_subprotocol == "zhenxun-webui"
        if path.endswith("/system_status"):
            assert "cpu" in websocket.receive_json()


def test_ws_accepts_token_as_only_subprotocol(client: TestClient):
    token = make_token()
    with client.websocket_connect(
        "/zhenxun/socket/system_status", subprotocols=[token]
    ) as websocket:
        assert websocket.accepted_subprotocol == token
        assert "cpu" in websocket.receive_json()


def test_rest_authentication_behaviour_unchanged(webui_config: dict):
    from zhenxun.builtin_plugins.web_ui.utils import authentication

    api = FastAPI()

    @api.get("/protected", dependencies=[authentication()])
    def _protected():
        return "ok"

    with TestClient(api) as test_client:
        assert test_client.get("/protected").status_code == 401
        forged = make_token(secret="attacker-secret")
        resp = test_client.get(
            "/protected", headers={"Authorization": f"Bearer {forged}"}
        )
        assert resp.status_code == 400
        resp = test_client.get(
            "/protected", headers={"Authorization": f"Bearer {make_token()}"}
        )
        assert resp.status_code == 200


def test_test_db_rejected_once_configured(
    client: TestClient, mocker: MockerFixture, webui_config: dict
):
    from zhenxun.configs.config import BotConfig

    mocked = mocker.patch(
        "zhenxun.builtin_plugins.web_ui.api.configure.test_db_connection"
    )
    url = "/zhenxun/api/configure/test_db"
    params = {"db_url": "sqlite://:memory:"}

    # 已设置前端密码
    mocker.patch.object(BotConfig, "db_url", "")
    assert client.get(url, params=params).json()["suc"] is False
    # 已设置 DB_URL
    webui_config[("web-ui", "password")] = None
    mocker.patch.object(BotConfig, "db_url", "sqlite:data/zhenxun.db")
    assert client.get(url, params=params).json()["suc"] is False
    mocked.assert_not_called()


def test_test_db_allowed_before_configured(
    client: TestClient, mocker: MockerFixture, webui_config: dict, tmp_path: Path
):
    from zhenxun.configs.config import BotConfig

    webui_config[("web-ui", "password")] = None
    mocker.patch.object(BotConfig, "db_url", "")
    resp = client.get(
        "/zhenxun/api/configure/test_db",
        params={"db_url": f"sqlite://{tmp_path / 'setup.db'}"},
    )
    assert resp.json()["suc"] is True


async def test_test_db_does_not_touch_global_orm(app: App, tmp_path: Path):
    from tortoise import Tortoise, connections

    from zhenxun.builtin_plugins.web_ui.api.configure import data_source

    db_config_before = dict(connections.db_config)
    apps_before = set(Tortoise.apps)
    conn_before = Tortoise.get_connection("default")

    assert await data_source.test_db_connection(f"sqlite://{tmp_path / 'other.db'}")
    assert isinstance(await data_source.test_db_connection("invalid://nowhere"), str)

    assert dict(connections.db_config) == db_config_before
    assert set(Tortoise.apps) == apps_before
    assert Tortoise.get_connection("default") is conn_before
    await conn_before.execute_query("SELECT 1")

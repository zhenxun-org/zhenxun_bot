import contextlib
import importlib

from tortoise.backends.base.client import BaseDBAsyncClient
from tortoise.backends.base.config_generator import expand_db_url


async def test_db_connection(db_url: str) -> bool | str:
    """使用独立的临时连接测试数据库

    不调用 Tortoise.init，避免覆盖或关闭机器人正在使用的全局数据库连接。
    """
    client: BaseDBAsyncClient | None = None
    try:
        db_info = expand_db_url(db_url)
        engine = importlib.import_module(db_info["engine"])
        test_client: BaseDBAsyncClient = engine.client_class(
            connection_name="webui_test_db", **db_info["credentials"]
        )
        client = test_client
        await test_client.create_connection(with_db=True)
        await test_client.execute_query("SELECT 1")
        return True
    except Exception as e:
        return str(e)
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()

import sqlite3
from contextlib import closing

from src.frame.base.base_login_node import BaseLoginTaskNode
from src.frame.base.base_task_node import BasePYNode
from src.frame.dao import migrations


def test_runtime_address_is_used_only_when_blank(monkeypatch):
    def init(self, driver, manager, config, task, node, user, logger):
        self.node_config = node

    monkeypatch.setattr(BasePYNode, "__init__", init)

    class Login(BaseLoginTaskNode):
        default_login_url = "https://example.org/runtime"

        async def do_login(self):
            raise AssertionError("no network login in this test")

    def address(params):
        return Login(None, None, {}, {}, {"node_params": params}, (), None).login_url

    assert address({}) == Login.default_login_url
    assert address({"login_url": "  "}) == Login.default_login_url
    assert address({"login_url": "https://example.org/node"}) == "https://example.org/node"
    Login.default_login_url = None
    assert address({}) is None


def test_v11_upgrade_preserves_business_parameters():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE tb_node (id INTEGER PRIMARY KEY, node_params TEXT)")
        conn.execute("CREATE TABLE tb_schema_version (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO tb_schema_version VALUES (11)")
        original = '{"interval":0,"auto_commit":false}'
        conn.execute("INSERT INTO tb_node VALUES (1, ?)", (original,))
        migrations.migrate(conn, "", None)
        assert conn.execute("SELECT node_params,node_fields FROM tb_node").fetchone() == (original, "[]")
        assert conn.execute("SELECT MAX(version) FROM tb_schema_version").fetchone()[0] >= 12

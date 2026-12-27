"""Isolated inventory, batch selection and CRM version status."""
from src.frame.services.crm_agent import DeviceProfile, ConnectionWorker


def test_inventory_delta_and_state(tmp_path):
    class Stub:
        calls = []

        def post(self, path, payload):
            self.calls.append(payload)
            return dict(token="current") if payload["final"] else dict(upload="session")

    worker = ConnectionWorker(DeviceProfile(tmp_path/"device.bin"), None, "test")
    client = Stub()
    caps = [dict(key=str(i),revision="1",delivery=str(i)) for i in range(505)]
    worker.sync_templates(client, caps+[dict(key="local", revision="1")])
    assert all(c["key"] != "local" for call in client.calls for c in call["changes"])
    assert len(client.calls)==6 and client.calls[-1]["final"]
    worker.sync_templates(client, caps)
    assert len(client.calls)==6
    worker.sync_templates(client, caps[1:])
    assert client.calls[-1]["changes"]==[dict(key="0",revision="1",remove=True)]
    worker.update_catalog(dict(catalog_token="current",stamp="a",registered=[
        dict(caps[1],display_name="正式",version_no=2,enabled=False)]))
    assert worker.previous_catalog["1","1"]["status"] == "已停用"
    assert worker.previous_catalog["2","1"]["status"] == "待登记"
    assert not worker.update_catalog(dict(catalog_token="stale"))
    assert worker.sent is None

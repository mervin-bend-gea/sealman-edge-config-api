"""Module configuration templates: library, versioning, device apply and the revision history."""
import uuid

import pytest

from routers.module_config import service
from tests.integration.test_abac_authorization import AbacFixtures

DEVICE = "mct-dev-1"
MODULE = "seal-demo-module"
NET_DISCOVER = "seal-app-net-discover"
NET_DISCOVER_CONFIG = {
    "scheduledCron": "0 * * * *",
    "scanDefinition": {"networkDefinition": "10.0.0.0", "subnetMask": 24, "ports": [502]},
    "endpointNames": {},
}

TEMPLATE = {
    "name": "net-discover-basic",
    "description": "Basic discovery",
    "body": {"interval": "${interval}", "site": "${device.site}", "ranges": ["${range}"], "debug": "${debug}"},
    "variables": [
        {"name": "range", "type": "string"},
        {"name": "interval", "type": "integer"},
        {"name": "debug", "type": "boolean", "required": False},
    ],
    "comment": "first",
}


@pytest.fixture
def hub(monkeypatch):
    """In-memory IoT Hub module twins + blob storage behind the service."""
    state = {"blobs": {}, "desired": {}}

    async def upload_and_patch(device, module, content):
        config_id = uuid.uuid4().hex
        state["blobs"][(device, module, config_id)] = content
        state["desired"][(device, module)] = {"configId": config_id, "configBlobUrl": f"blob://{config_id}", "_blob": config_id}
        return config_id

    async def desired(device, module):
        return state["desired"].get((device, module), {})

    async def read_blob(device, module, name, missing_ok=False):
        return state["blobs"].get((device, module, name))

    monkeypatch.setattr(service, "_upload_and_patch", upload_and_patch)
    monkeypatch.setattr(service, "get_module_twin_desired", desired)
    monkeypatch.setattr(service, "read_module_config_blob", read_blob)
    monkeypatch.setattr(service, "blob_name_from_desired", lambda device, module, d: d["_blob"])
    return state


@pytest.fixture
async def device(db_session):
    await AbacFixtures(db_session).setup(devices={DEVICE: {"site": "Aachen"}})
    return DEVICE


async def _namespace(client, name="demo", modules=(MODULE,), scope_ids=()):
    response = await client.post("/module-config-namespaces", json={
        "name": name, "module_names": list(modules), "scope_ids": [str(i) for i in scope_ids]})
    assert response.status_code == 201, response.text
    return response.json()


async def _create(client, module_names=(MODULE,), namespace=None, **overrides):
    """Creates a template in the namespace for `module_names` (created on demand, one per module list)."""
    if namespace is None:
        name = "ns " + "".join(c if c.isalnum() else "-" for c in ",".join(module_names))
        existing = [n for n in (await client.get("/module-config-namespaces")).json() if n["name"] == name]
        namespace = existing[0] if existing else await _namespace(client, name, module_names)
    response = await client.post("/module-config-templates", json={**TEMPLATE, "namespace_id": namespace["id"], **overrides})
    assert response.status_code == 201, response.text
    return response.json()


class TestTemplateLibrary:
    async def test_create_edit_versions_and_filter_by_module(self, client, db_session):
        created = await _create(client)
        assert created["latest_version"] == 1 and created["created_by"]

        edited = {**TEMPLATE, "body": {**TEMPLATE["body"], "extra": 1}, "comment": "second"}
        response = await client.post(f"/module-config-templates/{created['id']}/versions", json=edited)
        assert response.status_code == 201, response.text
        assert response.json()["version"] == 2 and response.json()["tag"] == "v2"
        assert response.json()["references"] == {"variables": ["debug", "interval", "range"], "device": ["site"]}

        versions = (await client.get(f"/module-config-templates/{created['id']}/versions")).json()
        assert [v["version"] for v in versions] == [2, 1] and [v["tag"] for v in versions] == ["v2", "v1"]
        v1 = (await client.get(f"/module-config-templates/{created['id']}/versions/1")).json()
        assert "extra" not in v1["body"]
        latest = (await client.get(f"/module-config-templates/{created['id']}/versions/latest")).json()
        assert latest["body"]["extra"] == 1 and latest["tag"] == "v2"
        assert (await client.get(f"/module-config-templates/{created['id']}")).json()["latest_tag"] == "v2"

    async def test_versions_carry_a_user_defined_tag_that_is_unique_per_template(self, client, db_session):
        created = await _create(client, tag="1.0 stable")
        assert created["latest_tag"] == "1.0 stable"
        url = f"/module-config-templates/{created['id']}/versions"
        tagged = await client.post(url, json={**TEMPLATE, "tag": "customer-A"})
        assert tagged.status_code == 201 and tagged.json()["tag"] == "customer-A" and tagged.json()["version"] == 2
        for taken in ("customer-A", "1.0 stable"):
            assert (await client.post(url, json={**TEMPLATE, "tag": taken})).status_code == 409
        for bad in ("", " lead", "x" * 65, "a/b"):
            assert (await client.post(url, json={**TEMPLATE, "tag": bad})).status_code == 400, bad
        # the number is the internal order, so an untagged save collides with a tag that looks like its default
        assert (await client.post(url, json={**TEMPLATE, "tag": "v4"})).status_code == 201
        assert (await client.post(url, json=TEMPLATE)).status_code == 409
        assert (await client.get(f"{url}/latest")).json()["tag"] == "v4"
        other = await _create(client, name="other")
        assert other["latest_tag"] == "v1"

        names = lambda r: [t["name"] for t in r.json()]
        assert "net-discover-basic" in names(await client.get(f"/module-config-templates?module={MODULE}"))
        assert "net-discover-basic" not in names(await client.get("/module-config-templates?module=seal-opcua"))

    async def test_invalid_template_and_duplicate_name_are_rejected(self, client, db_session):
        namespace = await _namespace(client)
        response = await client.post("/module-config-templates", json={**TEMPLATE, "namespace_id": namespace["id"], "body": {"a": "${nope}"}})
        assert response.status_code == 422
        assert response.json()["findings"][0]["code"] == "unknown-variable"
        await _create(client)
        assert (await client.post("/module-config-templates", json={**TEMPLATE, "namespace_id": namespace["id"]})).status_code == 409

    async def test_duplicate_archive_and_restore(self, client, db_session):
        source = await _create(client)
        response = await client.post(f"/module-config-templates/{source['id']}/duplicate", json={"name": "copy"})
        assert response.status_code == 201, response.text
        copy = response.json()
        assert copy["derived_from_template_id"] == source["id"] and copy["derived_from_version"] == 1
        assert copy["latest_version"] == 1

        assert (await client.delete(f"/module-config-templates/{copy['id']}")).json()["archived"] is True
        listed = [t["name"] for t in (await client.get("/module-config-templates")).json()]
        assert "copy" not in listed
        response = await client.post(f"/module-config-templates/{copy['id']}/versions", json=TEMPLATE)
        assert response.status_code == 409
        restored = await client.patch(f"/module-config-templates/{copy['id']}", json={"archived": False})
        assert restored.json()["archived"] is False

    async def test_lint_and_preview(self, client, db_session):
        lint = (await client.post("/module-config-templates/lint", json={"body": {"a": "${x}"}, "variables": []})).json()
        assert lint["ok"] is False
        preview = (await client.post("/module-config-templates/preview", json={
            **TEMPLATE, "values": {"range": "10.0.0.0/24", "interval": 60}, "device": {"site": "Demo"}})).json()
        assert preview["ok"] is True
        assert preview["config"] == {"interval": 60, "site": "Demo", "ranges": ["10.0.0.0/24"]}


class TestDeviceModuleConfig:
    async def test_render_apply_history_and_reapply(self, client, db_session, hub, device):
        template = await _create(client)

        render = (await client.post(f"/{device}/modules/{MODULE}/config/render",
                                    json={"template_id": template["id"], "values": {}})).json()
        assert render["ok"] is False
        assert render["findings"][0]["path"] == "/values/range"

        response = await client.post(f"/{device}/modules/{MODULE}/config/apply", json={
            "template_id": template["id"], "values": {"range": "10.0.0.0/24", "interval": 60, "debug": "true"}, "comment": "go"})
        assert response.status_code == 200, response.text
        applied = response.json()
        content = {"interval": 60, "site": "Aachen", "ranges": ["10.0.0.0/24"], "debug": True}
        assert hub["blobs"][(device, MODULE, applied["configId"])] == content
        assert applied["revision"]["source"] == "template" and applied["revision"]["template_version"] == 1
        assert applied["revision"]["template_version_tag"] == "v1"

        raw = await client.post(f"/{device}/twin/config/{MODULE}", json={"interval": 5})
        assert raw.status_code == 200, raw.text

        history = (await client.get(f"/{device}/modules/{MODULE}/config/revisions")).json()
        assert [r["source"] for r in history["revisions"]] == ["raw", "template"]
        assert history["revisions"][0]["current"] is True
        assert history["revisions"][1]["template_version_tag"] == "v1" and "template_version_tag" not in history["revisions"][0]
        assert history["revisions"][0]["parent_revision_id"] == history["revisions"][1]["id"]
        assert history["revisions"][1]["template_name"] == "net-discover-basic"

        template_revision = history["revisions"][1]["id"]
        detail = (await client.get(f"/{device}/modules/{MODULE}/config/revisions/{template_revision}")).json()
        assert detail["content"] == content and detail["values"]["range"] == "10.0.0.0/24"

        response = await client.post(f"/{device}/modules/{MODULE}/config/revisions/{template_revision}/reapply", json={})
        assert response.status_code == 200, response.text
        reapplied = response.json()["revision"]
        assert reapplied["source"] == "reapply" and reapplied["reapplied_from_id"] == template_revision
        assert hub["blobs"][(device, MODULE, reapplied["config_id"])] == content

    async def test_template_must_match_module(self, client, db_session, hub, device):
        template = await _create(client)
        response = await client.post(f"/{device}/modules/seal-opcua-client/config/apply",
                                     json={"template_id": template["id"], "values": {"range": "x"}})
        assert response.status_code == 422

    async def test_external_write_is_recorded_once(self, client, db_session, hub, device):
        hub["desired"][(device, MODULE)] = {"configId": "legacy1", "configBlobUrl": "blob://current", "_blob": "current"}
        hub["blobs"][(device, MODULE, "current")] = {"old": True}
        for _ in range(2):
            history = (await client.get(f"/{device}/modules/{MODULE}/config/revisions")).json()
        assert [(r["source"], r["blob_name"], r["current"]) for r in history["revisions"]] == [("external", "current", True)]
        response = await client.post(
            f"/{device}/modules/{MODULE}/config/revisions/{history['revisions'][0]['id']}/reapply", json={})
        assert response.status_code == 409

    async def test_typed_legacy_endpoint_is_recorded(self, client, db_session, hub, device):
        response = await client.post(f"/{device}/twin/config/{NET_DISCOVER}", json=NET_DISCOVER_CONFIG)
        assert response.status_code == 200, response.text
        history = (await client.get(f"/{device}/modules/{NET_DISCOVER}/config/revisions")).json()["revisions"]
        assert [r["source"] for r in history] == ["legacy-api"]
        assert history[0]["actor"]

    async def test_deployed_opcua_module_name_is_schema_checked_too(self, client, db_session, hub, device):
        bad = await _create(client, name="opcua-bad", module_names=["seal-opcua-client"], body={"clients": "${x}"},
                            variables=[{"name": "x"}])
        render = (await client.post(f"/{device}/modules/seal-opcua-client/config/render",
                                    json={"template_id": bad["id"], "values": {"x": "not-an-object"}})).json()
        assert render["ok"] is False
        assert any(f["code"] == "schema" for f in render["findings"])

    async def test_known_module_schema_is_enforced_on_apply(self, client, db_session, hub, device):
        bad = await _create(client, name="nd-bad", module_names=[NET_DISCOVER], body={"scheduledCron": "${cron}"},
                            variables=[{"name": "cron"}])
        render = (await client.post(f"/{device}/modules/{NET_DISCOVER}/config/render",
                                    json={"template_id": bad["id"], "values": {"cron": "0 * * * *"}})).json()
        assert render["ok"] is False
        assert {f["path"] for f in render["findings"] if f["code"] == "schema"} >= {"/scanDefinition", "/endpointNames"}
        response = await client.post(f"/{device}/modules/{NET_DISCOVER}/config/apply",
                                     json={"template_id": bad["id"], "values": {"cron": "0 * * * *"}})
        assert response.status_code == 422 and not hub["blobs"]

        good = await _create(client, name="nd-good", module_names=[NET_DISCOVER],
                             body={**NET_DISCOVER_CONFIG, "scheduledCron": "${cron}"}, variables=[{"name": "cron"}])
        response = await client.post(f"/{device}/modules/{NET_DISCOVER}/config/apply",
                                     json={"template_id": good["id"], "values": {"cron": "30 2 * * *"}})
        assert response.status_code == 200, response.text

    async def test_extension_twin_write_records_through_own_session(self, monkeypatch, hub):
        recorded = {}

        async def fake_record(repo, fields):
            recorded.update(fields, repo=repo)
            return None

        monkeypatch.setattr(service, "_record", fake_record)
        from extensions.upstreams import iotedge
        result = await iotedge._twin_write(DEVICE, MODULE, {"a": 1}, source="extension:demo", actor="bob")
        assert result["configId"] == recorded["config_id"]
        assert recorded["source"] == "extension:demo" and recorded["actor"] == "bob" and recorded["repo"] is None


class TestExampleDevices:
    async def test_namespace_scopes_limit_the_example_devices_and_the_preview_uses_their_metadata(self, client, db_session):
        world = await AbacFixtures(db_session).setup(
            scopes={"aachen": {"attr": {"city": "Aachen"}, "access_rule": "ALL"}},
            devices={"ex-aachen": {"city": "Aachen", "description": "Test bench"}, "ex-duesseldorf": {"city": "Duesseldorf"}},
        )
        scoped = await _namespace(client, "Aachen only", [MODULE], [world.scopes["aachen"]])
        everyone = await _namespace(client, "Everyone", [MODULE])
        ids = lambda r: [d["device_id"] for d in r.json()]
        url = lambda ns: f"/module-config-namespaces/{ns['id']}/example-devices"

        assert ids(await client.get(url(scoped))) == ["ex-aachen"]
        assert ids(await client.get(url(everyone))) == ["ex-aachen", "ex-duesseldorf"]
        assert ids(await client.get(url(everyone) + "?q=bench")) == ["ex-aachen"]
        assert ids(await client.get(url(everyone) + "?q=duessel")) == ["ex-duesseldorf"]
        assert (await client.get(url(scoped))).json()[0]["device_data"]["description"] == "Test bench"
        assert (await client.get("/module-config-namespaces/999999/example-devices")).status_code == 404

        body = {"body": {"city": "${device.city}"}, "variables": [], "namespace_id": scoped["id"]}
        preview = await client.post("/module-config-templates/preview", json={**body, "device_id": "ex-aachen"})
        assert preview.status_code == 200 and preview.json()["config"] == {"city": "Aachen"}
        denied = await client.post("/module-config-templates/preview", json={**body, "device_id": "ex-duesseldorf"})
        assert denied.status_code == 403 and "Aachen only" in denied.json()["message"]
        assert (await client.post("/module-config-templates/preview", json={**body, "device_id": "nope"})).status_code == 404
        assert (await client.post("/module-config-templates/preview", json={
            "body": body["body"], "variables": [], "device_id": "ex-aachen"})).status_code == 422
        sample = await client.post("/module-config-templates/preview", json={**body, "device": {"city": "Sample"}})
        assert sample.json()["config"] == {"city": "Sample"}


class TestTechnicianPermissions:
    @pytest.fixture
    def fake_jwt_user(self):
        return {"oid": "tech-oid", "sub": "tech-oid", "preferred_username": "tech@test.com", "name": "Tech", "roles": []}

    async def test_example_devices_are_limited_to_the_users_scopes_too(self, client, db_session):
        await AbacFixtures(db_session).setup(
            users={"tech": "tech-oid"},
            scopes={"aachen": {"attr": {"city": "Aachen"}, "access_rule": "ALL"}},
            roles={"tech": ["device.read", "module_config.template.read"]},
            teams={"t": {"scope": "aachen", "roles": ["tech"], "users": ["tech"]}},
            devices={"ex-aachen": {"city": "Aachen"}, "ex-duesseldorf": {"city": "Duesseldorf"}},
        )
        from db.sqlalchemy.module_config import SQLAlchemyModuleConfigRepository
        namespace = await SQLAlchemyModuleConfigRepository(db_session).create_namespace(
            name="open", description=None, module_names=[MODULE], scope_ids=[], created_by="admin")
        listed = await client.get(f"/module-config-namespaces/{namespace['id']}/example-devices")
        assert [d["device_id"] for d in listed.json()] == ["ex-aachen"]
        body = {"body": {"city": "${device.city}"}, "variables": [], "namespace_id": namespace["id"]}
        assert (await client.post("/module-config-templates/preview", json={**body, "device_id": "ex-aachen"})).status_code == 200
        assert (await client.post("/module-config-templates/preview", json={**body, "device_id": "ex-duesseldorf"})).status_code == 404

    async def test_technician_applies_templates_but_cannot_write_raw(self, client, db_session, hub):
        await AbacFixtures(db_session).setup(
            users={"tech": "tech-oid"},
            roles={"tech": ["device.read", "device.module_config.apply", "module_config.template.read"]},
            teams={"t": {"scope": None, "roles": ["tech"], "users": ["tech"]}},
            devices={DEVICE: {"site": "Aachen"}},
        )
        from db.sqlalchemy.module_config import SQLAlchemyModuleConfigRepository
        repo = SQLAlchemyModuleConfigRepository(db_session)
        namespace = await repo.create_namespace(name="all", description=None, module_names=[MODULE], scope_ids=[], created_by="admin")
        template = await repo.create_template(
            name="t", description=None, namespace_id=namespace["id"], body={"a": "${a}"}, variables=[{"name": "a"}],
            comment=None, created_by="admin")

        assert (await client.post("/module-config-templates", json={**TEMPLATE, "namespace_id": namespace["id"]})).status_code == 403
        assert (await client.post("/module-config-namespaces", json={"name": "x", "module_names": ["m"]})).status_code == 403
        assert (await client.post(f"/{DEVICE}/twin/config/{MODULE}", json={"a": 1})).status_code == 403

        response = await client.post(f"/{DEVICE}/modules/{MODULE}/config/apply",
                                     json={"template_id": template["id"], "values": {"a": "x"}})
        assert response.status_code == 200, response.text
        assert response.json()["revision"]["actor"]

        hub["desired"][(DEVICE, MODULE)] = {"configId": "ext1", "configBlobUrl": "blob://ext1", "_blob": "ext1"}
        hub["blobs"][(DEVICE, MODULE, "ext1")] = {"raw": True}
        history = (await client.get(f"/{DEVICE}/modules/{MODULE}/config/revisions")).json()["revisions"]
        by_source = {r["source"]: r["id"] for r in history}
        assert (await client.post(
            f"/{DEVICE}/modules/{MODULE}/config/revisions/{by_source['external']}/reapply", json={})).status_code == 403
        assert (await client.post(
            f"/{DEVICE}/modules/{MODULE}/config/revisions/{by_source['template']}/reapply", json={})).status_code == 200


class TestNamespaces:
    async def test_crud_and_validation(self, client, db_session):
        world = await AbacFixtures(db_session).setup(scopes={"aachen": {"attr": {"city": "Aachen"}, "access_rule": "ALL"}})
        created = await _namespace(client, "Business Unit XYZ - OPC UA", ["seal-opcua-client"], [world.scopes["aachen"]])
        assert created["module_names"] == ["seal-opcua-client"] and created["template_count"] == 0
        assert [s["name"] for s in created["scopes"]] == [(await client.get("/auth/scopes")).json()[0]["name"]]

        duplicate = await client.post("/module-config-namespaces", json={"name": created["name"], "module_names": ["m"]})
        assert duplicate.status_code == 409
        unknown = await client.post("/module-config-namespaces", json={
            "name": "x", "module_names": ["m"], "scope_ids": [str(uuid.uuid4())]})
        assert unknown.status_code == 422

        for bad in ("seal-*", "seal-?", "*", "[a]lpha", "!seal", "-seal", "has space", ""):
            rejected = await client.post("/module-config-namespaces", json={"name": "w", "module_names": [bad]})
            assert rejected.status_code == 400, bad
        assert (await client.patch(f"/module-config-namespaces/{created['id']}", json={"module_names": ["seal-*"]})).status_code == 400

        updated = await client.patch(f"/module-config-namespaces/{created['id']}", json={
            "module_names": ["seal-opcua-client", "seal-mqtt"], "scope_ids": []})
        assert updated.json()["module_names"] == ["seal-opcua-client", "seal-mqtt"] and updated.json()["scopes"] == []
        assert (await client.get(f"/module-config-namespaces/{created['id']}")).json()["name"] == created["name"]
        assert (await client.get("/module-config-namespaces/999999")).status_code == 404

        template = await _create(client, namespace=created)
        assert template["namespace_id"] == created["id"] and template["namespace_name"] == created["name"]
        assert template["module_names"] == ["seal-opcua-client", "seal-mqtt"]
        assert (await client.get("/module-config-namespaces")).json()[0]["template_count"] == 1
        assert (await client.delete(f"/module-config-namespaces/{created['id']}")).status_code == 409

        other = await _namespace(client, "Other", ["seal-mqtt"])
        moved = await client.patch(f"/module-config-templates/{template['id']}", json={"namespace_id": other["id"]})
        assert moved.json()["namespace_name"] == "Other" and moved.json()["module_names"] == ["seal-mqtt"]
        assert (await client.patch(f"/module-config-templates/{template['id']}", json={"namespace_id": 999999})).status_code == 404
        assert (await client.delete(f"/module-config-namespaces/{created['id']}")).status_code == 204
        assert (await client.delete(f"/module-config-namespaces/{created['id']}")).status_code == 404

    async def test_templates_can_only_be_created_in_an_existing_namespace(self, client, db_session):
        response = await client.post("/module-config-templates", json={**TEMPLATE, "namespace_id": 999999})
        assert response.status_code == 404

    async def test_list_filters_by_namespace_modules_and_namespace(self, client, db_session):
        mqtt = await _namespace(client, "MQTT", ["seal-mqtt"])
        demo = await _namespace(client, "Demo", ["seal-demo-x"])
        await _create(client, namespace=mqtt, name="a")
        await _create(client, namespace=demo, name="b")
        names = lambda r: [t["name"] for t in r.json()]
        assert names(await client.get("/module-config-templates?module=seal-mqtt")) == ["a"]
        assert names(await client.get("/module-config-templates?module=seal-demo-x")) == ["b"]
        assert names(await client.get("/module-config-templates?module=seal-demo-xy")) == []
        assert names(await client.get(f"/module-config-templates?namespace_id={demo['id']}")) == ["b"]
        assert names(await client.get("/module-config-namespaces?module=seal-mqtt")) == ["MQTT"]
        assert names(await client.get("/module-config-namespaces")) == ["Demo", "MQTT"]

    async def test_duplicate_into_another_namespace(self, client, db_session):
        source = await _create(client)
        other = await _namespace(client, "Elsewhere", ["seal-demo-x"])
        copy = (await client.post(f"/module-config-templates/{source['id']}/duplicate",
                                  json={"name": "copy", "namespace_id": other["id"]})).json()
        assert copy["namespace_name"] == "Elsewhere" and copy["derived_from_template_id"] == source["id"]
        same = (await client.post(f"/module-config-templates/{source['id']}/duplicate", json={"name": "copy2"})).json()
        assert same["namespace_id"] == source["namespace_id"]

    async def test_scopes_decide_which_devices_may_use_a_namespace(self, client, db_session, hub):
        world = await AbacFixtures(db_session).setup(
            scopes={"aachen": {"attr": {"city": "Aachen"}, "access_rule": "ALL"}},
            devices={"ns-aachen": {"city": "Aachen", "site": "A"}, "ns-duesseldorf": {"city": "Duesseldorf", "site": "D"}},
        )
        scoped = await _namespace(client, "Aachen only", ["seal-demo-x"], [world.scopes["aachen"]])
        everyone = await _namespace(client, "Everyone", ["seal-demo-x"])
        private = await _create(client, namespace=scoped, name="private")
        shared = await _create(client, namespace=everyone, name="shared")

        async def available(device):
            response = await client.get(f"/{device}/modules/seal-demo-x/config/templates")
            assert response.status_code == 200, response.text
            return sorted(t["name"] for t in response.json())

        assert await available("ns-aachen") == ["private", "shared"]
        assert await available("ns-duesseldorf") == ["shared"]

        body = {"template_id": private["id"], "values": {"range": "10.0.0.0/24", "interval": 60}}
        denied = await client.post("/ns-duesseldorf/modules/seal-demo-x/config/render", json=body)
        assert denied.status_code == 403 and "Aachen only" in denied.json()["message"]
        assert (await client.post("/ns-duesseldorf/modules/seal-demo-x/config/apply", json=body)).status_code == 403
        assert not hub["blobs"]
        assert (await client.post("/ns-aachen/modules/seal-demo-x/config/render", json=body)).status_code == 200
        assert (await client.post("/ns-aachen/modules/seal-demo-x/config/apply", json=body)).status_code == 200
        shared_ok = await client.post("/ns-duesseldorf/modules/seal-demo-x/config/render",
                                      json={"template_id": shared["id"], "values": {"range": "x", "interval": 1}})
        assert shared_ok.status_code == 200

        # widening the scopes takes effect immediately
        await client.patch(f"/module-config-namespaces/{scoped['id']}", json={"scope_ids": []})
        assert await available("ns-duesseldorf") == ["private", "shared"]

    async def test_module_must_match_the_namespace(self, client, db_session, hub):
        await AbacFixtures(db_session).setup(devices={"ns-any": {"city": "x"}})
        template = await _create(client)
        response = await client.get("/ns-any/modules/seal-mqtt/config/templates")
        assert response.json() == []
        assert (await client.post("/ns-any/modules/seal-mqtt/config/render",
                                  json={"template_id": template["id"], "values": {}})).status_code == 422

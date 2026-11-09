import json
from pathlib import Path
from string import Template


def test_network_discovery_module_id_matches_platform_routes():
    template = Path(__file__).resolve().parents[2] / "bootstrap" / "seal-base-deployment.json"
    deployment = json.loads(Template(template.read_text()).substitute(
        deployment_name="test-base",
        target_condition="tags.deployment='base'",
        priority=99,
        container_registry_address="registry.example",
        container_registry_username="test-user",
        container_registry_password="test-password",
        edge_agent_image="registry.example/edge-agent:1.5",
        edge_hub_image="registry.example/edge-hub:1.5",
    ))
    modules = deployment["content"]["modulesContent"]["$edgeAgent"]["properties.desired"]["modules"]
    assert "seal-net-discover" not in modules
    discovery = modules["seal-app-net-discover"]
    assert discovery["settings"]["image"] == "registry.example/seal-app-net-discover:1.0.1"
    assert discovery["status"] == "running"

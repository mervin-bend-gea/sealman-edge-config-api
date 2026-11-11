"""
Module configuration templates (global library) and template-based configuration of device
modules with an audited revision history.
"""
from typing import Any, Dict, List, Optional, Type

from fastapi import Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from auth import validate_jwt
from authorization.abac_permission_check import ABACDeviceListFilter, ABACPermissionCheck, _matches_scope
from authorization.permission_types import Device, ModuleConfig
from db.repos.device import DeviceRepository
from db.repos.module_config import ModuleConfigRepository, UnknownScope
from db.repos.user import UserRepository
from db.session import get_repository
from db.sqlalchemy.module_config import module_matches
from helper import validate_iothub_id
from routers.base_api_router import BaseAPIRouter
from routers.module_config import service, templating
from routers.module_config.config_schemas.network_discover_config_v1 import NetworkDiscoverModuleConfigV1
from routers.module_config.config_schemas.seal_module_opcua_client_config_v1 import OpcuaClientModuleConfigV1
from routers.module_config.template_schemas import (
    ApplyRequest, ApplyResponse, ExampleDevice, LintRequest, LintResponse, NamespaceCreate, NamespaceOut, NamespaceUpdate,
    PreviewRequest, ReapplyRequest, RenderRequest, RenderResponse, RevisionDetail, RevisionList, TemplateCreate,
    TemplateDuplicate, TemplateOut, TemplateUpdate, TemplateVersionOut, TemplateVersionSummary, TemplateContent,
)

_repo = Depends(get_repository(ModuleConfigRepository))
_template_read = Depends(ABACPermissionCheck(ModuleConfig.TEMPLATE_READ, device_path=None))
_template_write = Depends(ABACPermissionCheck(ModuleConfig.TEMPLATE_WRITE, device_path=None))

module_config_namespaces = BaseAPIRouter(prefix="/module-config-namespaces", tags=["Module Configuration Templates"])
module_config_templates = BaseAPIRouter(prefix="/module-config-templates", tags=["Module Configuration Templates"])
module_config_devices = BaseAPIRouter(tags=["Module Configuration Templates"])


def _variables(model: Any) -> List[Dict[str, Any]]:
    return [v.model_dump(exclude_none=True) for v in model.variables]


def _findings_error(message: str, findings: List[Dict[str, str]]) -> JSONResponse:
    # The app-wide HTTPException handler stringifies `detail`; findings must stay structured for the UI.
    return JSONResponse(status_code=422, content={"message": message, "findings": findings})


def _version_out(version: Dict[str, Any]) -> Dict[str, Any]:
    return {**version, "references": templating.references(version["body"])}


# Modules with a typed legacy write endpoint: rendered configs must pass the same schema.
KNOWN_MODULE_SCHEMAS: Dict[str, Type[BaseModel]] = {
    "seal-app-net-discover": NetworkDiscoverModuleConfigV1,
    "seal-module-opcua-client": OpcuaClientModuleConfigV1,
    # the module name deployed on the edge devices
    "seal-opcua-client": OpcuaClientModuleConfigV1,
}


def _schema_findings(module: str, config: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
    schema = KNOWN_MODULE_SCHEMAS.get(module)
    if schema is None or config is None:
        return []
    try:
        schema.model_validate(config)
    except ValidationError as exc:
        return [
            templating.finding(templating.pointer(error["loc"]), "error", "schema", error["msg"])
            for error in exc.errors()
        ]
    return []


def available_for_device(template: Dict[str, Any], device_meta: Optional[Dict[str, Any]]) -> bool:
    """A namespace without scopes is available for every device, otherwise the device's metadata must
    match at least one of its scopes."""
    scopes = template["scopes"]
    return not scopes or any(
        _matches_scope(scope["attr"], scope["access_rule"], device_meta or {}) for scope in scopes
    )


async def _namespace_or_404(repo: ModuleConfigRepository, namespace_id: int) -> Dict[str, Any]:
    namespace = await repo.get_namespace(namespace_id)
    if namespace is None:
        raise HTTPException(status_code=404, detail="Namespace not found")
    return namespace


async def _template_or_404(repo: ModuleConfigRepository, template_id: int) -> Dict[str, Any]:
    template = await repo.get_template(template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="Template not found")
    return template


# ------------------------------------------------------------------ namespaces


@module_config_namespaces.get("", response_model=List[NamespaceOut])
async def list_namespaces(
    module: Optional[str] = Query(None, description="only namespaces that list this module name"),
    repo: ModuleConfigRepository = _repo,
    _=_template_read,
):
    namespaces = await repo.list_namespaces()
    return [n for n in namespaces if module is None or module_matches(module, n["module_names"])]


@module_config_namespaces.post("", response_model=NamespaceOut, status_code=201)
async def create_namespace(req: NamespaceCreate, repo: ModuleConfigRepository = _repo, auth=_template_write):
    try:
        created = await repo.create_namespace(
            name=req.name, description=req.description, module_names=req.module_names,
            scope_ids=req.scope_ids, created_by=auth["user_name"],
        )
    except UnknownScope as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if created is None:
        raise HTTPException(status_code=409, detail=f"A namespace named '{req.name}' already exists")
    return created


@module_config_namespaces.get("/{namespace_id}", response_model=NamespaceOut)
async def get_namespace(namespace_id: int, repo: ModuleConfigRepository = _repo, _=_template_read):
    return await _namespace_or_404(repo, namespace_id)


@module_config_namespaces.get("/{namespace_id}/example-devices", response_model=List[ExampleDevice])
async def list_example_devices(
    namespace_id: int,
    q: Optional[str] = Query(None, description="only devices whose id or metadata contains this text"),
    limit: int = Query(100, ge=1, le=500),
    repo: ModuleConfigRepository = _repo,
    device_repo: DeviceRepository = Depends(get_repository(DeviceRepository)),
    visible=Depends(ABACDeviceListFilter(Device.READ)),
    _=_template_read,
):
    """Devices to preview the namespace's templates with: those the caller may read that are also within the
    namespace's scopes (every device if it has none)."""
    namespace = await _namespace_or_404(repo, namespace_id)
    needle = (q or "").strip().lower()

    def matches(device: Dict[str, Any]) -> bool:
        if not needle:
            return True
        text = [device["device_id"], *(str(v) for v in device["device_data"].values() if not isinstance(v, (dict, list)))]
        return any(needle in t.lower() for t in text)

    devices = [
        d for d in await device_repo.get_all_devices_raw()
        if visible["filter_device"](d["device_data"]) and available_for_device(namespace, d["device_data"]) and matches(d)
    ]
    return sorted(devices, key=lambda d: d["device_id"])[:limit]


@module_config_namespaces.patch("/{namespace_id}", response_model=NamespaceOut)
async def update_namespace(namespace_id: int, req: NamespaceUpdate, repo: ModuleConfigRepository = _repo,
                           _=_template_write):
    """Changes the modules or scopes the namespace's templates apply to. Takes effect for the next render or apply."""
    try:
        updated = await repo.update_namespace(
            namespace_id, name=req.name, description=req.description, module_names=req.module_names,
            scope_ids=req.scope_ids,
        )
    except UnknownScope as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except ValueError:
        raise HTTPException(status_code=409, detail=f"A namespace named '{req.name}' already exists")
    if updated is None:
        raise HTTPException(status_code=404, detail="Namespace not found")
    return updated


@module_config_namespaces.delete("/{namespace_id}", status_code=204)
async def delete_namespace(namespace_id: int, repo: ModuleConfigRepository = _repo, _=_template_write):
    """Only an empty namespace can be deleted; move or archive its templates first."""
    outcome = await repo.delete_namespace(namespace_id)
    if outcome == "not_found":
        raise HTTPException(status_code=404, detail="Namespace not found")
    if outcome == "in_use":
        raise HTTPException(status_code=409, detail="The namespace still contains templates")


# ------------------------------------------------------------------ template library


@module_config_templates.get("", response_model=List[TemplateOut])
async def list_templates(
    module: Optional[str] = Query(None, description="only templates applicable to this module name"),
    namespace_id: Optional[int] = Query(None, description="only templates of this namespace"),
    include_archived: bool = False,
    repo: ModuleConfigRepository = _repo,
    _=_template_read,
):
    return await repo.list_templates(module=module, include_archived=include_archived, namespace_id=namespace_id)


@module_config_templates.post("/lint", response_model=LintResponse)
async def lint_template(req: LintRequest, _=_template_read):
    findings = templating.lint(req.body, _variables(req))
    return {"ok": not templating.has_errors(findings), "findings": findings, "references": templating.references(req.body)}


@module_config_templates.post("/preview", response_model=RenderResponse)
async def preview_template(
    req: PreviewRequest,
    repo: ModuleConfigRepository = _repo,
    device_repo: DeviceRepository = Depends(get_repository(DeviceRepository)),
    auth_context: dict = Depends(validate_jwt),
    user_repo: UserRepository = Depends(get_repository(UserRepository)),
    _=_template_read,
):
    """Renders an unsaved template with sample values and either sample device metadata (`device`) or the
    metadata of a real example device (`device_id`, which must be in the caller's scope and in the namespace's)."""
    device_meta = req.device
    if req.device_id is not None:
        if req.namespace_id is None:
            raise HTTPException(status_code=422, detail="namespace_id is required with device_id")
        namespace = await _namespace_or_404(repo, req.namespace_id)
        visible = await ABACDeviceListFilter(Device.READ)(auth_context, user_repo)
        validate_iothub_id(req.device_id)
        device_meta = await device_repo.get_device_meta_raw(req.device_id)
        if device_meta is None or not visible["filter_device"](device_meta):
            raise HTTPException(status_code=404, detail="Device not found")
        if not available_for_device(namespace, device_meta):
            raise HTTPException(
                status_code=403,
                detail=f"Namespace '{namespace['name']}' is not available for device '{req.device_id}' (outside its scopes)")
    config, findings = templating.render(req.body, _variables(req), req.values, device_meta)
    return {"ok": config is not None and not templating.has_errors(findings), "config": config, "findings": findings}


@module_config_templates.post("", response_model=TemplateOut, status_code=201)
async def create_template(req: TemplateCreate, repo: ModuleConfigRepository = _repo, auth=_template_write):
    findings = templating.lint(req.body, _variables(req))
    if templating.has_errors(findings):
        return _findings_error("The template has errors", findings)
    await _namespace_or_404(repo, req.namespace_id)
    created = await repo.create_template(
        name=req.name, description=req.description, namespace_id=req.namespace_id,
        body=req.body, variables=_variables(req), comment=req.comment,
        created_by=auth["user_name"], tag=req.tag,
    )
    if created is None:
        raise HTTPException(status_code=409, detail=f"A template named '{req.name}' already exists")
    return created


@module_config_templates.get("/{template_id}", response_model=TemplateOut)
async def get_template(template_id: int, repo: ModuleConfigRepository = _repo, _=_template_read):
    return await _template_or_404(repo, template_id)


@module_config_templates.patch("/{template_id}", response_model=TemplateOut, response_model_exclude_none=True)
async def update_template(template_id: int, req: TemplateUpdate, repo: ModuleConfigRepository = _repo,
                          _=_template_write):
    """Changes metadata (name, description, namespace) or archives/restores. Content changes
    create a new version instead."""
    if req.namespace_id is not None:
        await _namespace_or_404(repo, req.namespace_id)
    try:
        updated = await repo.update_template(
            template_id, name=req.name, description=req.description,
            namespace_id=req.namespace_id, archived=req.archived,
        )
    except ValueError:
        raise HTTPException(status_code=409, detail=f"A template named '{req.name}' already exists")
    if updated is None:
        raise HTTPException(status_code=404, detail="Template not found")
    return updated


@module_config_templates.delete("/{template_id}", response_model=TemplateOut)
async def archive_template(template_id: int, repo: ModuleConfigRepository = _repo, _=_template_write):
    """Archives the template. Versions and the revisions that used them are kept."""
    updated = await repo.update_template(template_id, archived=True)
    if updated is None:
        raise HTTPException(status_code=404, detail="Template not found")
    return updated


@module_config_templates.get("/{template_id}/versions", response_model=List[TemplateVersionSummary])
async def list_template_versions(template_id: int, repo: ModuleConfigRepository = _repo, _=_template_read):
    await _template_or_404(repo, template_id)
    return await repo.list_versions(template_id)


@module_config_templates.get("/{template_id}/versions/{version}", response_model=TemplateVersionOut)
async def get_template_version(template_id: int, version: str, repo: ModuleConfigRepository = _repo,
                               _=_template_read):
    """`version` is a number or `latest`."""
    if version != "latest" and not version.isdigit():
        raise HTTPException(status_code=400, detail="version must be a number or 'latest'")
    found = await repo.get_version(template_id, None if version == "latest" else int(version))
    if found is None:
        raise HTTPException(status_code=404, detail="Template version not found")
    return _version_out(found)


@module_config_templates.post("/{template_id}/versions", response_model=TemplateVersionOut, status_code=201)
async def add_template_version(template_id: int, req: TemplateContent, repo: ModuleConfigRepository = _repo,
                               auth=_template_write):
    """Saves an edit as the next immutable version."""
    template = await _template_or_404(repo, template_id)
    if template["archived"]:
        raise HTTPException(status_code=409, detail="The template is archived")
    findings = templating.lint(req.body, _variables(req))
    if templating.has_errors(findings):
        return _findings_error("The template has errors", findings)
    version = None
    try:
        version = await repo.add_version(
            template_id, body=req.body, variables=_variables(req), comment=req.comment, created_by=auth["user_name"],
            tag=req.tag,
        )
    except ValueError:
        raise HTTPException(status_code=409, detail=f"A version tagged '{req.tag}' already exists")
    return _version_out(version)


@module_config_templates.post("/{template_id}/duplicate", response_model=TemplateOut, status_code=201)
async def duplicate_template(template_id: int, req: TemplateDuplicate, repo: ModuleConfigRepository = _repo,
                             auth=_template_write):
    """"Save as": copies a version into a new template (version 1) that records where it came from."""
    source = await _template_or_404(repo, template_id)
    version = await repo.get_version(template_id, req.version)
    if version is None:
        raise HTTPException(status_code=404, detail="Template version not found")
    namespace_id = req.namespace_id if req.namespace_id is not None else source["namespace_id"]
    await _namespace_or_404(repo, namespace_id)
    created = await repo.create_template(
        name=req.name,
        description=req.description if req.description is not None else source["description"],
        namespace_id=namespace_id, body=version["body"], variables=version["variables"],
        comment=f"Duplicated from {source['name']}@{version['version']}", created_by=auth["user_name"],
        derived_from_template_id=template_id, derived_from_version=version["version"],
        tag=req.tag or version["tag"],
    )
    if created is None:
        raise HTTPException(status_code=409, detail=f"A template named '{req.name}' already exists")
    return created


# ------------------------------------------------------------------ device modules


async def _render_for_device(
    device: str, module: str, req: RenderRequest, repo: ModuleConfigRepository, device_repo: DeviceRepository,
):
    validate_iothub_id(device)
    validate_iothub_id(module)
    template = await _template_or_404(repo, req.template_id)
    if not module_matches(module, template["module_names"]):
        raise HTTPException(status_code=422, detail=f"Template '{template['name']}' does not apply to module '{module}'")
    device_meta = await device_repo.get_device_meta_raw(device)
    if not available_for_device(template, device_meta):
        raise HTTPException(
            status_code=403,
            detail=f"Namespace '{template['namespace_name']}' is not available for device '{device}' (outside its scopes)")
    version = await repo.get_version(req.template_id, req.version)
    if version is None:
        raise HTTPException(status_code=404, detail="Template version not found")
    config, findings = templating.render(version["body"], version["variables"], req.values, device_meta)
    if not templating.has_errors(findings):
        findings += _schema_findings(module, config)
    return template, version, config, findings


@module_config_devices.get("/{device}/modules/{module}/config/templates", response_model=List[TemplateOut])
async def list_templates_for_module(
    device: str, module: str,
    repo: ModuleConfigRepository = _repo,
    device_repo: DeviceRepository = Depends(get_repository(DeviceRepository)),
    _=Depends(ABACPermissionCheck(Device.READ)),
):
    """The templates that can be applied to this module on this device: their namespace lists the
    module and its scopes (if any) match the device."""
    validate_iothub_id(device)
    validate_iothub_id(module)
    device_meta = await device_repo.get_device_meta_raw(device)
    return [t for t in await repo.list_templates(module=module) if available_for_device(t, device_meta)]


@module_config_devices.post("/{device}/modules/{module}/config/render", response_model=RenderResponse)
async def render_module_config(
    device: str, module: str, req: RenderRequest,
    repo: ModuleConfigRepository = _repo,
    device_repo: DeviceRepository = Depends(get_repository(DeviceRepository)),
    _=Depends(ABACPermissionCheck(Device.READ)),
):
    """Dry run: renders the template for this device and returns the config and findings."""
    _, version, config, findings = await _render_for_device(device, module, req, repo, device_repo)
    return {
        "ok": config is not None and not templating.has_errors(findings),
        "template_id": req.template_id, "version": version["version"], "config": config, "findings": findings,
    }


@module_config_devices.post("/{device}/modules/{module}/config/apply", response_model=ApplyResponse)
async def apply_module_config(
    device: str, module: str, req: ApplyRequest,
    repo: ModuleConfigRepository = _repo,
    device_repo: DeviceRepository = Depends(get_repository(DeviceRepository)),
    auth=Depends(ABACPermissionCheck(Device.MODULE_CONFIG_APPLY)),
):
    """Renders the template for this device and, if there are no errors, writes it to the module."""
    template, version, config, findings = await _render_for_device(device, module, req, repo, device_repo)
    if template["archived"]:
        raise HTTPException(status_code=409, detail="The template is archived")
    if config is None or templating.has_errors(findings):
        return _findings_error("The configuration has errors", findings)
    result = await service.write_module_config(
        device, module, config, source="template", actor=auth["user_name"], repo=repo,
        template_id=template["id"], template_version=version["version"], values=req.values, comment=req.comment,
    )
    revision = result["revision"]
    if revision:
        revision = {**revision, "template_name": template["name"], "current": True, "template_version_tag": version["tag"]}
    return {"configId": result["configId"], "revision": revision, "findings": findings}


async def _with_template_names(repo: ModuleConfigRepository, revisions: List[Dict], current: Optional[str]):
    template_ids = {r["template_id"] for r in revisions if r["template_id"]}
    names = {t["id"]: t["name"] for t in await repo.list_templates(include_archived=True)} if template_ids else {}
    tags = {(tid, v["version"]): v["tag"] for tid in template_ids for v in await repo.list_versions(tid)}
    return [
        {
            **r, "template_name": names.get(r["template_id"]), "current": r["config_id"] == current,
            "template_version_tag": tags.get((r["template_id"], r["template_version"])),
        }
        for r in revisions
    ]


@module_config_devices.get("/{device}/modules/{module}/config/revisions", response_model=RevisionList)
async def list_module_config_revisions(
    device: str, module: str,
    limit: int = Query(100, ge=1, le=1000),
    repo: ModuleConfigRepository = _repo,
    _=Depends(ABACPermissionCheck(Device.READ)),
):
    """Revision history, newest first. A config written outside this service (old clients,
    direct IoT Hub writes) is recorded as an `external` revision on read."""
    validate_iothub_id(device)
    validate_iothub_id(module)
    current = await service.sync_external(device, module, repo)
    revisions = await repo.list_revisions(device, module, limit)
    return {"current_config_id": current, "revisions": await _with_template_names(repo, revisions, current)}


@module_config_devices.get("/{device}/modules/{module}/config/revisions/{revision_id}", response_model=RevisionDetail)
async def get_module_config_revision(
    device: str, module: str, revision_id: int,
    repo: ModuleConfigRepository = _repo,
    _=Depends(ABACPermissionCheck(Device.READ)),
):
    revision = await repo.get_revision(device, module, revision_id)
    if revision is None:
        raise HTTPException(status_code=404, detail="Revision not found")
    content = await service.read_revision_content(device, module, revision["blob_name"])
    [named] = await _with_template_names(repo, [revision], None)
    named.pop("current")
    return {**named, "content": content, "content_available": content is not None and revision["blob_name"] != "current"}


@module_config_devices.post("/{device}/modules/{module}/config/revisions/{revision_id}/reapply",
                            response_model=ApplyResponse)
async def reapply_module_config_revision(
    device: str, module: str, revision_id: int, req: ReapplyRequest,
    repo: ModuleConfigRepository = _repo,
    auth_context: dict = Depends(validate_jwt),
    user_repo: UserRepository = Depends(get_repository(UserRepository)),
    device_repo: DeviceRepository = Depends(get_repository(DeviceRepository)),
):
    """Rollback: writes the exact content of an earlier revision again as a new revision.
    A template revision needs `device.module_config.apply`, anything else the raw write action."""
    validate_iothub_id(device)
    validate_iothub_id(module)
    revision = await repo.get_revision(device, module, revision_id)
    permission = Device.MODULE_CONFIG_APPLY if revision and revision["template_id"] is not None else Device.MODULE_TWIN_CONFIG_WRITE
    auth = await ABACPermissionCheck(permission)._authorize(auth_context, user_repo, device_repo, device)
    if revision is None:
        raise HTTPException(status_code=404, detail="Revision not found")
    if revision["blob_name"] == "current":
        raise HTTPException(status_code=409, detail="This revision's content was stored in the mutable legacy blob and cannot be re-applied")
    content = await service.read_revision_content(device, module, revision["blob_name"])
    if content is None:
        raise HTTPException(status_code=410, detail="The revision's content is no longer available")
    result = await service.write_module_config(
        device, module, content, source="reapply", actor=auth["user_name"], repo=repo,
        template_id=revision["template_id"], template_version=revision["template_version"],
        values=revision["values"], comment=req.comment or f"Re-applied revision {revision_id}",
        reapplied_from_id=revision_id,
    )
    return {"configId": result["configId"], "revision": result["revision"] and {**result["revision"], "current": True}}

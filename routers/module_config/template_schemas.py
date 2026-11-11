from datetime import datetime
from typing import Annotated, Any, Dict, List, Literal, Optional, Union
from uuid import UUID

from pydantic import BaseModel, Field

TEMPLATE_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9 ._\-]{0,127}$"
MODULE_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$"
VERSION_TAG_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9 ._+\-]{0,63}$"

JsonScalar = Union[str, int, float, bool]
ModuleName = Annotated[str, Field(pattern=MODULE_NAME_PATTERN)]


class VariableDecl(BaseModel):
    name: str = Field(..., max_length=64)
    type: Literal["string", "text", "number", "integer", "boolean", "enum"] = "string"
    required: bool = True
    default: Optional[JsonScalar] = None
    options: Optional[List[JsonScalar]] = None
    label: Optional[str] = Field(None, max_length=128)
    description: Optional[str] = Field(None, max_length=1024)


class Finding(BaseModel):
    path: str
    level: Literal["error", "warning", "hint"]
    code: str
    message: str


class TemplateContent(BaseModel):
    body: Dict[str, Any]
    variables: List[VariableDecl] = []
    comment: Optional[str] = Field(None, max_length=1024)
    tag: Optional[str] = Field(None, pattern=VERSION_TAG_PATTERN, description="name of this version, unique per template; 'v<number>' if omitted")


class ScopeRef(BaseModel):
    id: UUID
    name: str


class NamespaceCreate(BaseModel):
    name: str = Field(..., pattern=TEMPLATE_NAME_PATTERN)
    description: Optional[str] = Field(None, max_length=2048)
    module_names: List[ModuleName] = Field(..., min_length=1, description="exact module names, e.g. 'seal-app-net-discover'")
    scope_ids: List[UUID] = Field([], description="devices matching one of these scopes may use the templates; none: every device")


class NamespaceUpdate(BaseModel):
    name: Optional[str] = Field(None, pattern=TEMPLATE_NAME_PATTERN)
    description: Optional[str] = Field(None, max_length=2048)
    module_names: Optional[List[ModuleName]] = Field(None, min_length=1)
    scope_ids: Optional[List[UUID]] = None


class NamespaceOut(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    module_names: List[str]
    scopes: List[ScopeRef]
    template_count: int
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class TemplateCreate(TemplateContent):
    name: str = Field(..., pattern=TEMPLATE_NAME_PATTERN)
    description: Optional[str] = Field(None, max_length=2048)
    namespace_id: int


class TemplateUpdate(BaseModel):
    name: Optional[str] = Field(None, pattern=TEMPLATE_NAME_PATTERN)
    description: Optional[str] = Field(None, max_length=2048)
    namespace_id: Optional[int] = None
    archived: Optional[bool] = None


class TemplateDuplicate(BaseModel):
    name: str = Field(..., pattern=TEMPLATE_NAME_PATTERN)
    version: Optional[int] = Field(None, ge=1, description="version to copy, latest if omitted")
    tag: Optional[str] = Field(None, pattern=VERSION_TAG_PATTERN, description="tag of the copy's first version, that of the copied version if omitted")
    description: Optional[str] = Field(None, max_length=2048)
    namespace_id: Optional[int] = Field(None, description="namespace of the copy, that of the source if omitted")


class TemplateOut(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    namespace_id: int
    namespace_name: str
    module_names: List[str]
    scopes: List[ScopeRef] = []
    derived_from_template_id: Optional[int] = None
    derived_from_version: Optional[int] = None
    archived: bool
    archived_at: Optional[datetime] = None
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    latest_version: Optional[int] = None
    latest_tag: Optional[str] = None


class TemplateVersionOut(BaseModel):
    template_id: int
    version: int
    tag: str
    body: Dict[str, Any]
    variables: List[VariableDecl]
    comment: Optional[str] = None
    created_by: Optional[str] = None
    created_at: datetime
    references: Dict[str, List[str]] = {}


class TemplateVersionSummary(BaseModel):
    template_id: int
    version: int
    tag: str
    comment: Optional[str] = None
    created_by: Optional[str] = None
    created_at: datetime


class LintRequest(BaseModel):
    body: Any
    variables: List[VariableDecl] = []


class PreviewRequest(LintRequest):
    values: Dict[str, Any] = {}
    device: Optional[Dict[str, Any]] = Field(None, description="sample device metadata for ${device.*}")
    device_id: Optional[str] = Field(
        None, description="render with the metadata of this real device instead of `device`; needs `namespace_id`")
    namespace_id: Optional[int] = Field(
        None, description="namespace the template belongs to: the device must be within its scopes")


class ExampleDevice(BaseModel):
    device_id: str
    device_data: Dict[str, Any]


class LintResponse(BaseModel):
    ok: bool
    findings: List[Finding]
    references: Dict[str, List[str]]


class RenderRequest(BaseModel):
    template_id: int
    version: Optional[int] = Field(None, ge=1, description="latest if omitted")
    values: Dict[str, Any] = {}


class ApplyRequest(RenderRequest):
    comment: Optional[str] = Field(None, max_length=1024)


class RenderResponse(BaseModel):
    ok: bool
    template_id: Optional[int] = None
    version: Optional[int] = None
    config: Optional[Dict[str, Any]] = None
    findings: List[Finding]


class RevisionOut(BaseModel):
    id: int
    device_id: str
    module_name: str
    config_id: str
    blob_name: str
    parent_revision_id: Optional[int] = None
    source: str
    template_id: Optional[int] = None
    template_name: Optional[str] = None
    template_version: Optional[int] = None
    template_version_tag: Optional[str] = None
    values: Optional[Dict[str, Any]] = None
    content_hash: Optional[str] = None
    actor: Optional[str] = None
    comment: Optional[str] = None
    reapplied_from_id: Optional[int] = None
    created_at: datetime
    current: bool = False


class RevisionDetail(RevisionOut):
    content: Optional[Any] = None
    content_available: bool = True


class RevisionList(BaseModel):
    current_config_id: Optional[str] = None
    revisions: List[RevisionOut]


class ReapplyRequest(BaseModel):
    comment: Optional[str] = Field(None, max_length=1024)


class ApplyResponse(BaseModel):
    configId: str
    revision: Optional[RevisionOut] = None
    findings: List[Finding] = []

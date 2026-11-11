from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.module_config import (
    ModuleConfigNamespace, ModuleConfigNamespaceScope, ModuleConfigRevision, ModuleConfigTemplate,
    ModuleConfigTemplateVersion,
)
from db.models.scope import Scope
from db.registry import register_repository
from db.repos.module_config import ModuleConfigRepository, UnknownScope


def module_matches(module: str, module_names: List[str]) -> bool:
    return module in (module_names or [])


def _scope_dict(scope: Scope) -> Dict[str, Any]:
    rule = scope.access_rule
    return {"id": scope.id, "name": scope.name, "attr": dict(scope.attr or {}),
            "access_rule": getattr(rule, "value", rule)}


def _namespace_dict(row: ModuleConfigNamespace, scopes: List[Dict[str, Any]], template_count: int) -> Dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "module_names": list(row.module_names or []),
        "scopes": sorted(scopes, key=lambda s: s["name"]),
        "template_count": template_count,
        "created_by": row.created_by,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _template_dict(row: ModuleConfigTemplate, namespace: Dict[str, Any], latest: Optional[Tuple[int, str]] = None) -> Dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "namespace_id": row.namespace_id,
        "namespace_name": namespace["name"],
        "module_names": namespace["module_names"],
        "scopes": namespace["scopes"],
        "derived_from_template_id": row.derived_from_template_id,
        "derived_from_version": row.derived_from_version,
        "archived": row.archived_at is not None,
        "archived_at": row.archived_at,
        "created_by": row.created_by,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "latest_version": latest[0] if latest else None,
        "latest_tag": latest[1] if latest else None,
    }


def _version_dict(row: ModuleConfigTemplateVersion) -> Dict[str, Any]:
    return {
        "template_id": row.template_id,
        "version": row.version,
        "tag": row.tag,
        "body": row.body,
        "variables": list(row.variables or []),
        "comment": row.comment,
        "created_by": row.created_by,
        "created_at": row.created_at,
    }


def _revision_dict(row: ModuleConfigRevision) -> Dict[str, Any]:
    return {c.name: getattr(row, c.name) for c in ModuleConfigRevision.__table__.columns}


@register_repository(ModuleConfigRepository)
class SQLAlchemyModuleConfigRepository(ModuleConfigRepository):
    def __init__(self, session: AsyncSession):
        self._session = session

    async def _latest_versions(self) -> Dict[int, Tuple[int, str]]:
        result = await self._session.execute(
            select(ModuleConfigTemplateVersion.template_id, ModuleConfigTemplateVersion.version, ModuleConfigTemplateVersion.tag)
            .order_by(ModuleConfigTemplateVersion.version)
        )
        return {template_id: (version, tag) for template_id, version, tag in result.all()}

    async def _namespace_map(self) -> Dict[int, Dict[str, Any]]:
        namespaces = (await self._session.execute(select(ModuleConfigNamespace))).scalars().all()
        links = (await self._session.execute(
            select(ModuleConfigNamespaceScope.namespace_id, Scope).join(Scope, Scope.id == ModuleConfigNamespaceScope.scope_id)
        )).all()
        scopes: Dict[int, List[Dict[str, Any]]] = {}
        for namespace_id, scope in links:
            scopes.setdefault(namespace_id, []).append(_scope_dict(scope))
        counts = dict((await self._session.execute(
            select(ModuleConfigTemplate.namespace_id, func.count()).group_by(ModuleConfigTemplate.namespace_id)
        )).all())
        return {n.id: _namespace_dict(n, scopes.get(n.id, []), counts.get(n.id, 0)) for n in namespaces}

    async def _check_scopes(self, scope_ids: List[UUID]) -> List[UUID]:
        unique = list(dict.fromkeys(scope_ids))
        if unique:
            found = set((await self._session.execute(select(Scope.id).where(Scope.id.in_(unique)))).scalars().all())
            missing = [str(i) for i in unique if i not in found]
            if missing:
                raise UnknownScope(f"Unknown scope: {', '.join(missing)}")
        return unique

    async def list_namespaces(self) -> List[Dict]:
        return sorted((await self._namespace_map()).values(), key=lambda n: n["name"].lower())

    async def get_namespace(self, namespace_id: int) -> Optional[Dict]:
        return (await self._namespace_map()).get(namespace_id)

    async def create_namespace(self, *, name, description, module_names, scope_ids, created_by) -> Optional[Dict]:
        unique = await self._check_scopes(scope_ids)
        namespace = ModuleConfigNamespace(name=name, description=description, module_names=module_names,
                                          created_by=created_by)
        try:
            self._session.add(namespace)
            await self._session.flush()
            self._session.add_all(ModuleConfigNamespaceScope(namespace_id=namespace.id, scope_id=s) for s in unique)
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            return None
        return await self.get_namespace(namespace.id)

    async def update_namespace(self, namespace_id, *, name=None, description=None, module_names=None, scope_ids=None):
        namespace = await self._session.get(ModuleConfigNamespace, namespace_id)
        if namespace is None:
            return None
        unique = await self._check_scopes(scope_ids) if scope_ids is not None else None
        if name is not None:
            namespace.name = name
        if description is not None:
            namespace.description = description
        if module_names is not None:
            namespace.module_names = module_names
        namespace.updated_at = datetime.now(timezone.utc)
        if unique is not None:
            await self._session.execute(
                delete(ModuleConfigNamespaceScope).where(ModuleConfigNamespaceScope.namespace_id == namespace_id))
            self._session.add_all(ModuleConfigNamespaceScope(namespace_id=namespace_id, scope_id=s) for s in unique)
        try:
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            raise ValueError("name taken")
        return await self.get_namespace(namespace_id)

    async def delete_namespace(self, namespace_id: int) -> str:
        namespace = await self._session.get(ModuleConfigNamespace, namespace_id)
        if namespace is None:
            return "not_found"
        in_use = await self._session.scalar(
            select(func.count()).select_from(ModuleConfigTemplate).where(ModuleConfigTemplate.namespace_id == namespace_id))
        if in_use:
            return "in_use"
        await self._session.delete(namespace)
        await self._session.commit()
        return "deleted"

    async def list_templates(self, module=None, include_archived=False, namespace_id=None) -> List[Dict]:
        query = select(ModuleConfigTemplate).order_by(ModuleConfigTemplate.name)
        if not include_archived:
            query = query.where(ModuleConfigTemplate.archived_at.is_(None))
        if namespace_id is not None:
            query = query.where(ModuleConfigTemplate.namespace_id == namespace_id)
        rows = (await self._session.execute(query)).scalars().all()
        latest = await self._latest_versions()
        namespaces = await self._namespace_map()
        return [
            _template_dict(row, namespaces[row.namespace_id], latest.get(row.id))
            for row in rows
            if module is None or module_matches(module, namespaces[row.namespace_id]["module_names"])
        ]

    async def get_template(self, template_id: int) -> Optional[Dict]:
        row = await self._session.get(ModuleConfigTemplate, template_id)
        if row is None:
            return None
        latest = (await self._latest_versions()).get(template_id)
        return _template_dict(row, (await self._namespace_map())[row.namespace_id], latest)

    async def create_template(
        self, *, name, description, namespace_id, body, variables, comment, created_by,
        derived_from_template_id=None, derived_from_version=None, tag=None,
    ) -> Optional[Dict]:
        template = ModuleConfigTemplate(
            name=name, description=description, namespace_id=namespace_id, created_by=created_by,
            derived_from_template_id=derived_from_template_id, derived_from_version=derived_from_version,
        )
        try:
            self._session.add(template)
            await self._session.flush()
            self._session.add(ModuleConfigTemplateVersion(
                template_id=template.id, version=1, tag=tag or "v1", body=body, variables=variables,
                comment=comment, created_by=created_by,
            ))
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            return None
        return await self.get_template(template.id)

    async def update_template(self, template_id, *, name=None, description=None, namespace_id=None, archived=None):
        row = await self._session.get(ModuleConfigTemplate, template_id)
        if row is None:
            return None
        if name is not None:
            row.name = name
        if description is not None:
            row.description = description
        if namespace_id is not None:
            row.namespace_id = namespace_id
        row.updated_at = datetime.now(timezone.utc)
        if archived is not None:
            row.archived_at = datetime.now(timezone.utc) if archived else None
        try:
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            raise ValueError("name taken")
        return await self.get_template(template_id)

    async def add_version(self, template_id, *, body, variables, comment, created_by, tag=None) -> Optional[Dict]:
        # Locks the template row so concurrent saves get consecutive versions.
        template = (await self._session.execute(
            select(ModuleConfigTemplate).where(ModuleConfigTemplate.id == template_id).with_for_update()
        )).scalar_one_or_none()
        if template is None:
            return None
        current = await self._session.scalar(
            select(func.max(ModuleConfigTemplateVersion.version))
            .where(ModuleConfigTemplateVersion.template_id == template_id)
        )
        number = (current or 0) + 1
        row = ModuleConfigTemplateVersion(
            template_id=template_id, version=number, tag=tag or f"v{number}", body=body, variables=variables,
            comment=comment, created_by=created_by,
        )
        self._session.add(row)
        template.updated_at = datetime.now(timezone.utc)
        try:
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            raise ValueError("tag taken")
        await self._session.refresh(row)
        return _version_dict(row)

    async def list_versions(self, template_id: int) -> List[Dict]:
        rows = (await self._session.execute(
            select(ModuleConfigTemplateVersion)
            .where(ModuleConfigTemplateVersion.template_id == template_id)
            .order_by(ModuleConfigTemplateVersion.version.desc())
        )).scalars().all()
        return [_version_dict(row) for row in rows]

    async def get_version(self, template_id: int, version: Optional[int] = None) -> Optional[Dict]:
        query = select(ModuleConfigTemplateVersion).where(ModuleConfigTemplateVersion.template_id == template_id)
        if version is None:
            query = query.order_by(ModuleConfigTemplateVersion.version.desc()).limit(1)
        else:
            query = query.where(ModuleConfigTemplateVersion.version == version)
        row = (await self._session.execute(query)).scalar_one_or_none()
        return _version_dict(row) if row else None

    async def add_revision(self, **fields: Any) -> Dict:
        parent = await self._session.scalar(
            select(func.max(ModuleConfigRevision.id)).where(
                ModuleConfigRevision.device_id == fields["device_id"],
                ModuleConfigRevision.module_name == fields["module_name"],
            )
        )
        row = ModuleConfigRevision(parent_revision_id=parent, **fields)
        self._session.add(row)
        try:
            await self._session.commit()
        except IntegrityError:
            # same configId recorded concurrently (e.g. two lazy external syncs)
            await self._session.rollback()
            existing = await self.get_revision_by_config_id(fields["device_id"], fields["module_name"], fields["config_id"])
            if existing is None:
                raise
            return existing
        await self._session.refresh(row)
        return _revision_dict(row)

    async def list_revisions(self, device_id: str, module_name: str, limit: int = 100) -> List[Dict]:
        rows = (await self._session.execute(
            select(ModuleConfigRevision)
            .where(ModuleConfigRevision.device_id == device_id, ModuleConfigRevision.module_name == module_name)
            .order_by(ModuleConfigRevision.id.desc())
            .limit(limit)
        )).scalars().all()
        return [_revision_dict(row) for row in rows]

    async def get_revision(self, device_id: str, module_name: str, revision_id: int) -> Optional[Dict]:
        row = (await self._session.execute(
            select(ModuleConfigRevision).where(
                ModuleConfigRevision.id == revision_id,
                ModuleConfigRevision.device_id == device_id,
                ModuleConfigRevision.module_name == module_name,
            )
        )).scalar_one_or_none()
        return _revision_dict(row) if row else None

    async def get_revision_by_config_id(self, device_id: str, module_name: str, config_id: str) -> Optional[Dict]:
        row = (await self._session.execute(
            select(ModuleConfigRevision).where(
                ModuleConfigRevision.device_id == device_id,
                ModuleConfigRevision.module_name == module_name,
                ModuleConfigRevision.config_id == config_id,
            )
        )).scalar_one_or_none()
        return _revision_dict(row) if row else None

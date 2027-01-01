import asyncio
from collections.abc import Coroutine
from typing import TypeVar

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from ...services.errors import ServiceError
from ...services.location_access import CredentialInput, LocationAccess
from ._helpers import (
    CredentialForm,
    ResourceName,
    fragment_response,
    get_services,
    service_error_to_fragment,
    trigger_run_status_changed,
)

router = APIRouter(prefix="/restore")

_T = TypeVar("_T")


def _restore_status_response(
    request: Request,
    template: str,
    context: dict[str, object],
    *,
    trigger_changed: bool,
) -> HTMLResponse:
    response = fragment_response(request, template, context)
    if trigger_changed:
        return trigger_run_status_changed(response)
    return response


async def _resolve_restore_access(
    request: Request,
    job_name: str,
    backup_name: str,
    location_id: str,
    entered: CredentialInput | None,
) -> tuple[str, str, LocationAccess | None]:
    """Resolve what a restore reads from and under which name it is recorded.

    When ``location_id`` is given, it is the sole source of truth: any
    client-supplied ``job_name``/``backup_name`` form fields are ignored and
    the location is resolved fresh, together with the submitted password field.
    Otherwise the plain form fields name a configured backup.
    """
    if not location_id:
        return job_name, backup_name, None
    access = await asyncio.to_thread(
        get_services(request).repository_browser_service.location_access, location_id, entered
    )
    return access.job, access.name, access


@router.post("/preview", response_class=HTMLResponse)
async def preview_restore(
    request: Request,
    job_name: str = Form(""),
    backup_name: str = Form(""),
    location_id: str = Form(""),
    snapshot_id: str = Form(...),
    restore_mode: str = Form("pattern"),
    snapshot_paths: str = Form(""),
    include_patterns: str = Form(""),
    exclude_patterns: str = Form(""),
    target: str = Form(""),
    overwrite: bool = Form(False),
    entered: CredentialForm = None,
) -> HTMLResponse:
    try:
        job_name, backup_name, access = await _resolve_restore_access(
            request, job_name, backup_name, location_id, entered
        )
        preview = await _await_request_bound_preview(
            request,
            get_services(request).restore_service.preview_restore(
                job_name,
                backup_name,
                snapshot_id,
                mode=restore_mode,
                snapshot_paths=_parse_lines(snapshot_paths),
                include_patterns=_parse_lines(include_patterns),
                exclude_patterns=_parse_lines(exclude_patterns),
                target=_optional_text(target),
                overwrite=overwrite,
                access=access,
            ),
        )
    except ServiceError as exc:
        return service_error_to_fragment(request, exc)

    return fragment_response(
        request,
        "fragments/restore_preview.html",
        {"preview": get_services(request).restore_service.preview_view(preview)},
    )


@router.post("/start", response_class=HTMLResponse)
async def start_restore(
    request: Request,
    job_name: str = Form(""),
    backup_name: str = Form(""),
    location_id: str = Form(""),
    snapshot_id: str = Form(...),
    restore_mode: str = Form("pattern"),
    snapshot_paths: str = Form(""),
    include_patterns: str = Form(""),
    exclude_patterns: str = Form(""),
    target: str = Form(""),
    overwrite: bool = Form(False),
    entered: CredentialForm = None,
) -> HTMLResponse:
    try:
        job_name, backup_name, access = await _resolve_restore_access(
            request, job_name, backup_name, location_id, entered
        )
        record = await get_services(request).restore_service.start_restore(
            job_name,
            backup_name,
            snapshot_id,
            mode=restore_mode,
            snapshot_paths=_parse_lines(snapshot_paths),
            include_patterns=_parse_lines(include_patterns),
            exclude_patterns=_parse_lines(exclude_patterns),
            target=_optional_text(target),
            overwrite=overwrite,
            access=access,
        )
    except ServiceError as exc:
        return service_error_to_fragment(request, exc)

    return _restore_status_response(
        request,
        "fragments/restore_start.html",
        {"restore": get_services(request).restore_service.restore_view(record)},
        trigger_changed=True,
    )


@router.get("/{run_id}/status", response_class=HTMLResponse)
async def restore_status_fragment(run_id: ResourceName, request: Request) -> HTMLResponse:
    try:
        view = await get_services(request).restore_service.get_restore_view(run_id)
    except ServiceError as exc:
        return service_error_to_fragment(request, exc)
    return _restore_status_response(
        request,
        "fragments/restore_status.html",
        {"restore": view},
        trigger_changed=False,
    )


@router.post("/{run_id}/cancel", response_class=HTMLResponse)
async def cancel_restore(run_id: ResourceName, request: Request) -> HTMLResponse:
    try:
        await get_services(request).restore_service.cancel_restore(run_id)
        view = await get_services(request).restore_service.get_restore_view(run_id)
    except ServiceError as exc:
        return service_error_to_fragment(request, exc)
    return _restore_status_response(
        request,
        "fragments/restore_status.html",
        {"restore": view},
        trigger_changed=True,
    )


async def _await_request_bound_preview(
    request: Request, preview: Coroutine[object, object, _T]
) -> _T:
    preview_task: asyncio.Task[_T] = asyncio.create_task(preview)
    disconnect_task = asyncio.create_task(_wait_for_disconnect(request))
    try:
        done, _pending = await asyncio.wait(
            {preview_task, disconnect_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if preview_task in done:
            return await preview_task
        preview_task.cancel()
        await asyncio.gather(preview_task, return_exceptions=True)
        raise asyncio.CancelledError
    finally:
        disconnect_task.cancel()
        if not preview_task.done():
            preview_task.cancel()
        await asyncio.gather(preview_task, disconnect_task, return_exceptions=True)


async def _wait_for_disconnect(request: Request) -> None:
    while not await request.is_disconnected():
        await asyncio.sleep(0.1)


def _parse_lines(raw_value: str) -> list[str] | None:
    values = [line.strip() for line in raw_value.splitlines() if line.strip()]
    return values or None


def _optional_text(value: str) -> str | None:
    stripped = value.strip()
    return stripped or None

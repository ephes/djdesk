from __future__ import annotations

import logging
import mimetypes
import posixpath
from contextlib import suppress
from typing import Any
from urllib.parse import urlencode, urlsplit

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponse,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.views import View
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import FormView, TemplateView

from . import assets, data_lab
from .forms import TaskRunForm, WorkspaceWizardForm
from .models import DocLink, TaskPreset, Workspace, WorkspaceTaskRun
from .services import workspace_data_lab_payload, workspace_snapshot, workspace_status_payload

logger = logging.getLogger(__name__)

MIMETYPE_OVERRIDES = {
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".svg": "image/svg+xml",
}


class DashboardView(TemplateView):
    """Convexity-inspired inspector canvas."""

    template_name = "inspector/dashboard.html"
    workspace_page_size = 50

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        selector = Workspace.objects.only("id", "name", "slug", "project_path").order_by(
            "name", "pk"
        )
        workspace = self._resolve_workspace(selector)
        search = self.request.GET.get("workspace_search", "").strip()[:120]
        if search:
            selector = selector.filter(
                Q(name__icontains=search) | Q(project_path__icontains=search)
            )
        page = Paginator(selector, self.workspace_page_size).get_page(
            self.request.GET.get("workspace_page")
        )

        def page_url(number):
            params = {"workspace_page": number}
            if workspace:
                params["workspace"] = workspace.slug
            if search:
                params["workspace_search"] = search
            return "?" + urlencode(params)

        scans, tasks = [], []
        if workspace:
            try:
                workspace, scans, tasks = workspace_snapshot(workspace)
            except Workspace.DoesNotExist:
                # Deleted after selection: render like an unknown ``?workspace=`` slug.
                workspace = None
        status_url = ""
        if workspace and workspace.slug:
            status_url = reverse("inspector:workspace-status", kwargs={"slug": workspace.slug})

        docs_source = self._docs_source()

        context.update(
            {
                "workspace": workspace,
                "workspaces": list(page.object_list),
                "workspace_page": page,
                "workspace_search": search,
                "workspace_next_url": page_url(page.next_page_number()) if page.has_next() else "",
                "workspace_previous_url": (
                    page_url(page.previous_page_number()) if page.has_previous() else ""
                ),
                "recent_scans": scans,
                "recent_task_runs": tasks,
                "docs_base_url": docs_source["base_url"],
                "doc_links": docs_source["links"],
                "docs_source": docs_source,
                "task_presets": TaskPreset.objects.all(),
                "status_meta": workspace.status_metadata if workspace and workspace.slug else {},
                "workspace_status_url": status_url,
                "inspector_response_bytes": settings.INSPECTOR_RESPONSE_BYTES,
                "task_form": TaskRunForm(
                    initial={"workspace": workspace.slug if workspace else None}
                ),
                "data_lab_notebook_limit": data_lab.EXPORT_RESULT_LIMIT,
                "data_lab_payload": (
                    workspace_data_lab_payload(workspace)
                    if workspace
                    else {
                        "templates": data_lab.template_summary(),
                        "notebooks": [],
                        "live_enabled": settings.INSPECTOR_DATA_LAB_LIVE,
                    }
                ),
            }
        )
        return context

    def _resolve_workspace(self, workspaces: Any) -> Workspace | None:
        slug = self.request.GET.get("workspace")
        if slug:
            return workspaces.filter(slug=slug).first()
        return workspaces.first()

    def _docs_source(self) -> dict[str, Any]:
        offline = assets.docs_bundle_available()
        offline_root = reverse("inspector:docs-offline-root")
        if offline:
            base_url = offline_root
            label = "Offline bundle"
        else:
            base_url = settings.INSPECTOR_DOCS_BASE_URL
            label = "Read the Docs"

        links = []
        for link in DocLink.objects.all():
            url = self._doc_url(link.url, offline)
            links.append(
                {
                    "title": link.title,
                    "description": link.description,
                    "url": url,
                    "icon": link.icon,
                    "pane_target": link.pane_target,
                    "external": not url.startswith(offline_root),
                }
            )
        return {"base_url": base_url, "links": links, "offline": offline, "label": label}

    def _doc_url(self, url: str, offline: bool) -> str:
        if not offline:
            return url
        parsed = urlsplit(url)
        base = settings.INSPECTOR_DOCS_BASE_URL.rstrip("/") + "/"
        base_parsed = urlsplit(base)
        base_path = base_parsed.path.rstrip("/") + "/"
        path = parsed.path or "/"
        if parsed.netloc != base_parsed.netloc:
            return url
        if not path.startswith(base_path):
            return url
        relative = path[len(base_path) :] or "index.html"
        normalized = posixpath.normpath(relative)
        if normalized.startswith(".."):
            return url
        if normalized == ".":
            normalized = "index.html"
        if normalized == "index.html":
            offline_url = reverse("inspector:docs-offline-root")
        else:
            offline_url = reverse(
                "inspector:docs-offline",
                kwargs={"resource": normalized},
            )
        if parsed.fragment:
            offline_url = f"{offline_url}#{parsed.fragment}"
        return offline_url


class WorkspaceWizardView(FormView):
    """Guides contributors through project import."""

    template_name = "inspector/wizard.html"
    form_class = WorkspaceWizardForm
    success_url = reverse_lazy("inspector:dashboard")

    def form_valid(self, form: WorkspaceWizardForm) -> HttpResponse:
        workspace = form.save()
        messages.success(
            self.request,
            f"Workspace '{workspace.name}' is ready. Schema scans are queued.",
        )
        return redirect(f"{self.success_url}?workspace={workspace.slug}")


class TaskRunCreateView(View):
    """Accepts POSTs from the assistant drawer and queues a django-tasks job."""

    def post(self, request: HttpRequest) -> JsonResponse:
        form = TaskRunForm(request.POST, initial={"requested_by": "inspector-ui"})
        if not form.is_valid():
            return JsonResponse({"errors": form.errors}, status=400)

        try:
            run = form.save()
        except forms.ValidationError as exc:
            errors = exc.message_dict or {"__all__": exc.messages}
            return JsonResponse({"errors": errors}, status=400)

        if request.headers.get("X-DJDesk-Task-Response") == "receipt":
            return JsonResponse({"task_run": {"id": run.pk}}, status=201)

        receipt = {
            "id": run.pk,
            "status": run.status,
            "progress": run.progress,
            "log": run.log,
        }
        try:
            payload = workspace_status_payload(run.workspace)
            payload["task_run"] = receipt
            return JsonResponse(payload, status=201)
        except Exception:
            with suppress(Exception):
                logger.exception("Task run %s created; status refresh failed", run.pk)
            return JsonResponse({"task_run": receipt}, status=201)


@require_GET
def workspace_status_api(request: HttpRequest, slug: str) -> JsonResponse:
    workspace = get_object_or_404(Workspace, slug=slug)
    try:
        payload = workspace_status_payload(workspace)
    except Workspace.DoesNotExist as exc:
        # Deleted between the lookup and the authoritative snapshot.
        raise Http404("Workspace not found.") from exc
    return JsonResponse(payload)


@require_GET
def task_run_detail_api(request: HttpRequest, pk: int) -> JsonResponse:
    run = get_object_or_404(WorkspaceTaskRun.objects.select_related("preset"), pk=pk)
    data = {
        "id": run.pk,
        "preset": run.preset.key,
        "label": run.preset.label,
        "status": run.status,
        "progress": run.progress,
        "log": run.log,
        "metadata": run.metadata,
    }
    return JsonResponse(data)


@require_POST
def data_lab_export_api(request: HttpRequest, slug: str) -> JsonResponse:
    workspace = get_object_or_404(Workspace, slug=slug)
    template_slug = request.POST.get("template")
    if not template_slug:
        return JsonResponse({"errors": {"template": ["Template is required."]}}, status=400)

    try:
        path = data_lab.export_notebook(workspace, template_slug)
    except ValueError as exc:
        return JsonResponse({"errors": {"template": [str(exc)]}}, status=400)
    except data_lab.NotebookDurabilityError as exc:
        with suppress(Exception):
            logger.exception(
                "Notebook export durability uncertain for workspace %s", workspace.slug
            )
        return JsonResponse({"errors": {"template": [str(exc)]}}, status=500)
    except OSError:
        # Fail-closed publication errors (directory swapped for a symlink, no hard-link
        # support, staging write failure) leave no partial export; report them as JSON.
        with suppress(Exception):
            logger.exception("Notebook export failed for workspace %s", workspace.slug)
        return JsonResponse(
            {
                "errors": {
                    "template": [
                        "The notebook could not be published to the export directory. "
                        "Check the export directory and the server log, then retry."
                    ]
                }
            },
            status=500,
        )

    receipt = {
        "selected_notebook": path.stem,
        "selected_notebook_url": reverse(
            "inspector:data-lab-notebook",
            kwargs={"slug": workspace.slug, "notebook_slug": path.stem},
        ),
    }
    try:
        payload = workspace_status_payload(workspace)
        payload["data_lab"].update(receipt)
        return JsonResponse(payload, status=201)
    except Exception:
        # Publication and directory sync already committed. Optional refresh/serialization
        # must not turn that outcome into an apparent export failure or encourage replay.
        with suppress(Exception):
            logger.exception(
                "Notebook published; status refresh failed for workspace %s", workspace.slug
            )
        return JsonResponse({"data_lab": receipt}, status=201)


class DataLabNotebookView(TemplateView):
    """Renders exported notebooks inside a lightweight frame for the drawer."""

    template_name = "inspector/data_lab_viewer.html"

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any):
        try:
            return super().get(request, *args, **kwargs)
        except data_lab.InvalidNotebookError as exc:
            if isinstance(exc, data_lab.NotebookSizeError):
                message = (
                    "This export exceeds the supported viewer size. Reduce cells, outputs or "
                    "text in your editor and reload. Your file has not been changed."
                )
            elif isinstance(exc, data_lab.UnsupportedNotebookCellError):
                message = (
                    "This export contains an unsupported cell type. The viewer supports Markdown, "
                    "code and raw cells. Repair the file in your editor and reload. "
                    "Your file has not been changed."
                )
            else:
                message = (
                    "This export is not valid notebook JSON. Repair the file in your "
                    "editor and reload. Your file has not been changed."
                )
            return self.render_to_response(
                {
                    "notebook_title": "Notebook needs repair",
                    "live_enabled": settings.INSPECTOR_DATA_LAB_LIVE,
                    "notebook_error": message,
                },
                status=422,
            )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        workspace = get_object_or_404(Workspace, slug=kwargs["slug"])
        notebook_slug = kwargs["notebook_slug"]
        try:
            notebook = data_lab.load_notebook(workspace, notebook_slug)
        except FileNotFoundError as exc:  # pragma: no cover - safety net
            raise Http404("Notebook not found.") from exc

        template = data_lab.export_template(notebook_slug)
        context.update(
            {
                "workspace": workspace,
                "notebook_slug": notebook_slug,
                "notebook_title": template.get("title", notebook_slug),
                "notebook_description": template.get("description", ""),
                "notebook_html": data_lab.render_notebook_html(notebook),
                "live_enabled": settings.INSPECTOR_DATA_LAB_LIVE,
            }
        )
        return context


class OfflineDocsView(View):
    """Serve Sphinx HTML files from the offline bundle directory."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, resource: str = "") -> FileResponse:
        try:
            if resource:
                _, index = assets.open_docs_asset(None)
                index.close()
            asset_path, handle = assets.open_docs_asset(resource)
        except (OSError, ValueError) as exc:
            raise Http404("Offline docs asset missing.") from exc

        try:
            suffix = asset_path.suffix.lower()
            content_type = MIMETYPE_OVERRIDES.get(suffix)
            if not content_type:
                content_type, _ = mimetypes.guess_type(asset_path.name)
            return FileResponse(handle, content_type=content_type or "text/html")
        except BaseException:
            handle.close()
            raise
